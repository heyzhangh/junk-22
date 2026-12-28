#!/bin/bash
# 生成离线限速区块，增量发布到数据仓的 Release（D71、D105、D132）。
#
# 数据仓（固定不换，见 docs/speed-limits.md）里只有区块和一个很短的工作流 run.yml：它把当前的公开编译仓
# 检出到 s/，再跑这个脚本。生成用的代码都在编译仓里，换编译仓不影响数据仓和已装的 App。
#
# 参数：环境变量 A，Base64 编码的 JSON（编码是为了运行日志里看不出参数），空 = 按默认跑加拿大和美国：
#   {"regions": [{"country": "CA", "bbox": "-141,41.6,-52.6,83.2", "tag": "d1", "chunk": "0"}, ...],
#               # buffer 可不写：国界向外放多少度，紧挨着别的城市的小地方用 0.002；
#               # release 可不写：Overture 版本，默认最新。要和检查过的那份一样时写上，例如 2026-12-16.0
#    "overlays": {"CA": [...]},   # 政府开放数据，格式见下（D107、D129），值在 decisions.md
#    "gate": {门槛},              # 可不写：发布前和线上、和官方数据比，没过就以 3 退出，线上不变（tools/speed-limit-gate.py）
#    "dry": true,                # 可不写：只生成和检查，不上传
#    "rollback": false}           # true：把 manifest-previous.json 换回 manifest.json，不重新生成
# overlays 每一项：{"name", "item" 或 "layer"+"field", "bbox", "attribution", 可选 "mph", "trust": "tagged", "raise": true}；
# 不是 ArcGIS 的写 "gml" 或 "geojson"（文件网址）和 "field"，不用 bbox；geojson 可加 "where": "字段=值1|值2"。raise：标注的限速比政府数据低的地方也改用政府的，按估算处理；政府数据不全可信的写 "raise": "doubt"，差得多才管。lower：没标的路，政府数据比估值低也用（要先核对过它比估值准）。
# 上千万条的图层写 "layer"+"field"，用 "step": 10000 代替 bbox（按编号分段取）。
# 不写 trust 就按估算处理（多留余量、最多算轻）。
#
# 其他环境变量：GH_TOKEN（数据仓的 github.token）、GITHUB_REPOSITORY（数据仓）、K（可选，清单签名私钥 PEM，
# 数据仓的密钥 K；App 用 Info.plist 的 SpeedLimitManifestKey 验，生成：tools/speed-limit-signing-key.sh）。
#
# 发布方式和以前一样（tools/speed-limit-release-plan.py）：和数据仓线上清单逐块比，只传变了的块，
# 放进 <tag>-v<版本号>；清单最后传；旧清单另存 manifest-previous.json；不自动删 Release。
#
# 日志：公开仓库的运行日志谁都能看，所以这里什么都不往标准输出印。完整日志、覆盖率报告、可以删的旧 Release
# 传到数据仓的草稿 Release log-<运行编号>（只有仓库主人看得到），只留最近 3 个。
set -uo pipefail

S="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${GITHUB_REPOSITORY:?}"
W="${RUNNER_TEMP:-/tmp}/w"
rm -rf "$W"; mkdir -p "$W/logs"
LOG="$W/logs/log.txt"

