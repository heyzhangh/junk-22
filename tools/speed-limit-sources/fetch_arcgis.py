#!/usr/bin/env python3
"""从 ArcGIS 的要素服务下载政府开放数据的限速图层，存成 GeoJSON 行（每行一个 Feature，properties.limit = km/h）。
给 tools/build-speed-limits-overture.py 的 --overlay 用（docs/speed-limits.md，D107）。

只在公开仓库的工作流里跑（这个云端环境连不上 ArcGIS）。只取几何和限速两样，不取别的字段。

用法：
  # 给 ArcGIS Online 的条目编号：自动找到服务、图层和限速字段
  fetch_arcgis.py --item <条目编号> --bbox=西,南,东,北 --out gov.geojsonl
  # 已知图层地址和字段时直接给
  fetch_arcgis.py --layer https://…/FeatureServer/0 --field SPEED_LIMIT --bbox=… --out x.geojsonl

  # 上千万条的全国图层：按编号区间并行取，不先要编号清单，不按范围筛
  fetch_arcgis.py --layer … --field SPEED_LIMIT --mph --step 10000 --out x.geojsonl

字段是 mph 时加 --mph，按 km/h 存（四舍五入到 5；--step 时按整 5 英里准确换算，和 OSM 的 mph 标注对得上）。
"""
import argparse, json, re, sys, time
from concurrent.futures import ThreadPoolExecutor

ARCGIS = 'https://www.arcgis.com/sharing/rest/content/items/'
SPEED_FIELD = re.compile(r'speed', re.I)
NUMBER = re.compile(r'\d+(\.\d+)?')
PAGE = 2000


def get(session, url, params, tries=4):
    for i in range(tries):
        try:
            r = session.get(url, params=params, timeout=90)
            if r.status_code == 200:
                j = r.json()
                if 'error' not in j:
                    return j
                print('  服务报错：', j['error'], file=sys.stderr)
            else:
                print(f'  HTTP {r.status_code}', file=sys.stderr)
        except Exception as e:      # 网络断了、超时：等一会儿再试
            print('  ', e, file=sys.stderr)
        time.sleep(5 * (i + 1))
    sys.exit(f'下载失败：{url}')


def discover(session, item):
    """条目编号 → (图层地址, 限速字段)。挑第一个是线、而且有名字里带 speed 的数值字段的图层"""
    info = get(session, ARCGIS + item, {'f': 'json'})
    url = (info.get('url') or '').rstrip('/')
    if not url:
        sys.exit(f'条目 {item} 没有服务地址')
    layers = [url] if re.search(r'/\d+$', url) else [
        f"{url}/{l['id']}" for l in get(session, url, {'f': 'json'}).get('layers', [])]
    for layer in layers:
        meta = get(session, layer, {'f': 'json'})
        if meta.get('geometryType') != 'esriGeometryPolyline':
            continue
        numeric = {'esriFieldTypeInteger', 'esriFieldTypeSmallInteger', 'esriFieldTypeDouble', 'esriFieldTypeSingle'}
        cand = [f for f in meta.get('fields', []) if SPEED_FIELD.search(f['name'])
                and f.get('type') in numeric | {'esriFieldTypeString'}]
        cand.sort(key=lambda f: f.get('type') == 'esriFieldTypeString')     # 数值字段优先
        if cand:
            print(f'图层 {layer}（{meta.get("name")}），限速字段 {cand[0]["name"]}（候选：{[f["name"] for f in cand]}）')
            return layer, cand[0]['name']
    sys.exit(f'条目 {item} 里没找到带限速字段的线图层')


