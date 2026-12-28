"""政府开放数据的限速图层叠到我们的路上（docs/speed-limits.md，D107）。

只替换估算的限速，不覆盖 OSM 里已经标了的；两边都有而不一致时记下来给人看。
纯 Python，不联网；下载在 tools/speed-limit-sources/fetch_arcgis.py。

输入的图层是 GeoJSON 行（每行一个 Feature，LineString 或 MultiLineString，properties.limit 是 km/h）。

对路的办法：沿我们的路每 15 米取一个点，找 12 米内、方向差 20° 以内的图层线段，取它的限速；
连续同一个限速的点连成一段。短于 40 米的命中段不算（多半是路口横穿过去的路），
两段同限速之间短于 30 米的空档补上。
"""
import bisect, collections, json, math, os, tempfile

SAMPLE_M = 15.0
MAX_DIST_M = 12.0
MAX_ANGLE = 20.0
MIN_RUN_M = 40.0
MAX_GAP_M = 30.0
CELL_DEG = 0.002          # 网格约 200 米
COARSE_DEG = 0.02         # 范围格子约 2 公里
M_PER_DEG = 111_320.0

# 合理的限速（km/h）；别的值当作数据错误丢掉。后一半是整 5 英里换算来的
PLAUSIBLE = set(range(10, 135, 5)) | {round(k * 5 * 1.609344) for k in range(2, 18)}


def split_file(path, deg, margin=0.02):
    """把图层文件按 deg 度的方块拆成小文件（块边外留 margin 度，跨块的线两边都有）。返回 {(x, y): 文件}"""
    out = tempfile.mkdtemp(prefix='overlay-', dir=os.path.dirname(os.path.abspath(path)))
    files = {}
    with open(path, encoding='utf-8') as fh:
        for line in fh:
            if not line.strip():
                continue
            g = json.loads(line).get('geometry') or {}
            pts = g.get('coordinates') or []
            if g.get('type') == 'MultiLineString':
                pts = [p for part in pts for p in part]
            if not pts:
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            for x in range(math.floor((min(xs) - margin) / deg), math.floor((max(xs) + margin) / deg) + 1):
                for y in range(math.floor((min(ys) - margin) / deg), math.floor((max(ys) + margin) / deg) + 1):
                    if (x, y) not in files:
                        files[(x, y)] = open(os.path.join(out, f'{x}_{y}.geojsonl'), 'w', encoding='utf-8')
                    files[(x, y)].write(line)
    for f in files.values():
        f.close()
    return {k: f.name for k, f in files.items()}


def _xy(lon, lat, k):
    return lon * k * M_PER_DEG, lat * M_PER_DEG


