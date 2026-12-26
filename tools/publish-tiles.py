#!/usr/bin/env python3
"""把限速区块从数据仓的 Release 发布到正式托管（Cloudflare Workers 静态文件），再从公开地址核对（D177，docs/speed-limits.md）。

    pip install requests
    python3 tools/publish-tiles.py --source https://github.com/<仓>/releases/download
    加 --build-only <目录>：只备好文件，不部署

密钥只从环境变量 CLOUDFLARE_API_TOKEN 读（wrangler 自己读），不接受命令行参数，也不打印。

只传文件，没有 Worker 代码：这种请求免费、不限量，也不占账号每天 10 万次的 Worker 额度。不要给它加代码（main）。

做的事：
  1. 查域名和 Worker 名字。已经有人用、又不是我们建的，就停下：wrangler 在自动环境里会直接覆盖
  2. 读来源的清单（来源没有这个目录就跳过），下载清单里的块，对大小和 SHA-256。线上的版本更新时停下，不倒退
  3. 上一版的块也带上：手机上的旧清单最多用 7 天，指向的块还得在
  4. 用 wrangler 一次换掉全部文件。中途失败时线上还是旧的
     部署后再查一次：它必须没有代码（has_modules 是 false），否则请求会计费
  5. 地区名单（Content/speed-regions.json）包上校验码，作为 regions.json 一起发。App 按它决定在哪里显示限速、去哪个目录下载，
     加国家不用发新版。名单里的每个地区都要有数据；改了内容，version 也要变大。
     d1、d2 的位置和格式不变：1.0 以前的 App 不看名单，照旧直接读
  6. 像 App 一样从公开地址拿清单和几个块对一遍；没有的文件要回 404
  7. 发一批乱编路径、带查询串、POST 的请求，印出起止时间：拿去查用量，这些不该算进 Worker 调用次数
任何一步不对就以非 0 退出。部署以后才发现不对（第 4 步后半到第 7 步），先自动退回部署前的那一版。
"""
import argparse, concurrent.futures, hashlib, json, os, random, re, shutil, socket, subprocess, sys, tempfile, time

# 公开地址，都指向同一个 Worker、同一份文件。第一个是拿来判断线上版本的，每个都要核对。
# 只加不删：旧版 App 写死了 tiles.mrhao.cc。加进这里再发布，wrangler 就会在 Cloudflare 上加好这个地址；
# App 用哪个看 project.yml 的 DS_SPEED_LIMIT_HOST
HOSTS = ['tiles.mrhao.cc', 'tiles.snowlit.dev']
NAME = 'roadlark-tiles'     # 账号里还有别的 Worker，名字不能重
WRANGLER = 'wrangler@4.176.2'
MARK = 'publish-tiles.py'   # 每次部署都带上这句说明，用来认出是我们建的
API = 'https://api.cloudflare.com/client/v4'
MAX_FILES, MAX_BYTES = 20000, 25 * 1024 * 1024       # 免费套餐的上限
UA = {'User-Agent': 'DriveScore'}                    # 和 App 一样，顺便查出防火墙拦不拦

# 顺带发布的文件：编译仓里的位置 → 网址里的名字。给审核员导入的虚构行程，提审当天重新生成后再跑一次
REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
EXTRAS = {'Support/review-demo.drivescore': 'roadlark-demo.drivescore'}

# 块的目录带版本号，内容不会变；清单每月换
def headers(regions):
    each = ''.join(f'''/{r}-*
  Cache-Control: public, max-age=31536000, immutable
/{r}/*
  Cache-Control: public, max-age=300
''' for r in regions)
    return each + '''/regions.json
  Cache-Control: public, max-age=300
/roadlark-demo.drivescore
  Content-Disposition: attachment; filename="roadlark-demo.drivescore"
  Cache-Control: no-cache
'''