def fetch(session, layer, field, bbox, out, mph=False):
    """按 OBJECTID 区间分批取，不用 resultOffset：ArcGIS 托管服务的 offset 翻到十几万条以后会报 400
    “Unable to perform query”（2026-12-18 首跑就卡在 15 万条）。
    先用 returnIdsOnly 拿到全部要取的编号，每批取编号连续的一段（where 里写区间，网址不会太长）"""
    west, south, east, north = bbox
    meta = get(session, layer, {'f': 'json'})
    oid = meta.get('objectIdField') or next((f['name'] for f in meta.get('fields', [])
                                             if f.get('type') == 'esriFieldTypeOID'), 'OBJECTID')
    page = max(1, min(PAGE, int(meta.get("maxRecordCount") or PAGE)))
    base = {
        'where': f'{field} IS NOT NULL',
        'geometry': f'{west},{south},{east},{north}',
        'geometryType': 'esriGeometryEnvelope',
        'inSR': 4326,
        'spatialRel': 'esriSpatialRelIntersects',
    }
    ids = get(session, layer + '/query', dict(base, returnIdsOnly='true', f='json')).get('objectIds') or []
    ids = sorted(int(x) for x in ids)
    print(f'要取 {len(ids)} 条（编号字段 {oid}，每批 {page} 条）')
    n = done = 0
    with open(out, 'w', encoding='utf-8') as fh:
        for k in range(0, len(ids), page):
            lo, hi = ids[k], ids[min(k + page, len(ids)) - 1]
            j = get(session, layer + '/query', dict(base, where=f'({base["where"]}) AND {oid} >= {lo} AND {oid} <= {hi}',
                                                     outFields=field, returnGeometry='true', outSR=4326, f='geojson'))
            feats = j.get('features') or []
            for f in feats:
                m = NUMBER.search(str((f.get('properties') or {}).get(field) or ''))
                if not m or not f.get('geometry'):
                    continue
                v = float(m.group())
                if v <= 0:
                    continue
                kmh = round(v * 1.609344 / 5) * 5 if mph else round(v)
                fh.write(json.dumps({'type': 'Feature', 'geometry': f['geometry'], 'properties': {'limit': kmh}}) + '\n')
                n += 1
            before, done = done, done + len(feats)
            if done // 50_000 > before // 50_000:
                print(f'  已下载 {done} 条')
    print(f'共 {n} 条有限速的线 → {out}')


def fetch_ranges(session, layer, field, out, step, mph=False, workers=6):
    """上千万条的图层：returnIdsOnly 会超时，直接按编号一段一段取，几段同时取。
    没取全就退出"""
    meta = get(session, layer, {'f': 'json'})
    oid = meta.get('objectIdField') or 'OBJECTID'
    stat = [{'statisticType': 'max', 'onStatisticField': oid, 'outStatisticFieldName': 'top'}]
    top = get(session, layer + '/query', {'f': 'json', 'where': '1=1', 'outStatistics': json.dumps(stat)})['features'][0]['attributes']['top']
    factor = max(1, -(-step // int(meta.get('maxRecordCount') or PAGE)))

    def batch(lo, hi):
        j = get(session, layer + '/query', {
            'f': 'geojson', 'where': f'{oid} >= {lo} AND {oid} < {hi} AND {field} IS NOT NULL', 'outFields': field,
            'outSR': 4326, 'geometryPrecision': 5, 'maxAllowableOffset': 0.00002, 'maxRecordCountFactor': factor})
        if j.get('exceededTransferLimit') or (j.get('properties') or {}).get('exceededTransferLimit'):
            if hi - lo < 2:
                sys.exit(f'编号 {lo} 一条都取不下来')
            mid = (lo + hi) // 2
            return batch(lo, mid) + batch(mid, hi)
        rows = []
        for f in j.get('features') or []:
            v = (f.get('properties') or {}).get(field)
            if not f.get('geometry') or not isinstance(v, (int, float)):
                continue
            if mph and (v % 5 or not 10 <= v <= 85):      # 999 之类的占位值
                continue
            rows.append(json.dumps({'type': 'Feature', 'geometry': f['geometry'],
                                    'properties': {'limit': round(v * 1.609344) if mph else round(v)}}) + '\n')
        return rows

    n = 0
    with open(out, 'w', encoding='utf-8') as fh, ThreadPoolExecutor(workers) as pool:
        for rows in pool.map(lambda lo: batch(lo, lo + step), range(0, top + 1, step)):
            fh.writelines(rows)
            n += len(rows)
    print(f'编号到 {top}，共 {n} 条有限速的线 → {out}')
    if not n:
        sys.exit('一条都没取到')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--item', help='ArcGIS Online 条目编号')
    ap.add_argument('--layer', help='要素图层地址（…/FeatureServer/0）')
    ap.add_argument('--field', help='限速字段名')
    ap.add_argument('--bbox', help='西,南,东,北（度）；用 --step 时不要')
    ap.add_argument('--mph', action='store_true', help='字段单位是 mph')
    ap.add_argument('--step', type=int, default=0, help='按编号区间取，每段这么多条（上千万条的图层用 10000）')
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    import requests
    s = requests.Session()
    s.headers['User-Agent'] = 'speed-limit-tiles'
    if a.layer and a.field:
        layer, field = a.layer.rstrip('/'), a.field
    elif a.item:
        layer, field = discover(s, a.item)
    else:
        sys.exit('要给 --item，或者 --layer 加 --field')
    if a.step:
        return fetch_ranges(s, layer, field, a.out, a.step, a.mph)
    if not a.bbox:
        sys.exit('要给 --bbox 或 --step')
    fetch(s, layer, field, tuple(float(v) for v in a.bbox.split(',')), a.out, a.mph)


if __name__ == '__main__':
    main()
