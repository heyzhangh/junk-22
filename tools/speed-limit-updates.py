#!/usr/bin/env python3
"""生成限速更新包（只含改了的路段），配合底图 SpeedLimits.bin 用。

格式见 Sources/DriveCore/SpeedLimitUpdates.swift。三个子命令：

  law   BASE.bin LAWS.csv OUT.json [--updated YYYY-MM-DD]
        按法规表（每行一段：起止坐标、旧限速、新限速、生效日期）在底图上找出那段路，
        底图里还是旧限速的路段做成 law 记录：生效日前旧限速，生效日起新限速。

  diff  OLD.bin NEW.bin OUT.json --date YYYY-MM-DD [--updated YYYY-MM-DD]
        新一版地图数据和旧底图比，限速不一样的路段做成 map 记录：
        DATE（新数据的日期）之前还按旧值，之后按新值；底图里原来没有的路段也从 DATE 起。
        换底图之前先跑这个，就不用整份换底图。

  pack  ALL.json IN.json [IN.json ...] --out PACK.json [--updated YYYY-MM-DD]
        把 IN 合并进累计文件 ALL.json（同一个 id，updated 新的为准），
        PACK.json 里只放这次新加或改了的记录，拿去手机上导入。

地图本来就标错的（correction）手写，时间线也要写改正的日期，不往前追溯。
每个包带校验码（和 App 里 SpeedLimitUpdatePack.checksum 同一个算法），写出前会检查每条记录。

只用 Python 标准库。
"""
import argparse, bisect, collections, csv, datetime, heapq, json, math, re, struct, sys

FORMAT = "drive-score-speed-limit-updates"


def today():
    return datetime.date.today().isoformat()


# ---------- 底图 ----------

def read_base(path):
    """读 DSL1 底图，返回去重后的路段 {((x1,y1),(x2,y2)): (limit, estimated)}，坐标是 1e-5 度"""
    d = open(path, "rb").read()
    if d[:4] != b"DSL1":
        sys.exit(f"{path} 不是限速底图文件")
    tile, n = struct.unpack_from("<ii", d, 4)
    base = 12 + 16 * n
    segs = {}
    for i in range(n):
        tx, ty, first, cnt = struct.unpack_from("<iiII", d, 12 + 16 * i)
        ox, oy = tx * tile, ty * tile
        for j in range(cnt):
            x1, y1, x2, y2, lim, fl = struct.unpack_from("<hhhhBB", d, base + 10 * (first + j))
            a, b = (x1 + ox, y1 + oy), (x2 + ox, y2 + oy)
            if a > b:
                a, b = b, a            # 路段没有方向
            segs[(a, b)] = (lim, fl & 1)
    return segs


def meters(a, b):
    k = math.cos(math.radians(a[1] / 1e5))
    return math.hypot((a[0] - b[0]) * k, a[1] - b[1]) * 1.1132


# ---------- law：在底图上找出法规表里的那段路 ----------

class Graph:
    def __init__(self, segs):
        self.adj = collections.defaultdict(list)
        for (a, b), (lim, est) in segs.items():
            L = meters(a, b)
            self.adj[a].append((b, L, lim, est))
            self.adj[b].append((a, L, lim, est))
        # 只在最大的连通块里找路
        comp, sizes = {}, collections.Counter()
        cid = 0
        for n0 in self.adj:
            if n0 in comp:
                continue
            cid += 1
            st = [n0]
            comp[n0] = cid
            while st:
                u = st.pop()
                sizes[cid] += 1
                for v, *_ in self.adj[u]:
                    if v not in comp:
                        comp[v] = cid
                        st.append(v)
        giant = sizes.most_common(1)[0][0]
        self.fast = sorted(n for n, es in self.adj.items() if comp[n] == giant
                           and any(e[2] >= 90 or (e[3] and e[2] == 100) for e in es))

    def snap(self, lat, lon):
        p = (round(lon * 1e5), round(lat * 1e5))
        lo = bisect.bisect_left(self.fast, (p[0] - 8000, -10 ** 9))
        hi = bisect.bisect_right(self.fast, (p[0] + 8000, 10 ** 9))
        best, bd = None, 1e18
        for n in self.fast[lo:hi]:
            if abs(n[1] - p[1]) > 8000:
                continue
            dd = meters(n, p)
            if dd < bd:
                best, bd = n, dd
        return best, bd

    def route(self, A, B):
        """A、B 是 (lat, lon)。偏向走高速：低速路加权"""
        s, ds = self.snap(*A)
        t, dt = self.snap(*B)
        if s is None or t is None:
            return None
        D, prev, pq = {s: 0}, {}, [(0, s)]
        while pq:
            c, u = heapq.heappop(pq)
            if u == t:
                break
            if c > D.get(u, 1e18):
                continue
            for v, L, lim, est in self.adj[u]:
                w = L * (1 if lim >= 90 else 1.3 if lim >= 80 else 2 if lim >= 70
                         else 2.5 if (lim == 0 or (est and lim == 100)) else 6)
                if c + w < D.get(v, 1e18):
                    D[v] = c + w
                    prev[v] = u
                    heapq.heappush(pq, (c + w, v))
        if t not in prev:
            return None
        pts, u = [t], t
        while u != s:
            u = prev[u]
            pts.append(u)
        return pts[::-1], ds, dt


