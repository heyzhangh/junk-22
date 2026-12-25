#!/usr/bin/env python3
"""从 Overture Maps 的道路数据做限速底图（格式和 build-speed-limits.py 一样，DSL1）。

为什么有这个（docs/speed-limits.md）：
- 数据直接按范围从 Overture 的公开存储读（AWS S3，每月一版），不用下整省的 .osm.pbf，哪个国家都一样。
- Overture 的道路数据来自 OpenStreetMap，许可是 ODbL，可以商用，要署名“© OpenStreetMap contributors, Overture Maps Foundation”。
- 没标限速的路，按“同一地区、同一类路、城里还是城外”已经标了限速的路来估（取 75 分位，宁松不严），
  不再是只有居民区 50、高速 100，其余一律不知道。估的路段带“估的”标记，App 里多留余量、最多算轻。

用法：
    pip install pyarrow requests shapely
    python3 tools/build-speed-limits-overture.py --bbox=<西,南,东,北> --out SpeedLimits-<地区>.bin
    # 整个国家（按 Overture 行政区边界只留这个国家里的路）：
    python3 tools/build-speed-limits-overture.py --bbox=-141,41.6,-52.6,83.2 --country CA --tiles out/tiles
    # 大国家分块处理、区块多时分几个 Release：
    python3 tools/build-speed-limits-overture.py --bbox=-180,18,-66,72 --country US --chunk-deg 4 --tag speed-limits-us --tiles out/us
    # 同时切成 1° 的小块 + manifest.json，给 App 按需下载（SpeedLimitTiles）：
    python3 tools/build-speed-limits-overture.py --bbox=... --out X.bin --tiles out/tiles

只读需要的那部分：先读每个文件的尾部索引（行组的经纬度范围），只下载和范围相交的行组。
"""
import argparse, bisect, hashlib, collections, datetime, importlib.util, io, json, math, os, re, struct, sys

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("bsl", os.path.join(HERE, "build-speed-limits.py"))
bsl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bsl)
_spec2 = importlib.util.spec_from_file_location("overlay", os.path.join(HERE, "speed_limit_overlay.py"))
ovl = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(ovl)

BUCKET = "https://overturemaps-us-west-2.s3.amazonaws.com"
ROADS = bsl.ROADS
URBAN_CELL = 0.01          # 判城里城外的格子，约 1 km
URBAN_MIN = 12             # 格子连同周围 8 格里居民区路段数达到这么多算城里
PCTL = 0.75                # 估值取已标限速的 75 分位：宁可放过，不冤枉
MIN_SAMPLES = 30           # 样本少于这么多就用下面的保底表
REGION_DEG = 4             # 估值按这么大的区域分开算
# 保底表（样本不够时）：类型 → (城里, 城外)。0 = 不估
FALLBACK = {
    'motorway': (100, 100), 'motorway_link': (0, 0), 'trunk': (0, 0), 'trunk_link': (0, 0),
    'primary': (60, 80), 'primary_link': (0, 0), 'secondary': (60, 80), 'secondary_link': (0, 0),
    'tertiary': (50, 80), 'tertiary_link': (0, 0), 'unclassified': (50, 80),
    'residential': (50, 50), 'living_street': (20, 20),
}
MPH = 1.609344
LOWER_BY = 32              # lower 图层：没标的路，图层比估值低也用，最多比估值低这么多（km/h，20 英里）
DOUBT_IGNORE = 15          # doubt 图层比标注高这么多以内（km/h）：照用标注。两个数怎么来的见 docs/speed-limits.md
DOUBT_FLAG = 20            # 高到这么多：数值不动，只当估算；再高才改用图层的
MPH_COUNTRIES = ('US', 'GB')    # 限速牌写英里的国家：没写单位（按 OSM 规则当成公里）的多半是漏写了 mph
# 镇边和城外的路往城外的估值抬，见 at_edge、estimate。数字是抬到比城外低多少（km/h）为止：
# 美国镇边低估成片，抬满；加拿大只有少数省份的二级、三级路有，抬到差 20，再高只会漏判
RURAL_FLOOR_COUNTRIES = {'US': 0, 'CA': 20}
NEARBY_COUNTRIES = ('US',)  # 估值先看 NEARBY_DEG 见方以内的标注，样本不够才看 REGION_DEG 的
NEARBY_DEG = 1
NEARBY_CLASSES = ('residential', 'unclassified')     # 只管小路：大路多跨州县，附近标的少而偏，跟着看会估低
EDGE_HOMES = 80            # 周围 3×3 格里居民区路段少于这么多：镇边或小村，不能当城里估
EDGE_HOMES_RESIDENTIAL = 40     # 居民区的路要更稀才算（真小区限速确实低）
LONG_RESIDENTIAL_M = 800   # 标成居民区、中间却这么长没断开的，多半是乡间路
HOME_INSET = 0.001         # 国界往里缩约 100 米才算“在国内”：边境对面的路本来就写公里
TILE_DEG = 1               # 给 App 下载的小块边长（度）