finish() {
  code=$?
  set +e                                  # 收尾（传日志、清旧日志）失败不影响结果
  cd "$W"
  find logs -type f -empty -delete        # Release 不收空附件，有一个空的整批都传不上
  tag="log-${GITHUB_RUN_NUMBER:-0}"
  if [ -n "${LOGS:-}" ]; then cp logs/* "$LOGS"/; exit "$code"; fi      # 自动更新把几份日志合在一起传
  gh release create "$tag" logs/* -R "$REPO" --draft --title "$tag" --notes "$code" >/dev/null 2>&1
  gh api "repos/$REPO/releases?per_page=100" --jq '.[] | select(.draft and (.tag_name | startswith("log-"))) | .id' 2>/dev/null \
    | tail -n +4 | while read -r id; do gh api -X DELETE "repos/$REPO/releases/$id" >/dev/null 2>&1; done
  if [ "$code" = 0 ]; then echo ok >&3; else echo "failed ($code)" >&3; fi
  exit "$code"
}
trap finish EXIT
exec 3>&1 >"$LOG" 2>&1
set -e

PARAMS="$W/params.json"
if [ -n "${A:-}" ]; then printf '%s' "$A" | base64 -d > "$PARAMS"; else echo '{}' > "$PARAMS"; fi
python3 - "$PARAMS" <<'EOF'
import json, sys
p = json.load(open(sys.argv[1]))
p.setdefault('regions', [
    {"country": "CA", "bbox": "-141,41.6,-52.6,83.2", "tag": "d1", "chunk": "0"},
    {"country": "US", "bbox": "-180,18,-66,72", "tag": "d2", "chunk": "4"},
])
p.setdefault('overlays', {})
p.setdefault('rollback', False)
json.dump(p, open(sys.argv[1], 'w'))
EOF
ROLLBACK=$(python3 -c 'import json,sys;print(str(json.load(open(sys.argv[1]))["rollback"]).lower())' "$PARAMS")
NREG=$(python3 -c 'import json,sys;print(len(json.load(open(sys.argv[1]))["regions"]))' "$PARAMS")

pip install --quiet pyarrow requests shapely pyproj

for i in $(seq 0 $((NREG - 1))); do
  eval "$(python3 - "$PARAMS" "$i" <<'EOF'
import json, shlex, sys
r = json.load(open(sys.argv[1]))['regions'][int(sys.argv[2])]
for k in ('country', 'bbox', 'tag', 'chunk'):
    print(f'{k.upper()}={shlex.quote(str(r[k]))}')
print('BUFFER=' + shlex.quote(str(r.get('buffer', 0.02))))
print('RELEASE=' + shlex.quote(str(r.get('release', ''))))
EOF
)"
  echo "===== $COUNTRY ($TAG) ====="
  R="$W/$TAG"; mkdir -p "$R/cur" "$R/out"
  gh release download "$TAG" -R "$REPO" -p manifest.json -D "$R/cur" || echo "线上还没有清单（第一次发布）"
  gh release download "$TAG" -R "$REPO" -p manifest-previous.json -D "$R/cur" || true
  VERSION=$(date -u +%Y-%m-%d-%H%M)
  PUB="$R/out/publish"

  if [ "$ROLLBACK" = true ]; then
    test -f "$R/cur/manifest-previous.json" || { echo "没有 manifest-previous.json，没法回滚"; exit 1; }
    mkdir -p "$PUB"
    python3 - "$R/cur/manifest-previous.json" "$PUB" "$VERSION" "$TAG" <<'EOF'
import json, os, sys
prev, pub, version, tag = sys.argv[1:]
m = json.load(open(prev))
m['version'] = version            # App 不收比手机上旧的版本号
json.dump(m, open(os.path.join(pub, 'manifest.json'), 'w'), ensure_ascii=False, indent=1)
refs = {e['path'].split('/')[1] for e in m['tiles'] if e.get('path')} | {tag}
open(os.path.join(pub, 'keep.txt'), 'w').write('\n'.join(sorted(refs)) + '\n')
EOF
    cp "$R/cur/manifest.json" "$PUB/manifest-previous.json"
  else
    # 政府开放数据：先下载。下不成：开了 raise 的整个停下，其他的这一版不用它
    OVERLAY_ARGS=()
    mkdir -p "$R/overlays"
    python3 - "$PARAMS" "$COUNTRY" "$R/overlays" "$S" > "$R/overlays/args" <<'EOF'
import json, shlex, subprocess, sys
params, country, odir, src = sys.argv[1:]
args = []
for it in json.load(open(params))['overlays'].get(country, []):
    name = it['name']
    out = f'{odir}/{name}.geojsonl'
    if it.get('file'):       # 自动更新已经下载好了
        cmd = ['cp', it['file'], out]
    elif it.get('gml'):
        cmd = [sys.executable, f'{src}/tools/speed-limit-sources/fetch_gml.py', '--url', it['gml'], '--field', it['field'], '--out', out]
    elif it.get('geojson'):
        cmd = [sys.executable, f'{src}/tools/speed-limit-sources/fetch_geojson.py', '--url', it['geojson'], '--field', it['field'],
               '--where', it.get('where', ''), '--out', out]
        cmd += ['--ckan', it['ckan']] if it.get('ckan') else []
    else:
        cmd = [sys.executable, f'{src}/tools/speed-limit-sources/fetch_arcgis.py', '--out', out]
        cmd += ['--step', str(it['step'])] if it.get('step') else ['--bbox=' + it['bbox']]
        cmd += ['--layer', it['layer'], '--field', it['field']] if it.get('layer') else ['--item', it['item']]
        cmd += ['--mph'] if it.get('mph') else []
    if subprocess.run(cmd, stdout=sys.stderr).returncode != 0:
        if it.get('raise'):      # 少了它会把限速写低，宁可这个月不更新
            sys.exit(f'{name} 下载失败，这个地区这次不发布')
        print(f'{name} 下载失败，这一版不用它', file=sys.stderr)
        continue
    trust = (':tagged' if it.get('trust') == 'tagged' else '') + (':lower' if it.get('lower') else '') + (':check' if it.get('check') else {'doubt': ':doubt'}.get(it.get('raise'), ':raise') if it.get('raise') else '')   # 默认按估算处理，见 D129
    args += ['--overlay', f'{name}={out}{trust}'] + ([] if it.get('check') else ['--attribution', it['attribution']])
print(shlex.join(args))
EOF
    eval "OVERLAY_ARGS=($(cat "$R/overlays/args"))"      # 分两步写：下载失败要在上一步停下，写在 eval 里会被吞掉
    python3 "$S/tools/build-speed-limits-overture.py" --bbox="$BBOX" --country "$COUNTRY" --chunk-deg "$CHUNK" --buffer "$BUFFER" ${RELEASE:+--release "$RELEASE"} \
      --flat --version "$VERSION" --tiles "$R/out/new" "${OVERLAY_ARGS[@]}" --report "$R/out/coverage.md" --numbers "$R/out/numbers.json"
    cp "$R/out/coverage.md" "$W/logs/coverage-$TAG.md"
    if python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); json.dump(p["gate"],open(sys.argv[2],"w")) if p.get("gate") else sys.exit(1)' "$PARAMS" "$R/limits.json"; then
      OLD=(); [ -f "$R/cur/manifest.json" ] && OLD=(--old "$R/cur" --from "${GITHUB_SERVER_URL:-https://github.com}/$REPO/releases/download" --tag "$TAG")
      python3 "$S/tools/speed-limit-gate.py" --new "$R/out/new" "${OLD[@]}" --numbers "$R/out/numbers.json" --limits "$R/limits.json" --out "$W/logs/gate-$TAG.json"
    fi
    if python3 -c 'import json,sys; sys.exit(not json.load(open(sys.argv[1])).get("dry"))' "$PARAMS"; then continue; fi
    python3 "$S/tools/speed-limit-release-plan.py" --new "$R/out/new" --current "$R/cur/manifest.json" \
      --tag "$TAG" --out "$PUB"
    cp "$PUB/summary.json" "$W/logs/summary-$TAG.json"
  fi

  if [ -n "${K:-}" ]; then
    umask 077
    printf '%s\n' "$K" > "$W/key.pem"
    for f in manifest.json manifest-previous.json; do
      [ -f "$PUB/$f" ] || continue
      openssl pkeyutl -sign -inkey "$W/key.pem" -rawin -in "$PUB/$f" -out "$PUB/$f.sig.bin"
      base64 -w0 "$PUB/$f.sig.bin" > "$PUB/$f.sig"; rm "$PUB/$f.sig.bin"
    done
    rm "$W/key.pem"; umask 022
  fi

  # Release 说明只写许可要求的署名（ODbL 和政府开放数据），不写用途
  NOTES=$(python3 - "$PUB/manifest.json" <<'EOF'
import json, sys
a = json.load(open(sys.argv[1])).get('attribution') or ''
extra = ' '.join(p.strip().rstrip('.') + '.' for p in a.split(';')[1:] if p.strip())
print('© OpenStreetMap contributors, ODbL 1.0 (https://opendatacommons.org/licenses/odbl/).' + (' ' + extra if extra else ''))
EOF
)
  ensure() {
    gh release view "$1" -R "$REPO" >/dev/null 2>&1 || \
      gh release create "$1" -R "$REPO" --title "$1" --notes "$NOTES" --latest=false
  }
  cd "$PUB"
  # 1. 这一版变了的块，各传进自己的 Release
  for d in */; do
    [ -d "$d" ] || continue
    rel="${d%/}"
    ensure "$rel"
    # 上传偶尔个别文件回 404/5xx（第一次正式跑就遇到过），整批重试几次
    (cd "$d" && ls t*.bin | xargs -n 50 bash -c 'for i in 1 2 3 4 5; do gh release upload "$0" -R "$1" --clobber "${@:2}" && exit 0; sleep $((i * 10)); done; exit 1' "$rel" "$REPO")
  done
  # 2. 旧清单留一份备回滚，最后传新清单
  ensure "$TAG"
  gh release edit "$TAG" -R "$REPO" --notes "$NOTES"
  for f in manifest-previous.json manifest-previous.json.sig manifest.json.sig; do
    if [ -f "$f" ]; then gh release upload "$TAG" "$f" -R "$REPO" --clobber; fi
  done
  gh release upload "$TAG" manifest.json -R "$REPO" --clobber
  # 3. 新旧两份清单都用不到的旧版本：只记进日志，不自动删
  gh release list -R "$REPO" --limit 1000 --json tagName --jq '.[].tagName' | grep "^$TAG-v" | sort > "$W/have" || true
  sort keep.txt > "$W/keep"
  comm -23 "$W/have" "$W/keep" > "$W/logs/unused-$TAG.txt" || true
  cd "$W"
done
