#!/bin/bash
set -uo pipefail
LOG="${RUNNER_TEMP:-/tmp}/log.txt"
case "${1:-}" in
  --open)
    k=$(mktemp)
    printf '%s\n' "${SRC_KEY:?SRC_KEY is not set}" > "$k"
    ssl=openssl
    for p in /opt/homebrew/opt/openssl@3/bin/openssl /usr/local/opt/openssl@3/bin/openssl; do [ -x "$p" ] && ssl=$p; done
    cat s.bin s.bin[0-9] 2>/dev/null > "$k.bin"   # 太大时切成几块（GitHub 一个文件最多 100 MB）
    "$ssl" cms -decrypt -binary -inform DER -in "$k.bin" -inkey "$k" -out "$k.tgz" && tar -xzf "$k.tgz" && r=0 || r=1
    rm -f "$k" "$k.bin" "$k.tgz"
    [ $r = 0 ] && git add -A 2>/dev/null
    ;;
  --log)
    [ -s "$LOG" ] || exit 0
    for n in 1 2 3; do
      e=$(gh release create "log-$2" "$LOG" --draft --target "$GITHUB_SHA" --title "log $2" --notes "" 2>&1 >/dev/null); r=$?
      [ $r = 0 ] && break
      echo "upload: $(printf '%s' "$e" | tail -n 2 | cut -c1-300)"; df -h . | tail -n 1; sleep 15
    done
    gh api "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
      --jq '[.[] | select(.draft and (.tag_name | startswith("log-")))] | sort_by(.created_at) | reverse | .[60:] | .[].id' 2>/dev/null \
      | while read -r id; do gh api -X DELETE "repos/$GITHUB_REPOSITORY/releases/$id" >/dev/null 2>&1; done
    ;;
  *)
    { echo; echo "######## $(date -u +%H:%M:%S)  $(grep -m1 . "$1" | cut -c1-120)"; } >> "$LOG"
    if [ -n "${ASC_KEY_ID:-}${ASC_KEY_P8:-}${TEAM_ID:-}" ]; then
      bash -e "$1" 2>&1 | perl -ne 'BEGIN { $| = 1; @v = sort { length $b <=> length $a } grep { length >= 6 }
        map { s/^\s+|\s+$//gr } map { split /\n/, $ENV{$_} // "" } qw(ASC_KEY_ID ASC_ISSUER_ID ASC_KEY_P8 TEAM_ID) }
        for my $x (@v) { s/\Q$x\E/***/g } print' >> "$LOG"; r=${PIPESTATUS[0]}
    else
      bash -e "$1" >> "$LOG" 2>&1; r=$?
    fi
    echo "######## exit $r" >> "$LOG"
    ;;
esac
[ $r = 0 ] && echo ok || echo failed
exit $r
