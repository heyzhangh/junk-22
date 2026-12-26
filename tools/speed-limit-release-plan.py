#!/usr/bin/env python3
"""把新生成的离线限速区块排成一次增量发布（D105）。

输入：
  --new DIR       build-speed-limits-overture.py --flat 的输出（区块 + manifest.json）
  --current FILE  现在线上的 manifest.json（第一次发布没有就不给）
  --tag TAG       清单所在的 Release，例如 speed-limits-ca
  --out DIR       输出目录

做的事：
  - 和线上清单逐块比校验码。没变的块不传，新清单里沿用它原来的位置（path）。
  - 变了的和新出现的块放进这一版自己的 Release：<tag>-v<版本号去掉横线>，超过 999 个再分 -2、-3…
    清单里写相对路径 ../<release>/<文件名>（App 只认这种写法）。
  - 新清单最后才传：App 拿到新清单时，它指向的块都已经在了；没拿到之前一直用旧清单和旧块。
  - 线上清单另存成 manifest-previous.json，回滚时用（见工作流的 rollback）。

输出（--out 下）：
  manifest.json            新清单
  manifest-previous.json   线上的旧清单（有的话）
  <release>/t*.bin         这次要传的块，一个目录一个 Release
  keep.txt                 新旧两份清单用到的 Release，其余 <tag>-v* 可以删
  summary.json             变了多少块、没变多少块、去掉了多少块
"""
import argparse, json, os, shutil, sys

PER_RELEASE = 999


def release_of(entry, tag):
    """这一块放在哪个 Release：没有 path 就在清单那个 Release"""
    p = entry.get('path')
    return p.split('/')[1] if p else tag


def plan(new, current, tag, version, per_release=PER_RELEASE):
    """返回 (新清单, 要传的 {release: [文件名]}, 保留的 release 集合, 统计)"""
    old = {(e['x'], e['y']): e for e in (current or {}).get('tiles', [])}
    stamp = version.replace('-', '').lower()
    if not stamp.isalnum():
        sys.exit(f'版本号只能有字母、数字和 -：{version}')
    entries, upload, changed = [], {}, []
    for e in sorted(new['tiles'], key=lambda e: (e['x'], e['y'])):
        o = old.get((e['x'], e['y']))
        if o and o['checksum'] == e['checksum'] and o['bytes'] == e['bytes']:
            e = dict(e)
            if o.get('path'):
                e['path'] = o['path']
            else:
                e.pop('path', None)
            entries.append(e)
        else:
            changed.append(dict(e))
    for i, e in enumerate(changed):
        rel = f'{tag}-v{stamp}' + (f'-{i // per_release + 1}' if i >= per_release else '')
        e['path'] = f'../{rel}/{e["file"]}'
        upload.setdefault(rel, []).append(e['file'])
        entries.append(e)
    entries.sort(key=lambda e: (e['x'], e['y']))
    manifest = dict(new)
    manifest['version'] = version
    manifest['tiles'] = entries
    keep = {release_of(e, tag) for e in entries} | {release_of(e, tag) for e in old.values()} | {tag}
    removed = len(set(old) - {(e['x'], e['y']) for e in entries})
    stats = {'version': version, 'tiles': len(entries), 'changed': len(changed),
             'unchanged': len(entries) - len(changed), 'removed': removed,
             'uploadBytes': sum(e['bytes'] for e in changed)}
    return manifest, upload, keep, stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--new', required=True)
    ap.add_argument('--current')
    ap.add_argument('--tag', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--version', help='默认用新清单里的 version')
    a = ap.parse_args()
    new = json.load(open(os.path.join(a.new, 'manifest.json')))
    current = json.load(open(a.current)) if a.current and os.path.exists(a.current) else None
    version = a.version or new.get('version') or new['generated']
    if current and current.get('version') and version <= current['version']:
        sys.exit(f'新版本号 {version} 不比线上的 {current["version"]} 新，App 会拒收')
    manifest, upload, keep, stats = plan(new, current, a.tag, version)
    os.makedirs(a.out, exist_ok=True)
    for rel, files in upload.items():
        os.makedirs(os.path.join(a.out, rel), exist_ok=True)
        for f in files:
            shutil.copy2(os.path.join(a.new, f), os.path.join(a.out, rel, f))
    with open(os.path.join(a.out, 'manifest.json'), 'w') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    if current:
        with open(os.path.join(a.out, 'manifest-previous.json'), 'w') as f:
            json.dump(current, f, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, 'keep.txt'), 'w') as f:
        f.write('\n'.join(sorted(keep)) + '\n')
    with open(os.path.join(a.out, 'summary.json'), 'w') as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == '__main__':
    main()
