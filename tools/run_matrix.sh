#!/bin/bash
# CBR stress matrix: encode (codec,target) -> mux to .ts at muxrate -> measure.
# usage: run_matrix.sh FFMPEG OUTDIR TAG [MUX_EXTRA]
# MUX_EXTRA: extra muxer args (unquoted, word-split), e.g. "-cbr_hold 100"
set -u
F=$1; OUT=$2; TAG=$3; MUX_EXTRA="${4:-}"
SELF="$(cd "$(dirname "$0")" && pwd)"
M="$SELF/tsmeasure.py"
SRC="${SRC_DIR:-$SELF/../src_clips}"
mkdir -p "$OUT" "$SRC"

# ---------- source clips (generated once) ----------
if [ ! -f "$SRC/motion.mkv" ]; then
  ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "testsrc2=s=1920x1080:r=30:d=10" \
    -c:v libx264 -qp 0 -preset fast -an "$SRC/motion.mkv" &
  ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "testsrc2=s=1920x1080:r=30:d=5" \
    -f lavfi -i "color=c=gray:s=1280x720:r=30:d=5" \
    -filter_complex "[1]geq=lum='random(1)*255':cb=128:cr=128,scale=1920:1080,setsar=1,format=yuv420p[n];[0][n]concat=n=2:v=1,format=yuv420p[v]" \
    -map "[v]" -c:v libx264 -qp 0 -preset fast -an "$SRC/cut.mkv" &
  ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "color=c=0x101010:s=1920x1080:r=30:d=10,drawbox=x='mod(t*80,1800)':y=500:w=100:h=100:c=white:t=fill" \
    -c:v libx264 -qp 0 -preset fast -an "$SRC/static.mkv" &
  wait
fi
if [ ! -f "$SRC/audio.m4a" ]; then
  ffmpeg -hide_banner -loglevel error -y -f lavfi -i "anoisesrc=d=10:c=pink:a=0.3" \
    -c:a aac -b:a 128k "$SRC/audio.m4a"
fi

# muxrate(bit/s) -> video bitrate
RATE=1000000
for MUXRATE in 1000000 4000000 10000000; do
  B=$(( MUXRATE - 230000 ))          # minus audio + SI overhead
  VK=$(( B / 1000 ))                 # kbit/s for vbv params
  for CONTENT in motion cut static; do
    for CODEC in x264 x265 svtav1; do
      case $CODEC in
        x264)  EA="-c:v libx264 -preset medium -profile:v high -b:v $B -minrate $B -maxrate $B -bufsize ${B} -x264-params nal-hrd=cbr:vbv-maxrate=${VK}:vbv-bufsize=${VK}" ;;
        x265)  EA="-c:v libx265 -preset veryfast -b:v $B -x265-params log-level=none:vbv-maxrate=${VK}:vbv-bufsize=${VK}:strict-cbr=1" ;;  # NOT fast: preset fast RC overshoots high-entropy content
        # SVT-AV1 v4: rc=2 CBR needs LOW_DELAY (pred_structure=1, exposed via our
        # libsvtav1.c wrapper patch) + buf-sz in ms. tbr kbit/s.
        svtav1) EA="-c:v libsvtav1 -preset 8 -b:v $B -svtav1-params rc=2:tbr=${VK}:buf-sz=400:buf-initial-sz=200:buf-optimal-sz=100:prediction-structure=1" ;;
      esac
      name="${CODEC}_${CONTENT}_${MUXRATE}"
      echo "== $name =="
      eval "$F -hide_banner -loglevel error -y -i $SRC/$CONTENT.mkv $EA -an $OUT/vid_$name.mkv" || { echo "ENC_FAIL $name"; continue; }
      "$F" -hide_banner -loglevel error -y -i "$OUT/vid_$name.mkv" -i "$SRC/audio.m4a" \
        -c copy -f mpegts -muxrate "$MUXRATE" $MUX_EXTRA "$OUT/$name.ts" || { echo "MUX_FAIL $name"; continue; }
      python3 "$M" "$OUT/$name.ts" --muxrate "$MUXRATE" --win 0.1 > "$OUT/$name.m01.json" || echo "MEAS_FAIL $name"
      python3 "$M" "$OUT/$name.ts" --muxrate "$MUXRATE" --win 1.0  > "$OUT/$name.m10.json" || echo "MEAS_FAIL $name"
      rm -f "$OUT/vid_$name.mkv"
    done
  done
done
echo "MATRIX_DONE $TAG"
