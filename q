#!/bin/bash
set -uo pipefail
LOG="${RUNNER_TEMP:-/tmp}/log.txt"
case "${1:-}" in
  --open)
    k=$(mktemp)
    printf '%s\n' "${SRC_KEY:?SRC_KEY is not set}" > "$k"
    ssl=openssl
    for p in /opt/homebrew/opt/openssl@3/bin/openssl /usr/local/opt/openssl@3/bin/openssl; do [ -x "$p" ] && ssl=$p; done
    "$ssl" cms -decrypt -binary -inform DER -in s.bin -inkey "$k" -out "$k.tgz" && tar -xzf "$k.tgz" && r=0 || r=1
    rm -f "$k" "$k.tgz"
    [ $r = 0 ] && git add -A 2>/dev/null
    ;;
  --log)
    [ -s "$LOG" ] || exit 0
    for v in "${ASC_KEY_ID:-}" "${ASC_ISSUER_ID:-}" "${TEAM_ID:-}"; do
      [ -n "$v" ] && V="$v" perl -pi -e 's/\Q$ENV{V}\E/***/g' "$LOG"
    done
    gh release create "log-$2" "$LOG" --draft --target "$GITHUB_SHA" --title "log $2" --notes "" >/dev/null 2>&1; r=$?
    gh api "repos/$GITHUB_REPOSITORY/releases?per_page=100" \
      --jq '[.[] | select(.draft and (.tag_name | startswith("log-")))] | sort_by(.created_at) | reverse | .[60:] | .[].id' 2>/dev/null \
      | while read -r id; do gh api -X DELETE "repos/$GITHUB_REPOSITORY/releases/$id" >/dev/null 2>&1; done
    ;;
  *)
    { echo; echo "######## $(date -u +%H:%M:%S)  $(grep -m1 . "$1" | cut -c1-120)"; } >> "$LOG"
    bash -e "$1" >> "$LOG" 2>&1; r=$?
    echo "######## exit $r" >> "$LOG"
    ;;
esac
[ $r = 0 ] && echo ok || echo failed
exit $r
