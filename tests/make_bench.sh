#!/usr/bin/env bash
# Build 3 x 180-second bench inputs (different resolution + source bitrate),
# A/B transcode each to 1/3/8 Mbps CBR with test.sh (outputs land in
# tests/output/<BR>/), then profile 1-second-rate constancy of every output.
# Needs ./src_clips/ inputs (motion.mkv static.mkv cut.mkv audio.m4a) — any
# content; they are looped to exactly 180 s with a hard duration gate.
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
FF=$ROOT/build/ffmpeg
PROBE=$ROOT/build/ffprobe
IN_DIR=$ROOT/tests/input

mk_input() { # name scale b:v maxrate bufsize
  echo "== input $1 (width $2, target $3)"
  # 10 s clips looped 18x, hard-cut at exactly 180 s, +128k AAC audio
  "$FF" -y -v error -stats -stream_loop 17 -i src_clips/motion.mkv \
        -stream_loop 17 -i src_clips/audio.m4a -t 180 -shortest \
        -map 0:v -map 1:a -vf "scale=$2:-2" \
        -c:v libx264 -preset veryfast -b:v "$3" -maxrate "$4" -bufsize "$5" \
        -pix_fmt yuv420p -c:a aac -b:a 128k "$IN_DIR/$1.mp4"
  local d
  d=$("$PROBE" -v error -show_entries format=duration -of csv=p=0 "$IN_DIR/$1.mp4")
  awk -v d="$d" 'BEGIN{exit !(d>179.5 && d<180.5)}' \
    || { echo "FATAL: $1 duration ${d}s != 180 s"; exit 1; }
  echo "   verified 180 s ($d)"
}

mkdir -p "$IN_DIR"
mk_input bench_360p  640  800k 1200k 2400k
mk_input bench_720p  1280 3M   4500k 9M
mk_input bench_1080p 1920 8M   12M   24M

echo "== transcode A/B: 3 inputs x {1M,3M,8M} x {old,new}"
for br in 1M 3M 8M; do
  mkdir -p "$ROOT/tests/output/$br"
  for f in "$IN_DIR"/bench_*.mp4; do
    echo "---- $(basename "$f" .mp4) @ $br"
    ( cd "$ROOT/tests/output/$br" && "$ROOT/test.sh" -i "$f" -br "$br" )
  done
done

echo "== rate constancy in 100 ms PCR-keyed windows (payload; total = stdev only)"
echo "file,muxrate,pcrtot_stdev_pct,pay_mean_bps,pay_min,pay_p1,pay_p99,pay_max,pay_stdev_pct,bytewin_tot_stdev_pct,bytewin_pay_stdev_pct" > "$ROOT/tests/summary.csv"
for br in 1M 3M 8M; do
  bits=$(awk -v b="$br" 'BEGIN{printf "%d", (b ~ /M$/) ? substr(b,1,length(b)-1)*1000000 : substr(b,1,length(b)-1)*1000}')
  for f in "$ROOT/tests/output/$br"/*.ts; do
    printf '%s_%s,' "$br" "$(basename "$f" .ts)" >> "$ROOT/tests/summary.csv"
    python3 "$ROOT/tests/rateprofile.py" "$f" --muxrate "$bits" >> "$ROOT/tests/summary.csv"
  done
done
echo "done -> $ROOT/tests/summary.csv ($(( $(wc -l < "$ROOT/tests/summary.csv") - 1 )) rows)"