LIST = 'Content/speed-regions.json'
LEVEL = 1      # 名单里地区的写法，和 App 的 SpeedLimitRegions.level 一致

STEP = 'start'


class Stop(Exception):
    pass


def step(name):
    """走到哪一步了：公开日志只印这个"""
    global STEP
    STEP = name


def get(session, url, tries=4):
    """404 返回 None；其他错误重试几次，还不行就停"""
    why = ''
    for i in range(tries):
        try:
            r = session.get(url, headers=UA, timeout=60)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.content
            why = f'HTTP {r.status_code}'
        except Exception as e:
            why = type(e).__name__
        if i + 1 < tries:
            time.sleep(3 ** i)
    raise Stop(f'下载失败（{why}）：{url}')


def tile_key(region, entry):
    """清单条目 → 网址里的位置。清单的 path 是相对清单目录的 ../<目录>/<文件名>"""
    key = os.path.normpath(os.path.join(region, entry.get('path') or entry['file']))
    if key.startswith(('..', '/')) or key.count('/') != 1 or not key.endswith('/' + entry['file']):
        raise Stop(f'清单里的位置不对：{entry}')
    return key


def check(data, entry, where):
    if data is None or len(data) != entry['bytes'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
        raise Stop(f'内容和清单对不上：{where}')
    return data


def resolves(host):
    try:
        socket.getaddrinfo(host, 443)
        return True
    except socket.gaierror as e:
        if e.errno in (socket.EAI_NONAME, getattr(socket, 'EAI_NODATA', socket.EAI_NONAME)):
            return False
        raise Stop('查不了域名')                        # 临时错误不能当成“没人用”


def online(session, public, regions, in_use):
    """线上现在的清单：{目录: (清单, 上一版清单)}。域名没人用时是空的"""
    if not in_use:
        return {}
    live = {}
    for r in regions:
        raw = get(session, f'{public}/{r}/manifest.json')
        if raw is not None:
            try:
                json.loads(raw)['tiles']
            except (ValueError, KeyError, TypeError):
                raise Stop('域名上是别的网站，不覆盖')
            live[r] = (raw, get(session, f'{public}/{r}/manifest-previous.json'))
    if not live:
        raise Stop('域名已经有人用，但没有我们的清单，不覆盖')
    return live


def check_name(session, token):
    """同名的 Worker 已经存在、又没有我们的标记，或者带了代码，就停下。返回它在不在"""
    def call(path):
        r = session.get(API + path, headers={'Authorization': f'Bearer {token}'}, timeout=60)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise Stop(f'Cloudflare 接口 {path.split("/")[-1]} 回 HTTP {r.status_code}')
        return r.json()['result']
    accounts = call('/accounts') or []
    if len(accounts) != 1:
        raise Stop(f'这把密钥能看到 {len(accounts)} 个账号，应该只有 1 个')
    script = f'/accounts/{accounts[0]["id"]}/workers/scripts'
    ours = next((w for w in call(script) or [] if w['id'] == NAME), None)
    if ours is None:
        return False
    marks = [json.dumps(call(f'{script}/{NAME}/{what}')) for what in ('deployments', 'versions')]
    if not any(f'"{MARK}"' in m for m in marks):
        raise Stop(f'账号里已经有别的 {NAME}，不覆盖')
    # 带了代码，请求就会算进整个账号的 Worker 额度，付费套餐还会收费
    if ours.get('has_modules') is not False:
        raise Stop(f'{NAME} 带了代码，或者看不出有没有')
    return True


def script_path(session, token):
    r = session.get(API + '/accounts', headers={'Authorization': f'Bearer {token}'}, timeout=60)
    return f'{API}/accounts/{r.json()["result"][0]["id"]}/workers/scripts/{NAME}/deployments'


def serving(session, token):
    """现在线上用的是哪一版；还没有就返回 None"""
    r = session.get(script_path(session, token), headers={'Authorization': f'Bearer {token}'}, timeout=60)
    ds = (r.json().get('result') or {}).get('deployments') if r.status_code == 200 else None
    return ds[0]['versions'][0]['version_id'] if ds else None


def go_back(session, token, version):
    """整个退回部署前的那一版"""
    r = session.post(script_path(session, token), headers={'Authorization': f'Bearer {token}'}, timeout=60, json={
        'strategy': 'percentage', 'versions': [{'version_id': version, 'percentage': 100}], 'annotations': {'workers/message': MARK}})
    if r.status_code != 200:
        raise Stop(f'退回上一版也没成功：HTTP {r.status_code}')


def read_list(raw):
    """检查地区名单，规则和 App 的 SpeedLimitRegions 一致：有一处不对，App 会整份不用"""
    text = lambda s, n: isinstance(s, str) and 0 < len(s) <= n
    try:
        doc = json.loads(raw)
        rs = doc['regions']
        ok = text(doc['version'], 32) and 0 < len(rs) <= 300 and len(raw) <= 200_000
        for r in rs:
            ok = ok and r.get('level', 1) <= LEVEL and re.fullmatch('[A-Z]{2}', r['code']) and re.fullmatch('[a-z0-9-]{1,20}', r['dir'])
            ok = ok and 'en' in r['names'] and all(text(n, 60) for n in r['names'].values()) and 0 < len(r['boxes']) <= 500
            for s, w, n, e in r['boxes']:
                ok = ok and -90 <= s < n <= 90 and -180 <= w < e <= 180
            ok = ok and 0 <= r.get('margin', 0.2) <= 1
            ok = ok and len(r.get('credits', [])) <= 8 and all(text(c, 300) for c in r.get('credits', []))
        ok = ok and all(len({r[k] for r in rs}) == len(rs) for k in ('code', 'dir'))
    except (ValueError, KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise Stop('地区名单不合格')
    return doc


def seal(raw, live):
    """名单正文 → regions.json。live 是线上现在的 regions.json：内容变了，版本号必须更大，否则 App 不会换"""
    doc = read_list(raw)
    if live:
        now = json.loads(live)['payload']
        old = json.loads(now)['version']
        if now != raw and not doc['version'] > old:
            raise Stop(f'地区名单改了，version 要比线上的 {old} 大')
    return json.dumps({'format': 'r1', 'sha256': hashlib.sha256(raw.encode()).hexdigest(), 'payload': raw}).encode()


def write(root, key, data):
    path = os.path.join(root, key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def build(session, source, region, live, root, log):
    """把一个目录要放的文件写进 root。返回清单；来源没有这个目录返回 None"""
    raw = get(session, f'{source}/{region}/manifest.json')
    if raw is None:
        if live:
            raise Stop(f'{region}：线上有、来源没有，部署会把它删掉')
        log(f'{region}：来源没有，跳过')
        return None
    manifest = json.loads(raw)
    tiles = {tile_key(region, e): e for e in manifest['tiles']}
    if not tiles or not all(e.get('sha256') for e in tiles.values()):
        raise Stop(f'{region}：清单是空的，或者缺 SHA-256')
    now, before = live or (None, None)
    if now and json.loads(now).get('version', '') > manifest.get('version', ''):
        raise Stop(f'{region}：线上的版本比来源新，不倒退')
    previous = before if now == raw else now
    old = {tile_key(region, e): e for e in json.loads(previous)['tiles']} if previous else {}

    def copy(key, entry):
        write(root, key, check(get(session, f'{source}/{key}'), entry, key))

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(copy, k, e) for k, e in {**old, **tiles}.items()]
        try:
            for j in concurrent.futures.as_completed(jobs):
                j.result()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    if previous:
        write(root, f'{region}/manifest-previous.json', previous)
    sig = get(session, f'{source}/{region}/manifest.json.sig')      # 配了签名才有
    if sig:
        write(root, f'{region}/manifest.json.sig', sig)
    write(root, f'{region}/manifest.json', raw)
    log(f'{region}：{len(tiles)} 块，另带上一版的 {len(set(old) - set(tiles))} 块，版本 {manifest.get("version")}')
    return raw


def finish(root, repo=REPO, regions=('d1', 'd2'), listing=None):
    """放上地区名单、附带的文件和响应头，再查一遍免费套餐的上限。返回这些文件：名字 → 内容"""
    extras = {}
    if listing:
        extras['regions.json'] = listing
        write(root, 'regions.json', listing)
    for path, key in EXTRAS.items():
        path = os.path.join(repo, path)
        if os.path.exists(path):
            with open(path, 'rb') as f:
                extras[key] = f.read()
            write(root, key, extras[key])
    sizes = [os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(root) for f in fs]
    if len(sizes) > MAX_FILES or max(sizes) > MAX_BYTES:
        raise Stop(f'超过免费套餐的上限：{len(sizes)} 个文件，最大 {max(sizes)} 字节')
    write(root, '_headers', headers(regions).encode())
    return extras


def config(root, hosts=HOSTS):
    """wrangler 的配置。没有 main：只放文件"""
    return {'name': NAME, 'compatibility_date': '2026-08-01', 'workers_dev': False, 'preview_urls': False,
            'assets': {'directory': root, 'html_handling': 'none', 'not_found_handling': 'none'},
            'routes': [{'pattern': h, 'custom_domain': True} for h in hosts]}


def deploy(work, quiet):
    # wrangler 的输出里有账号信息，公开日志里不印
    out = subprocess.DEVNULL if quiet else None
    env = {**os.environ, 'WRANGLER_SEND_METRICS': 'false', 'CI': 'true', 'WRANGLER_LOG_PATH': os.path.join(work, 'log')}
    r = subprocess.run(['npx', '--yes', WRANGLER, 'deploy', '--message', MARK, '--config', os.path.join(work, 'wrangler.json')],
                       cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    if r.returncode:
        raise Stop(f'wrangler 退出码 {r.returncode}')


def wait_online(session, public, minutes=15):
    """第一次接域名后，证书和解析要等几分钟"""
    for _ in range(minutes * 4):
        try:
            session.get(f'{public}/d1/none.json', headers=UA, timeout=15)
            return
        except Exception:
            time.sleep(15)
    raise Stop('公开地址连不上')


def verify(session, public, region, raw, samples, log):
    """像 App 一样从公开地址拿"""
    for _ in range(8):                               # 刚换过，边缘可能还有 5 分钟内的旧清单
        live = get(session, f'{public}/{region}/manifest.json')
        if live == raw:
            break
        time.sleep(60)
    if live != raw:
        raise Stop(f'{region}：公开地址的清单和刚传的不一样')
    tiles = json.loads(raw)['tiles']
    biggest = max(tiles, key=lambda e: e['bytes'])
    for e in [biggest] + random.sample(tiles, min(samples, len(tiles))):
        key = tile_key(region, e)
        check(get(session, f'{public}/{key}'), e, key)
    if get(session, f'{public}/{region}/none.json') is not None:
        raise Stop('公开地址对没有的文件没有回 404')   # App 靠 404 区分“没这个国家”和“服务器坏了”
    log(f'{region}：公开地址核对通过')


def verify_extra(session, public, key, data):
    for _ in range(8):                               # 边缘可能还有 5 分钟内的旧文件
        if get(session, f'{public}/{key}') == data:
            return
        time.sleep(60)
    raise Stop(f'公开地址的 {key} 和刚传的不一样')


def probe(session, public, count=300):
    """像乱刷的人那样发请求。返回起止时间（UTC）"""
    good = f'{public}/d1/manifest.json'
    kinds = [('GET', f'{public}/d1/none-%d.bin', 404), ('GET', f'{public}/%d', 404),
             ('HEAD', good + '?x=%d', 200), ('POST', good + '?y=%d', 405)]

    def one(i):
        method, url, want = kinds[i % len(kinds)]
        got = session.request(method, url % i, headers=UA, timeout=30, allow_redirects=False).status_code
        return None if got == want else f'{method} {(url % i)[len(public):]} 回 {got}，应该是 {want}'

    now = lambda: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    start = now()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        wrong = [w for w in pool.map(one, range(count)) if w]
    if wrong:
        raise Stop('；'.join(wrong[:3]))
    return start, now()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--source', required=True)
    ap.add_argument('--list', default=os.path.join(REPO, LIST), help='地区名单')
    ap.add_argument('--samples', type=int, default=20, help='从公开地址抽查几块')
    ap.add_argument('--build-only', metavar='目录', help='只备好文件和 wrangler 配置，不碰线上')
    ap.add_argument('--quiet', action='store_true', help='只印 ok / failed（公开仓库的日志谁都能看）')
    a = ap.parse_args()
    log = (lambda *_: None) if a.quiet else print
    import requests
    work = a.build_only or tempfile.mkdtemp()
    before = None
    try:
        session = requests.Session()
        session.mount('https://', requests.adapters.HTTPAdapter(pool_maxsize=16))
        sites, root = [f'https://{h}' for h in HOSTS], os.path.join(os.path.abspath(work), 'files')
        live, listed = {}, None
        step('list')
        with open(a.list, encoding='utf-8') as f:
            raw_list = f.read()
        dirs = [r['dir'] for r in read_list(raw_list)['regions']]
        if not a.build_only:
            token = os.environ.get('CLOUDFLARE_API_TOKEN', '').strip()
            if not token:
                raise Stop('缺少 CLOUDFLARE_API_TOKEN')
            step('name')
            check_name(session, token)
            step('host')
            live = online(session, sites[0], dirs, resolves(HOSTS[0]))
            for h, site in zip(HOSTS[1:], sites[1:]):
                online(session, site, dirs, resolves(h))         # 新加的地址：没人用，或者已经是我们的
            listed = get(session, f'{sites[0]}/regions.json') if live else None
        step('list')
        listing = seal(raw_list, listed)
        done = {}
        for r in dirs:
            step(f'copy {r}')
            raw = build(session, a.source.rstrip('/'), r, live.get(r), root, log)
            if raw:
                done[r] = raw
        step('list')
        if set(done) != set(dirs):
            raise Stop(f'名单里的 {sorted(set(dirs) - set(done))} 还没有数据')
        step('finish')
        extras = finish(root, regions=dirs, listing=listing)
        with open(os.path.join(work, 'wrangler.json'), 'w') as f:
            json.dump(config(root), f)
        if not a.build_only:
            step('deploy')
            before = serving(session, token)
            deploy(work, a.quiet)
            step('no code')
            if not check_name(session, token):
                raise Stop('部署后账号里找不到它')
            step('wait')
            for site in sites:
                wait_online(session, site)
            for i, site in enumerate(sites):
                for r, raw in done.items():
                    step(f'verify {r} {i}')
                    verify(session, site, r, raw, a.samples, log)
                for key, data in extras.items():
                    step(f'verify extras {i}')
                    verify_extra(session, site, key, data)
                step(f'probe {i}')
                print('probe', *probe(session, site))
            before = None
    except Exception as e:
        # 公开日志只印停在哪一步，原因在本地跑时才印
        print(f'failed: {STEP}' if a.quiet else f'failed（{STEP}）：{e}')
        if before:
            try:
                go_back(session, token, before)
                print('back')
            except Exception as e:
                print('back failed' if a.quiet else f'back failed：{e}')
        sys.exit(1)
    finally:
        if not a.build_only:
            shutil.rmtree(work, ignore_errors=True)
    print('ok')


if __name__ == '__main__':
    main()