# ---------- 按范围读 Overture ----------

class HTTPFile(io.RawIOBase):
    """只按 Range 读的远程文件，给 pyarrow 用"""

    def __init__(self, session, url, size):
        self.s, self.url, self.size, self.pos = session, url, size, 0

    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else self.pos + off if whence == 1 else self.size + off
        return self.pos

    def read(self, n=-1):
        if n < 0:
            n = self.size - self.pos
        if n == 0 or self.pos >= self.size:
            return b''
        end = min(self.size, self.pos + n) - 1
        for attempt in range(5):
            try:
                r = self.s.get(self.url, headers={'Range': f'bytes={self.pos}-{end}'}, timeout=300)
                r.raise_for_status()
                break
            except Exception:
                if attempt == 4:
                    raise
        self.pos += len(r.content)
        return r.content

    def readinto(self, b):
        d = self.read(len(b))
        b[:len(d)] = d
        return len(d)


def list_files(session, release, theme='transportation', typ='segment'):
    prefix = f"release/{release}/theme={theme}/type={typ}/"
    out, token = [], None
    while True:
        params = {'list-type': '2', 'prefix': prefix}
        if token:
            params['continuation-token'] = token
        x = session.get(BUCKET + '/', params=params, timeout=60).text
        out += [(k, int(s)) for k, s in re.findall(r'<Key>(.*?)</Key>.*?<Size>(\d+)</Size>', x)]
        m = re.search(r'<NextContinuationToken>(.*?)</NextContinuationToken>', x)
        if not m:
            return out
        token = m.group(1)


def latest_release(session):
    x = session.get(BUCKET + '/', params={'list-type': '2', 'prefix': 'release/', 'delimiter': '/'}, timeout=60).text
    rs = sorted(re.findall(r'<Prefix>release/([^/]+)/</Prefix>', x))
    if not rs:
        sys.exit('找不到 Overture 的版本列表')
    return rs[-1]


def country_shape(code, bbox, release, log=print, buffer=0.02):
    """Overture 行政区里这个国家或地区（香港在里面记作 dependency）的陆地范围。
    默认向外放 0.02°（约 2 公里），边境上的路也算进来；紧挨着别的城市的小地方（香港、新加坡）用 0.002，免得混进对岸的路。
    返回 (放宽后的范围, 往里缩一点的范围)"""
    import pyarrow.parquet as pq
    import requests
    import shapely
    w, s, e, n = bbox
    session = requests.Session()
    parts = []
    for key, size in list_files(session, release, 'divisions', 'division_area'):
        pf = pq.ParquetFile(HTTPFile(session, f'{BUCKET}/{key}', size))
        md = pf.metadata
        names = [md.row_group(0).column(j).path_in_schema for j in range(md.num_columns)]
        ix = {k: names.index(k) for k in ('bbox.xmin', 'bbox.ymin', 'bbox.xmax', 'bbox.ymax')}
        groups = []
        for g in range(md.num_row_groups):
            st = {k: md.row_group(g).column(j).statistics for k, j in ix.items()}
            if any(v is None or not v.has_min_max for v in st.values()) or (
                    st['bbox.xmin'].min <= e and st['bbox.xmax'].max >= w and st['bbox.ymin'].min <= n and st['bbox.ymax'].max >= s):
                groups.append(g)
        if not groups:
            continue
        t = pf.read_row_groups(groups, columns=['subtype', 'class', 'country', 'geometry']).to_pylist()
        for r in t:
            if r['subtype'] in ('country', 'dependency') and r['country'] == code and r['class'] in (None, 'land'):
                parts.append(shapely.from_wkb(r['geometry']))
    if not parts:
        sys.exit(f'Overture 行政区里找不到国家 {code}')
    land = shapely.union_all(parts)
    shape, home = land.buffer(buffer), land.buffer(-HOME_INSET)
    shapely.prepare(shape)
    shapely.prepare(home)
    log(f'国家 {code}：{len(parts)} 块陆地')
    return shape, home


def index_files(release, log=print):
    """读一遍所有道路文件的尾部索引：每个行组的经纬度范围。分块处理时只读一次"""
    import pyarrow.parquet as pq
    import requests
    session = requests.Session()
    files = list_files(session, release)
    if not files:
        sys.exit(f'Overture {release} 里没有道路数据')
    out = []
    for key, size in files:
        url = f'{BUCKET}/{key}'
        md = pq.ParquetFile(HTTPFile(session, url, size)).metadata
        names = [md.row_group(0).column(j).path_in_schema for j in range(md.num_columns)]
        ix = [names.index(k) for k in ('bbox.xmin', 'bbox.ymin', 'bbox.xmax', 'bbox.ymax')]
        boxes = []
        for g in range(md.num_row_groups):
            st = [md.row_group(g).column(j).statistics for j in ix]
            if any(v is None or not v.has_min_max for v in st):
                boxes.append(None)                       # 没有统计：当成哪里都可能有
            else:
                boxes.append((st[0].min, st[1].min, st[2].max, st[3].max))
        out.append((url, size, md, boxes))
    log(f'  索引：{len(out)} 个文件')
    return out


