#!/usr/bin/env python3
"""把 OpenStreetMap 的道路限速做成 App 里用的文件（格式见 Sources/DriveCore/SpeedLimits.swift）。

用法：
    pip install osmium
    python3 tools/build-speed-limits.py region.osm.pbf App/Resources/SpeedLimits.bin

数据来源 © OpenStreetMap contributors，ODbL 许可。
"""
import math, struct, sys
from collections import defaultdict

TILE = 2000                      # 格子边长，1e-5 度（0.02°）
PAD = 40                         # 路段外接框外扩，1e-5 度（约 30–40 米）
SIMPLIFY_M = 4.0                 # 抽稀：偏离不到这么多米的中间点去掉
MAX_SEG = 15000                  # 一段最长，1e-5 度；再长就切开（int16 放得下）

# 可以开车的路。service（停车场、小巷）、track 不要
ROADS = {'motorway', 'motorway_link', 'trunk', 'trunk_link', 'primary', 'primary_link', 'secondary',
         'secondary_link', 'tertiary', 'tertiary_link', 'unclassified', 'residential', 'living_street'}
# 没标限速时按道路类型估（居民区 50）。其余类型不估，记 0 = 不知道
DEFAULTS = {'residential': 50, 'living_street': 20, 'motorway': 100}


def parse_limit(v):
    """'50' / '50 km/h' / '30 mph' → km/h；看不懂返回 None"""
    if not v:
        return None
    v = v.strip().lower().split(';')[0]
    try:
        if 'mph' in v:
            return round(float(v.replace('mph', '').strip()) * 1.609344)
        return round(float(v.replace('km/h', '').replace('kph', '').strip()))
    except ValueError:
        return None


def simplify(pts, tol_m):
    """Douglas–Peucker。pts 是 (lon, lat) 度"""
    if len(pts) < 3:
        return pts
    k = math.cos(math.radians(pts[0][1]))
    xy = [(p[0] * 111320 * k, p[1] * 111320) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        ax, ay = xy[a]; bx, by = xy[b]
        dx, dy = bx - ax, by - ay
        n = math.hypot(dx, dy) or 1e-9
        best, bi = 0.0, -1
        for i in range(a + 1, b):
            d = abs((xy[i][0] - ax) * dy - (xy[i][1] - ay) * dx) / n
            if d > best:
                best, bi = d, i
        if best > tol_m:
            keep[bi] = True
            stack.append((a, bi)); stack.append((bi, b))
    return [p for p, k_ in zip(pts, keep) if k_]


def split(a, b):
    """太长的一段切成几段。坐标是 1e-5 度的整数"""
    n = max(1, math.ceil(max(abs(b[0] - a[0]), abs(b[1] - a[1])) / MAX_SEG))
    pts = [(round(a[0] + (b[0] - a[0]) * i / n), round(a[1] + (b[1] - a[1]) * i / n)) for i in range(n + 1)]
    return list(zip(pts[:-1], pts[1:]))


def write(tiles, out):
    keys = sorted(tiles)
    with open(out, 'wb') as f:
        f.write(b'DSL1' + struct.pack('<ii', TILE, len(keys)))
        first = 0
        for k in keys:
            f.write(struct.pack('<iiII', k[0], k[1], first, len(tiles[k])))
            first += len(tiles[k])
        for k in keys:
            ox, oy = k[0] * TILE, k[1] * TILE
            for (x1, y1, x2, y2, limit, flags) in tiles[k]:
                f.write(struct.pack('<hhhhBB', x1 - ox, y1 - oy, x2 - ox, y2 - oy, limit, flags))
    return first


def add(tiles, a, b, limit, flags):
    for p, q in split(a, b):
        if p == q:
            continue
        for tx in range((min(p[0], q[0]) - PAD) // TILE, (max(p[0], q[0]) + PAD) // TILE + 1):
            for ty in range((min(p[1], q[1]) - PAD) // TILE, (max(p[1], q[1]) + PAD) // TILE + 1):
                tiles[(tx, ty)].append((p[0], p[1], q[0], q[1], limit, flags))


def main(src, out):
    import osmium

    tiles = defaultdict(list)
    stats = defaultdict(int)

    class Handler(osmium.SimpleHandler):
        def way(self, w):
            hw = w.tags.get('highway')
            if hw not in ROADS or w.tags.get('access') in ('private', 'no'):
                return
            limit = parse_limit(w.tags.get('maxspeed'))
            flags = 0
            if limit is None:
                limit = DEFAULTS.get(hw, 0)
                flags = 1 if limit else 0
                stats['estimated' if limit else 'unknown'] += 1
            else:
                stats['tagged'] += 1
            limit = max(0, min(255, limit))
            try:
                pts = [(n.lon, n.lat) for n in w.nodes]
            except osmium.InvalidLocationError:
                return
            pts = simplify(pts, SIMPLIFY_M)
            e5 = [(round(p[0] * 1e5), round(p[1] * 1e5)) for p in pts]
            for a, b in zip(e5[:-1], e5[1:]):
                add(tiles, a, b, limit, flags)

    Handler().apply_file(src, locations=True)
    n = write(tiles, out)
    print('ways:', dict(stats))
    print('tiles: %d, stored segments: %d, file: %.1f MB' % (len(tiles), n, (12 + 16 * len(tiles) + 10 * n) / 1e6))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