def near_route(segs, routes, old_kmh, max_m=150, min_cos=0.87):
    """底图里限速是 old_kmh、离路线不到 150 米、和路线基本平行（30 度内）的路段。两个方向的车道都会选上"""
    CELL = 500
    G = collections.defaultdict(list)
    for pts in routes:
        for a, b in zip(pts, pts[1:]):
            for gx in range(min(a[0], b[0]) // CELL - 1, max(a[0], b[0]) // CELL + 2):
                for gy in range(min(a[1], b[1]) // CELL - 1, max(a[1], b[1]) // CELL + 2):
                    G[(gx, gy)].append((a, b))
    out = []
    for (p, q), (lim, est) in segs.items():
        if lim != old_kmh:
            continue
        mx, my = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2
        K = math.cos(math.radians(my / 1e5)) * 1.1132
        KY = 1.1132
        vx, vy = (q[0] - p[0]) * K, (q[1] - p[1]) * KY
        vl = math.hypot(vx, vy)
        if vl < 1:
            continue
        for a, b in G.get((int(mx // CELL), int(my // CELL)), ()):
            ux, uy = (b[0] - a[0]) * K, (b[1] - a[1]) * KY
            ul = math.hypot(ux, uy)
            if ul < 1:
                continue
            px, py = (mx - a[0]) * K, (my - a[1]) * KY
            t = max(0, min(1, (px * ux + py * uy) / ul ** 2))
            if math.hypot(px - t * ux, py - t * uy) > max_m:
                continue
            if abs(vx * ux + vy * uy) / (vl * ul) < min_cos:
                continue
            out.append((p, q))
            break
    return sorted(out)


def cmd_law(a):
    segs = read_base(a.base)
    g = Graph(segs)
    rows = list(csv.DictReader(open(a.laws, encoding="utf-8-sig")))
    records = []
    for r in rows:
        A = (float(r["a_lat"]), float(r["a_lon"]))
        B = (float(r["b_lat"]), float(r["b_lon"]))
        routes = []
        for x, y in ((A, B), (B, A)):          # 两个方向都走一遍，分开的车道都能找到
            res = g.route(x, y)
            if res:
                routes.append(res[0])
        if not routes:
            print(f"{r['id']}: 找不到路线，跳过", file=sys.stderr)
            continue
        old, new = int(r["old_kmh"]), int(r["new_kmh"])
        hit = near_route(segs, routes, old)
        km = sum(meters(p, q) for p, q in hit) / 1000
        print(f"{r['id']} {r['hwy']} {r['from']} → {r['to']}：{len(hit)} 段，约 {km:.1f} 公里（两个方向合计）是 {old}，"
              f"{r['effective']} 起改 {new}", file=sys.stderr)
        if not hit:
            continue
        records.append({
            "id": r["id"],
            "updated": a.updated,
            "kind": "law",
            "name": f"{r['hwy']} {r['from']} → {r['to']}",
            "source": r.get("source") or None,
            "limits": [{"kmh": old}, {"from": r["effective"], "kmh": new}],
            "segs": [[p[0], p[1], q[0], q[1]] for p, q in hit],
        })
    write_pack(a.out, records)


# ---------- diff：新地图数据和旧底图比 ----------

def cmd_diff(a):
    old = read_base(a.old)
    new = read_base(a.new)
    groups = collections.defaultdict(list)     # (格子, 旧限速, 新限速) -> 路段
    for key, (lim, est) in new.items():
        if lim == 0 or est:
            continue                           # 新数据里没写限速、或者是估的，不当改动
        prev = old.get(key)
        if prev is not None and prev[0] == lim:
            continue
        oldlim = prev[0] if prev and not prev[1] and prev[0] > 0 else None
        tile = (key[0][0] // 2000, key[0][1] // 2000)
        groups[(tile, oldlim, lim)].append(key)
    records = []
    for (tile, oldlim, lim), keys in sorted(groups.items(), key=lambda x: (x[0][0], x[0][1] or 0, x[0][2])):
        steps = [{"from": a.date, "kmh": lim}] if oldlim is None else [{"kmh": oldlim}, {"from": a.date, "kmh": lim}]
        records.append({
            "id": f"map-{a.date}-{tile[0]}_{tile[1]}-{oldlim or 0}-{lim}",
            "updated": a.updated,
            "kind": "map",
            "source": f"OpenStreetMap {a.date}",
            "limits": steps,
            "segs": [[p[0], p[1], q[0], q[1]] for p, q in sorted(keys)],
        })
    print(f"{sum(len(r['segs']) for r in records)} 段路限速不一样，{len(records)} 条记录", file=sys.stderr)
    write_pack(a.out, records)


# ---------- pack：合并进累计文件，只输出改了的 ----------

def load_records(path):
    try:
        p = json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return []
    if p.get("format") != FORMAT or p.get("version") != 1:
        sys.exit(f"{path} 不是限速更新包")
    if p.get("checksum") != checksum(p["records"]):
        sys.exit(f"{path} 校验码对不上")
    return p["records"]


def checksum(records):
    """和 App 一样：每条记录一行，字段用制表符隔开，FNV-1a 64 位"""
    lines = []
    for r in records:
        steps = ",".join(f"{s.get('from') or ''}:{int(s['kmh'])}" for s in r["limits"])
        segs = ",".join(str(v) for seg in r["segs"] for v in seg)
        lines.append("\t".join([r["id"], r["updated"], r["kind"], "1" if r.get("deleted") else "0",
                                r.get("name") or "", r.get("source") or "", steps, segs]))
    h = 0xcbf29ce484222325
    for b in "\n".join(lines).encode("utf-8"):
        h ^= b
        h = (h * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def validate(records):
    day = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
    seen = set()
    for r in records:
        who = f"记录 {r.get('id')}"
        if not r.get("id") or r["id"] in seen:
            sys.exit(f"{who}：编号为空或重复")
        seen.add(r["id"])
        if not day.match(r.get("updated", "")):
            sys.exit(f"{who}：修改日期不对")
        if r.get("deleted"):
            continue
        steps = r.get("limits") or []
        prev = None
        for i, st in enumerate(steps):
            k = st.get("kmh")
            if not isinstance(k, (int, float)) or k != int(k) or not 5 <= k <= 200:
                sys.exit(f"{who}：限速不对")
            f = st.get("from")
            if f is None:
                if i:
                    sys.exit(f"{who}：只有第一步可以不写日期")
            else:
                if not day.match(f) or (prev and f <= prev):
                    sys.exit(f"{who}：生效日期不对或没按先后排")
                prev = f
        if not steps or steps[-1].get("from") is None:
            sys.exit(f"{who}：最后一步要写生效日期（不往前追溯）")
        if not r.get("segs") or any(len(sg) != 4 for sg in r["segs"]):
            sys.exit(f"{who}：路段不对")


def write_pack(path, records, generated=None):
    validate(records)
    p = {"format": FORMAT, "version": 1, "generated": generated or today(), "checksum": checksum(records),
         "records": records}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        f.write("\n")


def cmd_pack(a):
    existing = load_records(a.all)
    by_id = {r["id"]: r for r in existing}
    order = [r["id"] for r in existing]
    changed = []
    for path in a.inputs:
        for r in load_records(path):
            old = by_id.get(r["id"])
            if old is not None and old["updated"] > r["updated"]:
                continue                       # 累计文件里的更新
            if old == r:
                continue
            if old is None:
                order.append(r["id"])
            by_id[r["id"]] = r
            changed = [c for c in changed if c["id"] != r["id"]] + [r]
    write_pack(a.all, [by_id[i] for i in order], a.updated)
    write_pack(a.out, changed, a.updated)
    print(f"累计 {len(order)} 条；这次的更新包 {len(changed)} 条 → {a.out}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("law")
    p.add_argument("base"); p.add_argument("laws"); p.add_argument("out")
    p.add_argument("--updated", default=today())
    p.set_defaults(fn=cmd_law)
    p = sub.add_parser("diff")
    p.add_argument("old"); p.add_argument("new"); p.add_argument("out")
    p.add_argument("--date", required=True); p.add_argument("--updated", default=today())
    p.set_defaults(fn=cmd_diff)
    p = sub.add_parser("pack")
    p.add_argument("all"); p.add_argument("inputs", nargs="+")
    p.add_argument("--out", required=True); p.add_argument("--updated", default=today())
    p.set_defaults(fn=cmd_pack)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