# 整段都是这些状态的路不要（在建、废弃）
SKIP_FLAGS = {'is_under_construction', 'is_abandoned'}


def read_rows(index, bbox, log=print, shape=None, mph_home=None):
    """返回范围内 subtype=road 的路段：(class, WKB, 限速片段, 中点)。
    mph_home：用英里的国家的范围，在里面却写成公里的限速另外处理（见 doubtful）"""
    import pyarrow.parquet as pq
    import requests
    import shapely
    w, s, e, n = bbox
    session = requests.Session()
    cols = ['subtype', 'class', 'subclass', 'geometry', 'bbox', 'speed_limits', 'road_flags']
    rows = []
    for i, (url, size, md, boxes) in enumerate(index):
        groups = [g for g, b in enumerate(boxes) if b is None or (b[0] <= e and b[2] >= w and b[1] <= n and b[3] >= s)]
        if not groups:
            continue
        pf = pq.ParquetFile(HTTPFile(session, url, size), metadata=md)
        for g0 in range(0, len(groups), 8):      # 一次读 8 个行组，省内存
            batch = pf.read_row_groups(groups[g0:g0 + 8], columns=cols).to_pylist()
            batch = [r for r in batch if r['subtype'] == 'road' and not (
                r['bbox']['xmin'] > e or r['bbox']['xmax'] < w or r['bbox']['ymin'] > n or r['bbox']['ymax'] < s)]
            if shape is not None and batch:
                bb = [r['bbox'] for r in batch]
                inside = shapely.contains_xy(shape, [(b['xmin'] + b['xmax']) / 2 for b in bb],
                                             [(b['ymin'] + b['ymax']) / 2 for b in bb])
                batch = [r for r, ok in zip(batch, inside) if ok]
            for r in batch:
                cls = r['class']
                # Overture 把匝道写成 class=motorway + subclass=link，这里还原成 OSM 的 motorway_link
                if r.get('subclass') == 'link' and cls + '_link' in ROADS:
                    cls += '_link'
                if cls not in ROADS:
                    continue
                if any(not rf.get('between') and SKIP_FLAGS & set(rf.get('values') or []) for rf in r['road_flags'] or []):
                    continue
                g = r['geometry']
                mid = wkb_mid(g)
                if mid:
                    # 省内存：几何留着 WKB 原样，用到时再解；限速先化成 (从, 到, km/h, 方向, 可疑)
                    sl = r['speed_limits'] or []
                    mph = bool(sl) and mph_home is not None and bool(shapely.contains_xy(mph_home, *mid))
                    rows.append((cls, g, tuple(limit_pieces(sl, mph)), mid))
        log(f'  文件 {i + 1}/{len(index)}：读了 {len(groups)} 个行组，累计范围内道路 {len(rows)}')
    return rows


