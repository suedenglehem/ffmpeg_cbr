#!/usr/bin/env bash
# test.sh — A/B CBR mux demo: "old" (pre-patch behavior) vs "new" (cbr_hold).
#
#   ./test.sh -i input.mkv -br 4M
#
# Produces in the CURRENT dir:
#   <input>_old_cbr.ts   — upstream behavior (cbr_hold 0: the 700ms band, bursts uncapped)
#   <input>_new_cbr.ts   — shaped (cbr_hold 100: band = 2x100ms, bursts -> bounded delay)
#
# Video: H.264 strict-CBR (x264 CBR recipe from README); audio: 128k fdk-aac.
# Muxrate = -br value; video bitrate = muxrate - 230k (audio + SI/PCR overhead).
#
# "Old" = the patched build with cbr_hold 0 — proven byte-identical to the
# pre-patch muxer (remux md5 check, see README "Regression" section). To use a
# REAL pre-patch binary instead:  FFMPEG_OLD=/path/to/unpatched/ffmpeg ./test.sh ...
# (old binary doesn't know -cbr_hold, so the flag is omitted automatically).

set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FF="${FFMPEG:-$DIR/build/ffmpeg}"          # patched, self-contained
FF_OLD="${FFMPEG_OLD:-$FF}"                # override only if you have a true old build
HOLD=100                                   # measured optimum (see README sweep)
MEASURE="$DIR/tools/tsmeasure.py"

IN=""; BR=""
while [ $# -gt 0 ]; do
  case "$1" in
    -i)   IN="${2:?}"; shift 2 ;;
    -br|--br) BR="${2:?}"; shift 2 ;;
    -h|--help) grep -m1 -A14 '^# test.sh' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "unknown arg: $1 (use -i INPUT -br BITRATE; -h for help)"; exit 2 ;;
  esac
done
[ -n "$IN" ] || { echo "error: -i inputfile.ext required"; exit 2; }
[ -f "$IN" ] || { echo "error: input file not found: $IN"; exit 2; }
[ -n "$BR" ] || { echo "error: -br targetbitrate required (e.g. 4M, 4500k, 4000000)"; exit 2; }

# normalize bitrate -> bits/s (k=1e3, M=1e6, plain = bits/s)
num="${BR%[kKmM]}"; case "$BR" in *k|*K) mul=1000;; *m|*M) mul=1000000;; *) mul=1;; esac
[[ "$num" =~ ^[0-9]+([.][0-9]+)?$ ]] || { echo "error: bad -br '$BR'"; exit 2; }
MBITS=$(awk "BEGIN{printf \"%d\", $num*$mul}")
BBITS=$(( MBITS - 230000 ))
[ "$BBITS" -ge 200000 ] || { echo "error: muxrate $BR too low (video budget would be ${BBITS}bit/s; need >= ~450k)"; exit 2; }
VK=$(( BBITS / 1000 ))                     # x264 vbv params want kbit/s integers

base="$(basename "$IN")"; base="${base%.*}"
OLD_TS="${base}_old_cbr.ts"; NEW_TS="${base}_new_cbr.ts"

# audio encoder must exist in the build
if ! "$FF" -hide_banner -encoders 2>/dev/null | grep -q ' libfdk_aac'; then
  echo "warning: no libfdk_aac in $FF — falling back to native aac"; AAC=( -c:a aac -b:a 128k )
else AAC=( -c:a libfdk_aac -b:a 128k ); fi

encode() { # $1=ffmpeg $2=extra-mux-flags $3=out
  "$1" -hide_banner -stats -y -i "$IN" \
    -c:v libx264 -b:v "$BBITS" -minrate "$BBITS" -maxrate "$BBITS" -bufsize "$BBITS" \
    -x264-params "nal-hrd=cbr:vbv-maxrate=${VK}:vbv-bufsize=${VK}" \
    "${AAC[@]}" \
    -f mpegts -muxrate "$MBITS" $2 "$3"
}

echo "== OLD (upstream behavior) -> $OLD_TS"
encode "$FF_OLD" "" "$OLD_TS"
echo "== NEW (cbr_hold $HOLD)    -> $NEW_TS"
encode "$FF" "-cbr_hold $HOLD" "$NEW_TS"

echo
printf '%-24s %8s %16s %7s\n' FILE size% "skew_ms[min,max]" pcr_ms
for f in "$OLD_TS" "$NEW_TS"; do
  python3 "$MEASURE" "$f" --muxrate "$MBITS" | python3 -c "
import json, sys
d, name = json.load(sys.stdin), sys.argv[1]
print('%-24s %7.2f%% [%d,%d]%13s%d' % (name, d['size_over_expected_pct'], d['skew_ms_min'], d['skew_ms_max'], '', d['pcr_gap_max_ms']))" "$f"
done
echo
echo "Both files have the SAME average wire rate; compare the skew column —"
echo "OLD needs ~700 ms of receiver buffer, NEW within ~[$((-3*HOLD-60)),${HOLD}] ms"
echo "(scene-cut content: a giant IDR PES releases as one unit -> late end ~1.15x hold)."
