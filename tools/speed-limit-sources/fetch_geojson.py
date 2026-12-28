#!/usr/bin/env python3
"""把整份下载的 GeoJSON 限速图层存成 GeoJSON 行，properties.limit = km/h。
给 tools/build-speed-limits-overture.py 的 --overlay 用（docs/speed-limits.md）。只取几何和限速，不取别的字段。

    fetch_geojson.py --url https://…/x.geojson --field speed_limit --where "zone_conditions=Normal Operation" --out gov.geojsonl

--where 字段=值1|值2：字段里含有其中一个才要（分时段的学校区、可变限速不能当平时的限速）。
折线拉直到 3 米以内：几百万个点会撑满内存。
"""
import argparse, json, re, sys, time

SIMPLIFY_DEG = 3 / 111_320
MIN_KEPT = 0.8          # 能用的少于八成，当作格式变了，不用


def wanted(props, where):
    if not where:
        return True
    key, _, values = where.partition('=')
    got = props.get(key)
    got = ' '.join(map(str, got)) if isinstance(got, list) else str(got or '')
    return any(v in got for v in values.split('|'))


def limit_of(value):
    """'80'、80、'80 km/h' → 80；别的单位、读不懂的返回 None"""
    m = re.fullmatch(r'\s*(\d+)(?:\.0+)?\s*(?:km/h)?\s*', str(value if value is not None else ''))
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def parse(features, field, where=''):
    """→ 逐条给出 [(折线, km/h)]；没有几何、没有限速或不要的给空列表"""
    from shapely import simplify
    from shapely.geometry import LineString, MultiLineString
    from shapely.ops import linemerge
    for f in features:
        p, g = f.get('properties') or {}, f.get('geometry') or {}
        v = limit_of(p.get(field)) if wanted(p, where) else None
        if v is None or g.get('type') not in ('LineString', 'MultiLineString'):
            yield []
            continue
        parts = [g['coordinates']] if g['type'] == 'LineString' else g['coordinates']
        parts = [[q[:2] for q in part] for part in parts if len(part) > 1]
        if len(parts) > 1:
            merged = linemerge(MultiLineString(parts))
            parts = [list(m.coords) for m in getattr(merged, 'geoms', [merged])]
        yield [([[round(x, 6), round(y, 6)] for x, y in simplify(LineString(q), SIMPLIFY_DEG).coords], v) for q in parts]


MONTHS = 'january february march april may june july august september october november december'.split()


def newest(package, fallback):
    """目录网站（CKAN）的一条数据里，名字带“月份 年份”的 GeoJSON 文件，挑最新的；找不到用 fallback"""
    best = (0, 0, fallback)
    for r in package.get('result', {}).get('resources', []):
        m = re.search(r'(' + '|'.join(MONTHS) + r')\s+(20\d\d)', str(r.get('name', '')).lower())
        if m and str(r.get('format', '')).lower() == 'geojson' and r.get('url'):
            best = max(best, (int(m.group(2)), MONTHS.index(m.group(1)) + 1, r['url']))
    return best[2]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--url', required=True)
    ap.add_argument('--ckan', help='文件每月换网址时：目录网站的 package_show 地址，取最新一个月的，查不到用 --url')
    ap.add_argument('--field', required=True)
    ap.add_argument('--where', default='')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    import requests
    if a.ckan:
        try:
            a.url = newest(requests.get(a.ckan, headers={'User-Agent': 'speed-limit-tiles'}, timeout=60).json(), a.url)
        except Exception as e:
            print('  查不到最新的文件：', e, file=sys.stderr)
        print(f'文件：{a.url}')
    for i in range(4):
        try:
            r = requests.get(a.url, headers={'User-Agent': 'speed-limit-tiles'}, timeout=300)
            r.raise_for_status()
            break
        except Exception as e:
            print('  ', e, file=sys.stderr)
            if i == 3:
                sys.exit(f'下载失败：{a.url}')
            time.sleep(5 * (i + 1))
    features = json.loads(r.content)['features']
    del r
    kept = lines = 0
    with open(a.out, 'w', encoding='utf-8') as f:
        for got in parse(features, a.field, a.where):
            kept += bool(got)
            for pts, v in got:
                lines += 1
                f.write(json.dumps({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': pts},
                                    'properties': {'limit': v}}) + '\n')
    if not features or kept < MIN_KEPT * len(features):
        sys.exit(f'{len(features)} 个要素里只读出 {kept} 个，格式可能变了')
    print(f'共 {lines} 条有限速的线（{len(features)} 个要素，用了 {kept} 个）→ {a.out}')


if __name__ == '__main__':
    main()