class Overlay:
    def __init__(self, name):
        self.name = name
        self.cells = collections.defaultdict(list)   # (cx, cy) -> [(lon1, lat1, lon2, lat2, limit)]
        self.hot = set()        # 12 米内可能有线的格子：不在里面的点不用查，全国的图层靠它省时间
        self.lines = 0
        self.dropped = 0
        self.extent = None      # (西, 南, 东, 北)：报告里“图层范围内”的统计用
        self.coarse = set()     # 有图层线的约 2 公里格子：报告里“图层范围内”按它算，不按外接矩形（会框进邻省）
        # tagged：当标注限速用（标 bit2）；estimated：按估算处理（bit0 + bit2，App 多留余量、最多算轻）
        self.trust = 'estimated'
        self.lower = False      # 没标的路，比估值低的也用（见 build-speed-limits-overture.py 的 fill）
        self.check = False      # 只拿来比对，不并进数据
        self._last = (None, None)   # 同一段路连着问几次（比对、并入）：记住上一次的结果
        self.raises = False     # 'raise' / 'doubt'：OSM 标注比这个图层低时怎么办（见 build-speed-limits-overture.py 的 doubted）

    # ---------- 读 ----------

    def add_line(self, coords, limit):
        """coords: [(lon, lat), …]；limit: km/h"""
        try:
            limit = int(round(float(limit)))
        except (TypeError, ValueError):
            self.dropped += 1
            return
        if limit not in PLAUSIBLE or len(coords) < 2:
            self.dropped += 1
            return
        self.lines += 1
        for lon, lat in coords:
            self.coarse.add((math.floor(lon / COARSE_DEG), math.floor(lat / COARSE_DEG)))
        xs, ys = [p[0] for p in coords], [p[1] for p in coords]
        e = self.extent or (min(xs), min(ys), max(xs), max(ys))
        self.extent = (min(e[0], min(xs)), min(e[1], min(ys)), max(e[2], max(xs)), max(e[3], max(ys)))
        for (a, b), (c, d) in zip(coords, coords[1:]):
            piece = (a, b, c, d, limit)
            for cell in self._cells_of(a, b, c, d):
                self.cells[cell].append(piece)
            my = MAX_DIST_M * 1.05 / M_PER_DEG
            mx = my / max(0.05, math.cos(math.radians(max(abs(b), abs(d)))))
            self.hot.update(self._cells_of(min(a, c) - mx, min(b, d) - my, max(a, c) + mx, max(b, d) + my))

    def add_feature(self, f):
        g = f.get('geometry') or {}
        limit = (f.get('properties') or {}).get('limit')
        if g.get('type') == 'LineString':
            self.add_line([tuple(p[:2]) for p in g.get('coordinates') or []], limit)
        elif g.get('type') == 'MultiLineString':
            for part in g.get('coordinates') or []:
                self.add_line([tuple(p[:2]) for p in part], limit)
        else:
            self.dropped += 1

    @classmethod
    def load(cls, name, path):
        o = cls(name)
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if line:
                    o.add_feature(json.loads(line))
        return o

    def near(self, lon, lat, radius=30.0):
        """这个点 radius 米内有没有图层的线（不看方向）：报告里分“对不上”和“图层里没有这条路”"""
        k = math.cos(math.radians(lat))
        px, py = _xy(lon, lat, k)
        cx, cy = math.floor(lon / CELL_DEG), math.floor(lat / CELL_DEG)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for a, b, c, d, _ in self.cells.get((cx + dx, cy + dy), ()):
                    ax, ay = _xy(a, b, k)
                    bx, by = _xy(c, d, k)
                    vx, vy = bx - ax, by - ay
                    L = vx * vx + vy * vy
                    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L))
                    if math.hypot(ax + t * vx - px, ay + t * vy - py) <= radius:
                        return True
        return False

    def covers(self, lon, lat):
        """这个点附近（约 2–4 公里内）有图层的线：算在图层范围内。
        以前按外接矩形算，安省的矩形把魁北克西部也框进来，范围内的覆盖率被拉低"""
        cx, cy = math.floor(lon / COARSE_DEG), math.floor(lat / COARSE_DEG)
        return any((cx + dx, cy + dy) in self.coarse for dx in (-1, 0, 1) for dy in (-1, 0, 1))

    def _cells_of(self, a, b, c, d):
        x0, x1 = sorted((a, c))
        y0, y1 = sorted((b, d))
        for cx in range(math.floor(x0 / CELL_DEG), math.floor(x1 / CELL_DEG) + 1):
            for cy in range(math.floor(y0 / CELL_DEG), math.floor(y1 / CELL_DEG) + 1):
                yield (cx, cy)

    # ---------- 查 ----------

    def lookup(self, lon, lat, bearing):
        """这个点、这个方向（度，0–360，不分正反）上图层给的限速；没有返回 None"""
        cx, cy = math.floor(lon / CELL_DEG), math.floor(lat / CELL_DEG)
        if (cx, cy) not in self.hot:
            return None
        k = math.cos(math.radians(lat))
        px, py = _xy(lon, lat, k)
        best = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for a, b, c, d, limit in self.cells.get((cx + dx, cy + dy), ()):
                    ax, ay = _xy(a, b, k)
                    bx, by = _xy(c, d, k)
                    vx, vy = bx - ax, by - ay
                    L = vx * vx + vy * vy
                    if L == 0:
                        continue
                    t = ((px - ax) * vx + (py - ay) * vy) / L
                    # 只算垂足落在线段上的（端点外最多 3 米），不然路口横穿的路、线段尽头都会多算进来
                    over = 3.0 / math.sqrt(L)
                    if t < -over or t > 1 + over:
                        continue
                    t = max(0.0, min(1.0, t))
                    dist = math.hypot(ax + t * vx - px, ay + t * vy - py)
                    if dist > MAX_DIST_M:
                        continue
                    h = math.degrees(math.atan2(vx, vy)) % 180
                    diff = abs(h - bearing % 180)
                    if min(diff, 180 - diff) > MAX_ANGLE:
                        continue
                    if best is None or dist < best[0]:
                        best = (dist, limit)
        return None if best is None else best[1]

    def split(self, pts):
        """把一条路按图层的限速切开：返回 [(起点比例, 终点比例, 限速或 None)]，按顺序首尾相接，覆盖 0–1"""
        if self._last[0] is not pts:
            self._last = (pts, self._split(pts))
        return self._last[1]

    def _split(self, pts):
        if len(pts) < 2:
            return [(0.0, 1.0, None)]
        k = math.cos(math.radians(pts[0][1]))
        cum = [0.0]
        for p, q in zip(pts, pts[1:]):
            cum.append(cum[-1] + math.hypot((q[0] - p[0]) * k, q[1] - p[1]) * M_PER_DEG)
        total = cum[-1]
        if total <= 0:
            return [(0.0, 1.0, None)]
        n = max(1, int(total // SAMPLE_M))
        samples = []                      # (到起点的距离, 限速)
        for i in range(n + 1):
            x = min(total, (i + 0.5) * total / (n + 1)) if n > 0 else total / 2
            j = min(max(bisect.bisect_right(cum, x) - 1, 0), len(pts) - 2)
            seg = cum[j + 1] - cum[j] or 1e-9
            t = (x - cum[j]) / seg
            p, q = pts[j], pts[j + 1]
            lon, lat = p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t
            bearing = math.degrees(math.atan2((q[0] - p[0]) * k, q[1] - p[1])) % 360
            samples.append((x, self.lookup(lon, lat, bearing)))
        step = total / (n + 1)
        # 连成段：[限速, 起点距离, 终点距离]
        runs = []
        for x, v in samples:
            a, b = max(0.0, x - step / 2), min(total, x + step / 2)
            if runs and runs[-1][0] == v:
                runs[-1][2] = b
            else:
                runs.append([v, a, b])
        # 两段同限速之间的短空档补上
        i = 1
        while i < len(runs) - 1:
            v, a, b = runs[i]
            if v is None and b - a < MAX_GAP_M and runs[i - 1][0] is not None and runs[i - 1][0] == runs[i + 1][0]:
                runs[i - 1][2] = runs[i + 1][2]
                del runs[i:i + 2]
            else:
                i += 1
        # 太短的命中段不算
        for r in runs:
            if r[0] is not None and r[2] - r[1] < MIN_RUN_M:
                r[0] = None
        merged = []
        for v, a, b in runs:
            if merged and merged[-1][0] == v:
                merged[-1][2] = b
            else:
                merged.append([v, a, b])
        merged[0][1], merged[-1][2] = 0.0, total
        return [(a / total, b / total, v) for v, a, b in merged]


class Report:
    """覆盖率报告：替换了多少估算限速、和 OSM 标注对不上的有多少"""

    def __init__(self):
        self.km = collections.Counter()          # tagged / estimated_before / estimated_after / unknown / unknown_after / replaced:<name>
        self.scoped = collections.defaultdict(collections.Counter)   # 图层名 -> 同上，只算图层范围内的路
        # 并入之前和各图层比：(图层, 是不是估算, 我们的, 图层的) -> km。每月自动检查用它算和官方差多少
        self.versus = collections.Counter()
        self.agree_km = collections.Counter()
        self.disagree = collections.Counter()
        self.samples = []
        self.gaps = collections.defaultdict(list)   # 图层名 -> 范围内没替换掉的估算路段 [(米, 道路等级, 纬度, 经度, 原因)]

    def add(self, kind, meters, scopes=(), cls=None):
        self.km[kind] += meters / 1000
        for name in scopes:
            self.scoped[name][kind] += meters / 1000
            if cls:
                self.scoped[name][f'{kind}|{cls}'] += meters / 1000

    GAP_KEEP = 20
    GAP_MIN_M = 500

    def gap(self, overlays, pts, meters, cls, scopes):
        """图层范围内没替换掉的估算路段：只记 500 米以上的，每个图层留最长的 20 段"""
        if meters < self.GAP_MIN_M:
            return
        a, b = pts[0], pts[-1]
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        for o in overlays:
            if o.name not in scopes:
                continue
            reason = '有政府线段但对不上（方向、距离或重合太短）' if o.near(*mid) else '政府数据里没有这条路，或这段没有限速'
            g = self.gaps[o.name]
            g.append((meters, cls, round(mid[1], 5), round(mid[0], 5), reason))
            g.sort(key=lambda x: -x[0])
            del g[self.GAP_KEEP:]

    def disagreement(self, name, pts, osm, theirs, meters, risky=False):
        """明细只留有风险的（图层比 OSM 低 10 以上、又会被用上），最多 50 条，长的优先"""
        self.disagree[name] += 1
        if not risky:
            return
        mid = pts[len(pts) // 2]
        self.samples.append((name, round(mid[1], 5), round(mid[0], 5), osm, theirs, round(meters)))
        self.samples.sort(key=lambda x: -x[5])
        del self.samples[50:]

    def compare(self, overlays, pts, ours, estimated, meters):
        if not ours:
            return
        for o in overlays:
            for a, b, v in o.split(pts):
                if v is not None:
                    self.versus[o.name, int(estimated), ours, v] += meters * (b - a) / 1000

    def numbers(self):
        """给程序读的报告：各类里程，和各图层的比对"""
        return {'km': {k: round(v, 3) for k, v in sorted(self.km.items()) if '|' not in k},
                'versus': [[*k, round(v, 3)] for k, v in sorted(self.versus.items())]}

    def merge(self, other):
        self.km.update(other.km)
        self.versus.update(other.versus)
        for name, c in other.scoped.items():
            self.scoped[name].update(c)
        for name, g in other.gaps.items():
            mine = self.gaps[name]
            mine.extend(g)
            mine.sort(key=lambda x: -x[0])
            del mine[self.GAP_KEEP:]
        self.disagree.update(other.disagree)
        self.samples.extend(other.samples)
        self.samples.sort(key=lambda x: -x[5])
        del self.samples[50:]

    @staticmethod
    def _summary(km, label):
        total = km['tagged'] + km['estimated_before'] + km['unknown']
        if total <= 0:
            return [f'- {label}：没有路段']
        pct = lambda v: f'{v / total:.1%}'
        out = [f'- {label}：路网 {total:,.0f} km，OSM 标注 {pct(km["tagged"])}；'
               f'估算 {pct(km["estimated_before"])} → {pct(km["estimated_after"])}；'
               f'不知道限速 {pct(km["unknown"])} → {pct(km["unknown_after"])}']
        for key in sorted(k for k in km if k.startswith('replaced:') and '|' not in k):
            out.append(f'  - {key[9:]} 填上 {km[key]:,.0f} km（{pct(km[key])}），当标注限速用')
        for key in sorted(k for k in km if k.startswith('replaced_est:') and '|' not in k):
            out.append(f'  - {key[13:]} 填上 {km[key]:,.0f} km（{pct(km[key])}），按估算处理（多留余量），仍算在估算里')
        for key in sorted(k for k in km if k.startswith('kept_estimate:') and '|' not in k):
            out.append(f'  - {key[14:]} 比估值低、没用 {km[key]:,.0f} km（{pct(km[key])}），保留估值')
        if km['raised'] > 0:
            out.append(f'  - OSM 标注比政府数据低、改用政府的 {km["raised"]:,.0f} km（{pct(km["raised"])}），按估算处理，仍算在 OSM 标注里')
        return out

    @staticmethod
    def _comparison(km, name):
        """和 OSM 已标限速的路比对：一致、图层高、图层低，按长度；风险比例 = 会被用上却比 OSM 低 10 以上"""
        g = lambda k, c=None: km.get(f'{k}:{name}' + (f'|{c}' if c else ''), 0.0)
        total = g('cmp_agree') + g('cmp_higher') + g('cmp_lower')
        if total <= 0:
            return []
        pct = lambda v, t: f'{v / t:.1%}' if t > 0 else '—'
        out = ['', f'{name} 和 OSM 已标限速的路比对（{total:,.0f} km）：一致 {pct(g("cmp_agree"), total)}，'
                   f'{name} 更高 {pct(g("cmp_higher"), total)}，{name} 更低 {pct(g("cmp_lower"), total)}；'
                   f'**风险 {pct(g("cmp_risk"), g("cmp_used"))}**（{name} 不低于估值、会被用上，却比 OSM 低 10 以上，'
                   f'占会被用上的 {g("cmp_used"):,.0f} km）', '']
        classes = sorted({k.split('|', 1)[1] for k in km if k.startswith(f'cmp_agree:{name}|') or
                          k.startswith(f'cmp_higher:{name}|') or k.startswith(f'cmp_lower:{name}|')})
        rows = []
        for c in classes:
            t = g('cmp_agree', c) + g('cmp_higher', c) + g('cmp_lower', c)
            if t >= 1:
                rows.append((t, f'| {c} | {t:,.0f} | {pct(g("cmp_agree", c), t)} | {pct(g("cmp_higher", c), t)} | '
                                f'{pct(g("cmp_lower", c), t)} | {pct(g("cmp_risk", c), g("cmp_used", c))} |'))
        rows.sort(key=lambda r: -r[0])
        return out + ['| 道路等级 | 比对 km | 一致 | 更高 | 更低 | 风险 |', '|---|---|---|---|---|---|'] + [r for _, r in rows] + ['']

    @staticmethod
    def _by_class(km, name):
        classes = sorted({k.split('|', 1)[1] for k in km if '|' in k})
        if not classes:
            return []
        rows = []
        for c in classes:
            g = lambda kind: km.get(f'{kind}|{c}', 0.0)
            total = g('tagged') + g('estimated_before') + g('unknown')
            if total < 1:
                continue
            pct = lambda v: f'{v / total:.0%}'
            rows.append((total, f'| {c} | {total:,.0f} | {pct(g("tagged"))} | {pct(g("estimated_before"))} | '
                                f'{pct(g("estimated_after"))} | {pct(g("replaced:" + name) + g("replaced_est:" + name))} |'))
        rows.sort(key=lambda r: -r[0])
        if not rows:
            return []
        return ['', f'按道路等级（{name} 范围内）：', '',
                '| 道路等级 | 路网 km | OSM 标注 | 估算（替换前） | 估算（替换后） | 政府数据填上 |',
                '|---|---|---|---|---|---|'] + [r for _, r in rows] + ['']

    def markdown(self, title):
        km = self.km
        out = [f'#### {title}', '']
        out += self._summary(km, '全部')
        for name in sorted(self.scoped):
            out += self._summary(self.scoped[name], f'{name} 范围内')
            out += self._by_class(self.scoped[name], name)
            if self.gaps.get(name):
                out += ['', f'{name} 范围内没替换掉的最长几段估算路（500 米以上）：', '',
                        '| 长度 km | 道路等级 | 纬度 | 经度 | 原因 |', '|---|---|---|---|---|']
                out += [f'| {m / 1000:.1f} | {c} | {la} | {lo} | {r} |' for m, c, la, lo, r in self.gaps[name]]
                out.append('')
        for name in sorted(self.scoped):
            out += self._comparison(self.scoped[name], name)
        if self.samples:
            out += ['', '有风险的不一致（图层比 OSM 低 10 以上、会被用上），最长的 50 段：', '',
                    '| 来源 | 纬度 | 经度 | OSM | 对方 | 长度 m |', '|---|---|---|---|---|---|']
            out += [f'| {n} | {la} | {lo} | {a} | {b} | {m} |' for n, la, lo, a, b, m in self.samples]
        return '\n'.join(out + [''])


def scopes(overlays, pts):
    """这段路的中点落在哪些图层的范围里"""
    if not overlays or not pts:
        return ()
    a, b = pts[0], pts[-1]
    mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return tuple(o.name for o in overlays if o.covers(mid[0], mid[1]))


def length_m(pts):
    if len(pts) < 2:
        return 0.0
    k = math.cos(math.radians(pts[0][1]))
    return sum(math.hypot((q[0] - p[0]) * k, q[1] - p[1]) for p, q in zip(pts, pts[1:])) * M_PER_DEG


def compare_tagged(overlays, pts, osm_limit, report, meters, est=0, cls=None):
    """OSM 已标的路：只比对，不改。按图层切开的每一小段分别和 OSM 比（按长度算），分三种：
    一致（差不到 5）、图层更高、图层更低。
    “风险”：图层的值不低于这条路的估值（按 fill 的规则这时会用图层的值），却比 OSM 低 10 以上：
    如果当成标注限速，守规矩的司机可能被判超速。按估算处理（trust=estimated）时没有这个风险。"""
    scopes = tuple(o.name for o in overlays)
    for o in overlays:
        for a, b, v in o.split(pts):
            if v is None:
                continue
            m = meters * (b - a)
            diff = v - osm_limit
            kind = 'agree' if abs(diff) < 5 else 'higher' if diff > 0 else 'lower'
            report.add(f'cmp_{kind}:{o.name}', m, (o.name,), cls)
            if v >= est:
                report.add(f'cmp_used:{o.name}', m, (o.name,), cls)
                if osm_limit - v >= 10:
                    report.add(f'cmp_risk:{o.name}', m, (o.name,), cls)
            if kind != 'agree':
                report.disagreement(o.name, pts, osm_limit, v, m, risky=v >= est and osm_limit - v >= 10)
