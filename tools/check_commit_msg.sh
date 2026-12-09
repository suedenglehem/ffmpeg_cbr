#!/bin/bash
# Minimal ffmpeg-devel commit-message checks (as applied to this kit's two
# patches). Usage: check_commit_msg.sh MSGFILE [MSGFILE...]
# Checks: subject <=76 cols, blank line 2, body wrap <=76, "area: subject"
# style subject, Signed-off-by trailer, no trailing whitespace/tabs.
fail=0
for f in "$@"; do
  err() { echo "FAIL $f: $1"; fail=1; }
  [ -s "$f" ] || { err "empty"; continue; }
  s=$(head -1 "$f")
  [ ${#s} -le 76 ] || err "subject ${#s} cols"
  case "$s" in *" : "*|*:*) ;; *) err "subject lacks 'area: ' prefix";; esac
  case "$s" in *.) err "subject ends with period";; esac
  [ "$(sed -n 2p "$f")" = "" ] || err "no blank line after subject"
  awk -v f="$f" 'length>76 {print "FAIL "f": line "NR" is "length" cols"; e=1} END{exit e}' "$f" || fail=1
  grep -q '[[:space:]]$' "$f" && err "trailing whitespace"
  grep -q "$(printf '\t')" "$f" && err "tab character"
  grep -q '^Signed-off-by: ' "$f" || err "missing Signed-off-by"
  grep -qE '^Signed-off-by: .* <[^<>]+@[^<>]+>' "$f" || err "bad Signed-off-by address"
done
if [ $fail -eq 0 ]; then echo "OK: ${#} message(s) pass"; fi
exit $fail
