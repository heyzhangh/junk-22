#!/usr/bin/env python3
"""把 CityGML 的限速图层（每个要素一条折线加几个 gen:*Attribute）存成 GeoJSON 行，properties.limit = km/h。
给 tools/build-speed-limits-overture.py 的 --overlay 用（docs/speed-limits.md）。只取几何和限速，不取别的字段。

    fetch_gml.py --url https://…/x.gml --field SPEED_LIMIT --out gov.geojsonl

坐标系看文件里的 srsName，用 pyproj 换成经纬度。
"""
import argparse, json, re, sys, time

MEMBER = re.compile(r'<core:cityObjectMember>.*?</core:cityObjectMember>', re.S)
LINE = re.compile(r'<gml:LineString([^>]*)>\s*<gml:posList[^>]*>([^<]+)<', re.S)
MIN_KEPT = 0.8          # 能用的少于八成，当作格式变了，不用


def parse(text, field, to_lonlat):
    """→ (要素数, [(折线, km/h)])。to_lonlat(EPSG 号, xs, ys) → (lons, lats)"""
    value = re.compile(r'name="%s">\s*<gen:value>\s*(\d+)\s*km/h\s*<' % re.escape(field))
    total, out = 0, []
    for m in MEMBER.findall(text):
        total += 1
        v = value.search(m)
        if not v:
            continue
        for attrs, body in LINE.findall(m):
            epsg = re.search(r'EPSG:+(\d+)', attrs)
            dim = re.search(r'srsDimension="(\d)"', attrs)
            if not epsg:
                continue
            xs = [float(x) for x in body.split()]
            n = int(dim.group(1)) if dim else 2
            if len(xs) < 2 * n or len(xs) % n:
                continue
            lons, lats = to_lonlat(int(epsg.group(1)), xs[0::n], xs[1::n])
            out.append(([[round(a, 7), round(b, 7)] for a, b in zip(lons, lats)], int(v.group(1))))
    return total, out


def converter():
    import pyproj
    cache = {}

    def to_lonlat(epsg, xs, ys):
        if epsg not in cache:
            cache[epsg] = pyproj.Transformer.from_crs(epsg, 4326, always_xy=True)
        return cache[epsg].transform(xs, ys)
    return to_lonlat


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--url', required=True)
    ap.add_argument('--field', required=True)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    import requests
    for i in range(4):
        try:
            r = requests.get(a.url, headers={'User-Agent': 'speed-limit-tiles'}, timeout=120)
            r.raise_for_status()
            break
        except Exception as e:
            print('  ', e, file=sys.stderr)
            if i == 3:
                sys.exit(f'下载失败：{a.url}')
            time.sleep(5 * (i + 1))
    r.encoding = 'utf-8'
    total, lines = parse(r.text, a.field, converter())
    if not total or len(lines) < MIN_KEPT * total:
        sys.exit(f'{total} 个要素里只读出 {len(lines)} 条限速，格式可能变了')
    with open(a.out, 'w', encoding='utf-8') as f:
        for pts, v in lines:
            f.write(json.dumps({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': pts},
                                'properties': {'limit': v}}) + '\n')
    print(f'共 {len(lines)} 条有限速的线（{total} 个要素）→ {a.out}')


if __name__ == '__main__':
    main()