def wkb_mid(g):
    """折线中间那个点；不是两点以上的折线返回 None"""
    if not g or len(g) < 9:
        return None
    fmt = '<' if g[0] == 1 else '>'
    if struct.unpack_from(fmt + 'I', g, 1)[0] & 0xFFFF != 2:
        return None
    cnt = struct.unpack_from(fmt + 'I', g, 5)[0]
    if cnt < 2:
        return None
    return struct.unpack_from(fmt + 'dd', g, 9 + 16 * (cnt // 2))


def wkb_line(g):
    """WKB LineString（小端）→ [(lon, lat)]；别的几何返回 []"""
    if not g or len(g) < 9:
        return []
    le = g[0] == 1
    fmt = '<' if le else '>'
    typ = struct.unpack_from(fmt + 'I', g, 1)[0] & 0xFFFF
    if typ != 2:
        return []
    cnt = struct.unpack_from(fmt + 'I', g, 5)[0]
    return [struct.unpack_from(fmt + 'dd', g, 9 + 16 * k) for k in range(cnt)]


# ---------- 限速 ----------

def kmh(ms):
    if not ms or ms.get('value') is None:
        return None
    v = ms['value']
    return round(v * MPH) if (ms.get('unit') or 'km/h') == 'mph' else int(v)


def doubtful(v):
    """在用英里的国家里，限速写成了公里。返回 (km/h, 可疑)。
    - 正好是整 5 英里换算来的（56、89、105…）：真的写了公里，照用；
    - 5 到 85 的整 5：多半漏写了 mph，按英里读；40 和 80 两种都说得通（25、50 英里），数值不动；
    - 可疑的都按估算处理，而且不低于同类路的估值（build 里取大的那个）：宁可漏判，不冤枉"""
    metric = v in {round(5 * k * MPH) for k in range(1, 18)}
    if metric and (v % 5 or v > 85):
        return v, False
    if v % 5 == 0 and v <= 85 and not metric:
        return round(v * MPH), True
    return v, True


def snap_mph(v):
    """估值取到整 5 英里，免得显示成 31 mph"""
    return round(max(1, round(v / MPH / 5)) * 5 * MPH) if v else v


def limit_pieces(limits, mph_home=False):
    """Overture 的 speed_limits → [(从, 到, km/h, 方向, 可疑)]，按路段长度的比例。
    方向 0 = 两个方向都是这个限速，1 = 只管顺着画线方向开的，-1 = 只管逆着开的。
    带别的条件的（货车、时段、天气等）不要：只判小汽车平时的限速。时段限速（学校区）数据里几乎没有，见 speed-limits-plan.md"""
    out = []
    for sl in limits:
        when = {k: v for k, v in (sl.get('when') or {}).items() if v}
        heading = when.pop('heading', None)
        if when:
            continue
        ms = sl.get('max_speed')
        v, doubt = kmh(ms), False
        if v and mph_home and (ms.get('unit') or 'km/h') != 'mph':
            v, doubt = doubtful(v)
        if not v or v < 5 or v > 200:
            continue
        a, b = (sl.get('between') or [0.0, 1.0])[:2]
        d = 1 if heading == 'forward' else -1 if heading == 'backward' else 0
        out.append((max(0.0, a), min(1.0, b), v, d, doubt))
    return out


def cut(pts, a, b):
    """按长度比例截出 [a, b] 这一段折线"""
    if a <= 0 and b >= 1:
        return pts
    k = math.cos(math.radians(pts[0][1]))
    d = [0.0]
    for p, q in zip(pts, pts[1:]):
        d.append(d[-1] + math.hypot((q[0] - p[0]) * k, q[1] - p[1]))
    total = d[-1] or 1e-12

    def at(f):
        x = f * total
        i = min(max(bisect.bisect_right(d, x) - 1, 0), len(pts) - 2)
        seg = d[i + 1] - d[i] or 1e-12
        t = (x - d[i]) / seg
        return (pts[i][0] + (pts[i + 1][0] - pts[i][0]) * t, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * t)

    out = [at(a)] + [p for p, x in zip(pts, d) if a * total < x < b * total] + [at(b)]
    return out


def home_counts(rows):
    """每个格子里居民区路段的数目"""
    cnt = collections.Counter()
    for cls, _, _, m in rows:
        if cls in ('residential', 'living_street'):
            cnt[(math.floor(m[0] / URBAN_CELL), math.floor(m[1] / URBAN_CELL))] += 1
    return cnt


def at_edge(cnt, cls, m, meters):
    """算在城里、其实是镇边或小村的路。“城里”的格子往外多算了一圈，镇外一两公里的乡间路也在里面；
    2026-12-23 和美国官方限速比，误判的估算几乎都出在这里（官方 55 英里，估成 25）"""
    x, y = math.floor(m[0] / URBAN_CELL), math.floor(m[1] / URBAN_CELL)
    homes = sum(cnt.get((x + i, y + j), 0) for i in (-1, 0, 1) for j in (-1, 0, 1))
    if cls == 'residential':
        return homes < EDGE_HOMES_RESIDENTIAL or meters >= LONG_RESIDENTIAL_M
    return homes < EDGE_HOMES


def urban_cells(rows):
    """居民区路段多的格子算城里（连同周围 8 格一起数）"""
    cnt = home_counts(rows)
    urban = set()
    for (x, y) in list(cnt):
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                c = (x + dx, y + dy)
                if c in urban:
                    continue
                if sum(cnt.get((c[0] + i, c[1] + j), 0) for i in (-1, 0, 1) for j in (-1, 0, 1)) >= URBAN_MIN:
                    urban.add(c)
    return urban


def is_urban(urban, m):
    return (math.floor(m[0] / URBAN_CELL), math.floor(m[1] / URBAN_CELL)) in urban


def region(m):
    """估值按 REGION_DEG 见方的区域分开算（各省、各州的法规不一样）"""
    return (math.floor(m[0] / REGION_DEG), math.floor(m[1] / REGION_DEG))


def nearby(m):
    """更小的区域，见 NEARBY_COUNTRIES"""
    return ('近', math.floor(m[0] / NEARBY_DEG), math.floor(m[1] / NEARBY_DEG))


def pick(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(PCTL * len(xs)))]


def priors(rows, urban, mph=False, near=False):
    """每个区域、每类路、城里 / 城外，已标限速的 75 分位。区域里样本不够用整个范围的，再不够用保底表。
    可疑的标注不算样本；mph：估值取到整 5 英里；near：再按 NEARBY_DEG 的小区域各算一份"""
    snap = snap_mph if mph else (lambda v: v)
    local = collections.defaultdict(list)
    overall = collections.defaultdict(list)
    for cls, _, pieces, m in rows:
        u = is_urban(urban, m)
        for _, _, v, _, doubt in pieces:
            if doubt:
                continue
            local[(region(m), cls, u)].append(v)
            if near and cls in NEARBY_CLASSES:
                local[(nearby(m), cls, u)].append(v)
            overall[(cls, u)].append(v)
    table, report = {}, []
    for cls in sorted(ROADS):
        for u in (True, False):
            xs = overall.get((cls, u), [])
            fb = FALLBACK.get(cls, (0, 0))[0 if u else 1]
            g = snap(pick(xs) if len(xs) >= MIN_SAMPLES else fb)
            table[(None, cls, u)] = g
            report.append((cls, '城里' if u else '城外', g,
                           f'{len(xs)} 条已标的 75 分位' if len(xs) >= MIN_SAMPLES else f'样本 {len(xs)} 条，用保底',
                           f'中位 {sorted(xs)[len(xs) // 2]}' if xs else ''))
    for (rg, cls, u), xs in local.items():
        if len(xs) >= MIN_SAMPLES:
            table[(rg, cls, u)] = snap(pick(xs))
    return table, report


def estimate(table, urban, cls, m, homes=None, meters=0, slack=0):
    """homes（home_counts 的结果）给了才用：镇边的路取城里、城外两个估值里高的；
    城外和镇边标成居民区的路，估值不低于同一带城外的乡间小路。
    美国的乡间土路在 OSM 里大多标成 residential，标了限速的却多是小区里的，照它估会偏低。
    slack：抬到比城外的估值低这么多为止（见 RURAL_FLOOR_COUNTRIES）"""
    def look(c, inside):
        for where in (nearby(m), region(m)):
            v = table.get((where, c, inside))
            if v is not None:
                return v
        return table.get((None, c, inside), 0)
    u = is_urban(urban, m)
    v = look(cls, u)
    if homes is None or not v or cls == 'living_street' or (u and not at_edge(homes, cls, m, meters)):
        return v
    outside = [cls] + (['unclassified', 'tertiary'] if cls == 'residential' else [])
    return max(v, max(look(c, False) for c in outside) - slack)


# ---------- 输出 ----------

EXTRA_ATTRIBUTION = []


def build(rows, log=print, overlays=(), report=None, mph=False, rural_floor=None, near=False):
    """overlays：政府开放数据的限速图层（speed_limit_overlay.Overlay），只用来替换估算和未知的限速；
    report：覆盖率报告（speed_limit_overlay.Report），可以不给"""
    report = report if report is not None else ovl.Report()
    everyone, overlays = overlays, [o for o in overlays if not o.check]
    urban = urban_cells(rows)
    homes = home_counts(rows) if rural_floor is not None else None
    table, prior_lines = priors(rows, urban, mph, near)
    for line in prior_lines:
        log('  估值 %-15s %s %3d  %s %s' % line)
    tiles = collections.defaultdict(list)
    stats = collections.Counter()
    for cls, g, pieces, m in rows:
        pts = wkb_line(g)
        if len(pts) < 2:
            continue
        covered = []
        est = estimate(table, urban, cls, m, homes, ovl.length_m(pts) if homes is not None else 0, rural_floor or 0)
        for a, b, v, d, doubt in pieces:
            covered.append((a, b))
            piece = cut(pts, a, b)
            if doubt:
                stats['doubtful'] += 1
                meters = ovl.length_m(piece)
                report.add('estimated_before', meters, ovl.scopes(overlays, piece), cls)
                report.add('estimated_after', meters, ovl.scopes(overlays, piece), cls)
                report.compare(everyone if d == 0 else (), piece, max(v, est or 0), True, meters)
                emit(tiles, piece if d >= 0 else piece[::-1], max(v, est or 0), 1 | (2 if d else 0))
                continue
            report.compare(everyone if d == 0 else (), piece, v, False, ovl.length_m(piece))
            for x0, x1, high in raised(overlays, piece, v):
                sub = cut(piece, x0, x1)
                if high:
                    stats['raised'] += 1
                    report.add('raised', ovl.length_m(sub), ovl.scopes(overlays, sub), cls)
                # 只管一个方向的：画成那个方向的线，标 bit1
                emit(tiles, sub if d >= 0 else sub[::-1], high or v, (2 if d else 0) | (5 if high else 0))
            stats['tagged' if d == 0 else 'directed'] += 1
            meters = ovl.length_m(piece)
            report.add('tagged', meters, ovl.scopes(overlays, piece), cls)
            if overlays and d == 0:
                ovl.compare_tagged(overlays, piece, v, report, meters, est or 0, cls)
        # 没标的部分（整段没标，或者只标了一截）
        gaps, x = [], 0.0
        for a, b in sorted(covered):
            if a > x + 1e-6:
                gaps.append((x, a))
            x = max(x, b)
        if x < 1 - 1e-6:
            gaps.append((x, 1.0))
        for a, b in gaps:
            stats['estimated' if est else 'unknown'] += 1
            piece = cut(pts, a, b)
            report.add('estimated_before' if est else 'unknown', ovl.length_m(piece), ovl.scopes(overlays, piece), cls)
            report.compare(everyone, piece, est, True, ovl.length_m(piece))
            fill(tiles, piece, est, overlays, report, stats, cls=cls, all_overlays=overlays, mph=mph)
    return tiles, stats, len(urban)


def doubted(v, gov, mode):
    """标注 v 比政府数据 gov 低时改用多少（按估算处理）；None = 照用标注。
    raise：政府更高就用政府的。
    doubt：政府数据里有不少成片的默认值，不能全信，只管差得多的：先把标注当估算，差得更多才改用政府的"""
    if gov is None or gov <= v:
        return None
    if mode != 'doubt':
        return gov
    return None if gov - v <= DOUBT_IGNORE else v if gov - v <= DOUBT_FLAG else gov


def raised(overlays, piece, v):
    """标注的限速比政府数据低的地方：开了 raise 或 doubt 的图层在这里说了算，见 doubted，按估算处理（bit0 + bit2）。
    两边不一致时宁可漏判。返回 [(从, 到, 改用的限速或 None)]，首尾相接"""
    parts = [(0.0, 1.0, None)]
    for o in overlays:
        if o.raises:
            hit = [(a, b, doubted(v, x, o.raises)) for a, b, x in o.split(piece)]
            if any(x for _, _, x in hit):
                return hit
    return parts


def fill(tiles, piece, est, overlays, report, stats, scope=None, cls=None, all_overlays=(), mph=False):
    """没标限速的一段：先按顺序问各个政府图层，问不到的部分照旧用估算值（标 bit0）。
    图层给的限速标 bit2（来源是政府数据）。规则（D129）：
    - 图层的值比估值低：不用，保留估值（宁可漏判；首跑时三分之一的不一致是图层更低）。
      开了 lower 的图层除外：和标注核对过、比估值准，低的也用，但离估值太远的多半是图层错了，最多低 LOWER_BY；
    - trust=tagged：当标注限速用（只标 bit2）；trust=estimated（默认）：按估算处理（bit0 + bit2），
      判定线 = max(图层, 估值) + 估算余量，不会比原来更严"""
    if scope is None:
        scope = ovl.scopes(overlays, piece)
    if not overlays:
        emit(tiles, piece, est, 1 if est else 0)
        meters = ovl.length_m(piece)
        report.add('estimated_after' if est else 'unknown_after', meters, scope, cls)
        if scope:
            report.gap(all_overlays, piece, meters, cls, scope)
        return
    first, rest = overlays[0], overlays[1:]
    for a, b, v in first.split(piece):
        sub = cut(piece, a, b)
        if v is None:
            fill(tiles, sub, est, rest, report, stats, scope, cls, all_overlays, mph)
        elif est and v < est and first.lower:
            emit(tiles, sub, max(v, snap_mph(est - LOWER_BY) if mph else est - LOWER_BY), 5)
            stats['lowered'] += 1
            meters = ovl.length_m(sub)
            report.add('replaced_est:' + first.name, meters, scope, cls)
            report.add('estimated_after', meters, scope, cls)
        elif est and v < est:
            emit(tiles, sub, est, 1)
            meters = ovl.length_m(sub)
            report.add('kept_estimate:' + first.name, meters, scope, cls)
            report.add('estimated_after', meters, scope, cls)
        elif first.trust == 'tagged':
            emit(tiles, sub, v, 4)
            stats['source:' + first.name] += 1
            report.add('replaced:' + first.name, ovl.length_m(sub), scope, cls)
        else:
            emit(tiles, sub, v, 5)
            stats['source:' + first.name] += 1
            meters = ovl.length_m(sub)
            report.add('replaced_est:' + first.name, meters, scope, cls)
            report.add('estimated_after', meters, scope, cls)


def emit(tiles, pts, limit, flags):
    pts = bsl.simplify(pts, bsl.SIMPLIFY_M)
    e5 = [(round(p[0] * 1e5), round(p[1] * 1e5)) for p in pts]
    for a, b in zip(e5[:-1], e5[1:]):
        bsl.add(tiles, a, b, max(0, min(255, limit)), flags)


def fnv64(data):
    h = 0xcbf29ce484222325
    for c in data:
        h = ((h ^ c) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return '%016x' % h


def write_tile_files(tiles, outdir, keep=lambda key: True):
    """按小块切成文件：每个小块只放落在它里面的 0.02° 格子（格子本身已经带了边上 30 米的路段）。返回清单条目"""
    os.makedirs(outdir, exist_ok=True)
    per = bsl.TILE
    groups = collections.defaultdict(dict)
    deg = int(TILE_DEG * 1e5)
    for k, v in tiles.items():
        key = (math.floor(k[0] * per / deg), math.floor(k[1] * per / deg))
        if keep(key):
            groups[key][k] = sorted(v)      # 路段排好序：数据没变时文件逐字节相同，更新时只传变了的块
    entries = []
    for (x, y), sub in sorted(groups.items()):
        name = f't{x}_{y}.bin'      # 前面加 t：Release 附件名不能以 - 开头
        path = os.path.join(outdir, name)
        bsl.write(sub, path)
        data = open(path, 'rb').read()
        entries.append({'x': x, 'y': y, 'file': name, 'bytes': len(data), 'checksum': fnv64(data),
                        'sha256': hashlib.sha256(data).hexdigest()})
    return entries


def write_manifest(entries, outdir, release, bbox, tag=None, per_release=999, version=None):
    """写 manifest.json。区块比一个 Release 能放的多时（最多 1000 个附件，清单占一个），
    多出来的挪到 <tag>-2、<tag>-3… 子目录，清单里写相对路径，工作流按子目录传到同名 Release"""
    entries = sorted(entries, key=lambda e: (e['x'], e['y']))
    if len(entries) > per_release:
        if not tag:
            sys.exit(f'区块 {len(entries)} 个，超过一个 Release 能放的 {per_release} 个：加 --tag 分开放')
        for i, e in enumerate(entries):
            part = i // per_release
            if part == 0:
                continue
            sub = f'{tag}-{part + 1}'
            os.makedirs(os.path.join(outdir, sub), exist_ok=True)
            os.replace(os.path.join(outdir, e['file']), os.path.join(outdir, sub, e['file']))
            e['path'] = f'../{sub}/{e["file"]}'
    manifest = {
        'format': 't1', 'formatVersion': 1, 'tileDegrees': TILE_DEG,
        'source': f'Overture Maps {release}', 'attribution': '; '.join(['© OpenStreetMap contributors, Overture Maps Foundation (ODbL)'] + EXTRA_ATTRIBUTION),
        'generated': datetime.date.today().isoformat(), 'version': version or datetime.date.today().isoformat(),
        'bbox': list(bbox), 'tiles': entries,
    }
    with open(os.path.join(outdir, 'manifest.json'), 'w') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return entries


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--bbox', required=True, help='西,南,东,北（度）')
    ap.add_argument('--out', help='整块输出成一个 DSL1 文件（不能和 --chunk-deg 一起用）')
    ap.add_argument('--tiles', help='同时按 1° 切块输出到这个目录（带 manifest.json）')
    ap.add_argument('--release', help='Overture 版本，默认最新')
    ap.add_argument('--country', help='只要这个国家里的路（ISO 两位代码，如 CA），按 Overture 行政区边界')
    ap.add_argument('--buffer', type=float, default=0.02, help='国界向外放多少度，默认 0.02；香港、新加坡用 0.002')
    ap.add_argument('--tile-deg', type=int, default=1, help='小块边长（度），默认 1')
    ap.add_argument('--chunk-deg', type=int, default=0,
                    help='按这么大的方块分批处理（内存只装一块，美国这样大的国家用 4）；0 = 整个范围一次处理')
    ap.add_argument('--tag', help='Release 的 tag：区块超过 999 个时多出来的放到 <tag>-2、<tag>-3…')
    ap.add_argument('--flat', action='store_true',
                    help='区块全放一个目录、不分 Release（交给 tools/speed-limit-release-plan.py 按版本分 Release）')
    ap.add_argument('--version', help='清单的版本号，默认今天的日期')
    ap.add_argument('--overlay', action='append', default=[], metavar='名字=文件',
                    help='政府开放数据的限速图层（GeoJSON 行，properties.limit 为 km/h），只替换估算限速；可以给多个，前面的优先。'
                         '文件名后加 :tagged 当标注限速用，默认按估算处理；'
                         '再加 :lower，没标的路图层比估值低也用；'
                         '最后再加 :raise，标注的限速比图层低的地方也改用图层的；'
                         '或者加 :doubt，差得多才管（图层不全可信时用，见 doubted）；'
                         '加 :check 只拿来比对，不并进数据')
    ap.add_argument('--attribution', action='append', default=[],
                    help='清单里追加的署名（用了 --overlay 时写上对应的许可署名）')
    ap.add_argument('--numbers', help='同一份报告的 JSON，给自动检查读')
    ap.add_argument('--report', help='覆盖率报告（Markdown）写到这个文件')
    a = ap.parse_args()
    per = 10**9 if a.flat else 999
    bbox = tuple(float(v) for v in a.bbox.split(','))
    if len(bbox) != 4 or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
        sys.exit('--bbox 要写成 西,南,东,北')
    if not a.out and not a.tiles:
        sys.exit('--out 和 --tiles 至少要一个')
    if a.chunk_deg and (a.out or not a.tiles):
        sys.exit('--chunk-deg 只能配 --tiles')
    if a.chunk_deg and a.chunk_deg % a.tile_deg:
        sys.exit('--chunk-deg 要是 --tile-deg 的整数倍')
    global TILE_DEG
    TILE_DEG = a.tile_deg
    import requests
    release = a.release or latest_release(requests.Session())
    print(f'Overture {release}，范围 {bbox}')
    shape, home = country_shape(a.country, bbox, release, buffer=a.buffer) if a.country else (None, None)
    mph, rural_floor = a.country in MPH_COUNTRIES, RURAL_FLOOR_COUNTRIES.get(a.country)
    near = a.country in NEARBY_COUNTRIES
    home = home if mph else None
    index = index_files(release)
    overlays = []
    for spec in a.overlay:
        name, _, path = spec.partition('=')
        trust, raises, lower = 'estimated', False, False
        for mode in ('raise', 'doubt', 'check'):
            if path.endswith(':' + mode):
                path, raises = path[:-len(mode) - 1], mode
        if path.endswith(':lower'):
            path, lower = path[:-6], True
        if path.endswith(':tagged') or path.endswith(':estimated'):
            path, _, trust = path.rpartition(':')
        if not path:
            sys.exit('--overlay 要写成 名字=文件（或 名字=文件:tagged）')
        if a.chunk_deg:      # 全国的图层一次装不进内存：先按方块拆开，做到哪块读哪块
            parts = ovl.split_file(path, a.chunk_deg)
            print(f'图层 {name}：按 {a.chunk_deg}° 拆成 {len(parts)} 份')
            overlays.append((name, parts, trust, raises, lower))
            continue
        o = ovl.Overlay.load(name, path)
        o.trust, o.raises, o.check, o.lower = trust, raises, raises == 'check', lower
        print(f'图层 {name}：{o.lines} 条线，丢掉 {o.dropped} 条（没有限速或数值不合理），{"当标注限速用" if trust == "tagged" else "按估算处理"}')
        overlays.append(o)
    global EXTRA_ATTRIBUTION
    EXTRA_ATTRIBUTION = a.attribution
    report = ovl.Report()

    def write_report():
        if a.report:
            os.makedirs(os.path.dirname(os.path.abspath(a.report)), exist_ok=True)
            open(a.report, 'w', encoding='utf-8').write(report.markdown(f'限速来源覆盖率（{a.country or a.bbox}）'))
        if a.numbers:
            json.dump({'release': release, **report.numbers()}, open(a.numbers, 'w'))

    if not a.chunk_deg:
        rows = read_rows(index, bbox, shape=shape, mph_home=home)
        tiles, stats, n_urban = build(rows, overlays=overlays, report=report, mph=mph, rural_floor=rural_floor, near=near)
        write_report()
        print('路段：', dict(stats), f'城里格子 {n_urban}')
        if a.out:
            n = bsl.write(tiles, a.out)
            print('格子 %d，存的路段 %d，文件 %.1f MB' % (len(tiles), n, os.path.getsize(a.out) / 1e6))
        if a.tiles:
            es = write_manifest(write_tile_files(tiles, a.tiles), a.tiles, release, bbox, a.tag, per, a.version)
            print(f'小块 {len(es)} 个，共 {sum(e["bytes"] for e in es) / 1e6:.1f} MB → {a.tiles}')
        return
    # 分块：每块单独读、单独估值，只写落在这一块里的小块。读的时候往外多读 0.01°，边上的格子才完整
    import shapely
    c = a.chunk_deg
    entries, total = [], collections.Counter()
    xs = range(math.floor(bbox[0] / c) * c, math.ceil(bbox[2] / c) * c, c)
    ys = range(math.floor(bbox[1] / c) * c, math.ceil(bbox[3] / c) * c, c)
    for x0 in xs:
        for y0 in ys:
            if shape is not None and not shape.intersects(shapely.box(x0, y0, x0 + c, y0 + c)):
                continue
            print(f'== 方块 {x0},{y0}（{c}°）')
            rows = read_rows(index, (x0 - 0.01, y0 - 0.01, x0 + c + 0.01, y0 + c + 0.01), shape=shape,
                             log=lambda *_: None, mph_home=home)
            if not rows:
                continue
            part = ovl.Report()
            here = []
            for name, parts, trust, raises, lower in overlays:
                o = ovl.Overlay.load(name, parts[(x0 // c, y0 // c)]) if (x0 // c, y0 // c) in parts else ovl.Overlay(name)
                o.trust, o.raises, o.check, o.lower = trust, raises, raises == 'check', lower
                here.append(o)
            tiles, stats, _ = build(rows, log=lambda *_: None, overlays=here, report=part, mph=mph, rural_floor=rural_floor, near=near)
            report.merge(part)
            total.update(stats)
            inside = lambda k: x0 <= k[0] * TILE_DEG < x0 + c and y0 <= k[1] * TILE_DEG < y0 + c
            got = write_tile_files(tiles, a.tiles, keep=inside)
            entries += got
            print(f'   道路 {len(rows)}，小块 {len(got)}：', dict(stats))
            del rows, tiles, here
    es = write_manifest(entries, a.tiles, release, bbox, a.tag, per, a.version)
    write_report()
    print('路段：', dict(total))
    print(f'小块 {len(es)} 个，共 {sum(e["bytes"] for e in es) / 1e6:.1f} MB → {a.tiles}')


if __name__ == '__main__':
    main()
