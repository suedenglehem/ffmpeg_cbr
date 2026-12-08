# MPEG-TS CBR for FFmpeg (`cbr_hold`) — 1–10 Mbps, H.264 / H.265 / AV1

## The problem
`-f mpegts -muxrate N` was never fully CBR, for two reasons (both in `mpegtsenc.c`):
1. **One-sided regulator.** Null stuffing pads the wire *up to* muxrate but nothing
   caps payload *above* it — encoder bursts (scene cuts: 13.9 M vs 4 M muxrate) pass
   straight through.
2. **Hidden buffer band.** Default `max_delay=700ms` prefills PES timestamps by
   2×700 ms and lets PCR lag media by 700 ms. Receiver buffer demand is ~700 ms of
   muxrate (~875 KB @ 4 M) and the muxer adds 1.4 s of latency to every stream.

## The fix (patched in `/home/USER/cbr/ffmpeg-docker/ffmpeg-src`)
New muxer option: `-cbr_hold <ms>` (default 0 = upstream behavior).
- Clamps the implicit band: `max_delay = min(max_delay, hold)` — nulls pace the wire
  continuously, prefill shrinks to 2×hold.
- Adds the missing cap: payload beyond `mux_rate × (media_time + hold)` is queued per
  stream and released later as whole PES packets (one AU = one PES, timestamps
  never rewritten, per-PID order never broken — ISO 13818-1 legal).
  Burst excess becomes bounded latency (≤ hold), not rate excess.
- Null stuffing subtracts the queued backlog when deciding how much to pad, so a
  later release can't land on an already-padded wire (without it: +9% oversized
  output on real footage).
- Encoder sustained average > muxrate ⇒ bucket saturates ⇒ queue flushes in
  order, then pass-through (never stalls, drops or reorders — a muxer cannot
  delete bytes; the queue is bounded ~5 s of muxrate, min 1 MB per stream).

Also patched: `libsvtav1.c` exposes `prediction-structure` (SVT-AV1 v4 CBR requires
LOW_DELAY and offered no way to set it — AV1 CBR was unreachable from ffmpeg).

## What exactly was changed (code-level, `mpegtsenc.c` +240/−9, `libsvtav1.c` +7)

**Fix 1 — hidden buffer band (init).** Upstream default `max_delay=700ms` prefills
PES timestamps by 2×700 ms and lets PCR lag media by 700 ms: receivers must hold
~700 ms×muxrate of RAM (≈875 KB @4M) and eat 1.4 s latency. With `cbr_hold`:
`s->max_delay = min(max_delay, cbr_hold)` — band shrinks to 2×hold, null stuffing
paces the wire against the media clock continuously instead of pre-bursting.

**Fix 2 — the missing cap (gate on every PES write).** Per stream: a clock derived
from the stream's DTS (90 kHz wire time), budget
`allow = mux_rate × (clock + hold − bytes_written)`. Payload that would lead the
media clock by > hold ms goes into a per-stream FIFO and is released when the
budget recovers. Burst excess becomes ≤ hold ms of *latency*, never rate excess.
Release is whole-PES: one AU = one PES, timestamps never rewritten, per-PID order
never broken (ISO 13818-1 legal at every instant).

**Fix 3 — null-padding must subtract the backlog.** Naive padding decides null
bytes from `delay` alone; but nulls then fill the wire *while payload is held*,
and the later release lands on top of the padded wire: +9% oversized output on
real footage (109% where 100% is correct). Padding condition now subtracts
`cbr_queued_time(stream)` — measured back to 100.08%. (Bug found by real-content
A/B testing, not by synthetic cases.)

**Fix 4 — bounded memory, guaranteed no stall.** Queue cap per stream
`max(1 MB, ~5 s of muxrate)`; on overflow or OOM: flush queue in order, then
pass through with one warning. Never drops, never reorders, never blocks a live
pipe — a muxer cannot delete bytes.

**Fixes 5–6 — two bugs the first implementation itself had** (caught by demux
sweeps, fixed before shipping): partial-budget release **split PES packets**,
producing two PES headers with identical pts/dts → duplicate-DTS errors in
12/27 sweep files (fixed by whole-PES release); and the overflow pass-through
wrote the current frame **ahead of** already-queued frames → reorder (fixed by
flush-before-write).

**Fix 7 — `libsvtav1.c`:** special-case `prediction-structure` in
`svt_av1_enc_parse_parameter()` and set the config field directly
(0=ALL_INTRA, 1=LOW_DELAY, 2=RANDOM_ACCESS = `EbAvPredictionStructure`). Without
it SVT-AV1 refuses `rc=2` (CBR) and no token existed to satisfy that — AV1 CBR
was unreachable through ffmpeg.

All of it behind `cbr_hold` default 0 = upstream path, byte-identical (remux md5
verified). Out of scope, stated openly: encoders that themselves exceed muxrate
(x265 `fast`-preset RC, SVT-AV1's VBV-less BRC) — handled by the headroom rule
and the honest passthrough path, not by the muxer.

## Try it yourself (test binaries ready on this box)

```
FF=/home/USER/cbr/cbr/build/ffmpeg   # vanilla-master + the 2 patches (submission-base),
                        # self-contained; also ./build/fork/ffmpeg = your fork's build
                        # (libs bundled, rpath set — runs without LD_LIBRARY_PATH)
SRC=/home/USER/cbr/cbr/src_clips   # cut.mkv (10 s scene-cut), motion.mkv, static.mkv, audio.m4a

# A/B the shaping, same input — watch the wire + the numbers:
$FF -y -ss 2 -t 8 -i $SRC/motion.mkv -c:v libx264 -b:v 3770k -minrate 3770k -maxrate 3770k \
   -bufsize 3770k -x264-params nal-hrd=cbr:vbv-maxrate=3770:vbv-bufsize=3770 \
   -c:a aac -b:a 128k -f mpegts -muxrate 4M -cbr_hold 0   /tmp/hold0.ts
# repeat with -cbr_hold 100 -> /tmp/hold100.ts, then:
python3 /home/USER/cbr/cbr/tools/tsmeasure.py /tmp/hold0.ts   --muxrate 4000000
python3 /home/USER/cbr/cbr/tools/tsmeasure.py /tmp/hold100.ts --muxrate 4000000
```
What to look for in the JSON: `skew_ms_min/max` (receiver buffer band — hold=0
spans ~600 ms high near 700; hold=100 stays near 0..100), `size_over_expected_pct`
(≈100 both arms — the wire rate doesn't change, only *when* payload lands),
`pcr_gap_max_ms` (< 100 = spec). `tools/run_matrix.sh <ffmpeg> <outdir> <tag>
"-cbr_hold 100"` reruns the whole 27-config matrix; `tools/compare.py dirA dirB`
diffs two runs.

One command does the whole A/B:

```
cd /home/USER/cbr/cbr && ./test.sh -i input.mkv -br 4M
# -> input_old_cbr.ts (pre-patch behavior) + input_new_cbr.ts (-cbr_hold 100),
#    both H.264 video + 128k fdk_aac (falls back to native aac), then prints a
#    skew/side table. FFMPEG_OLD=/path/to/unpatched/ffmpeg ./test.sh ... to
#    compare against a real old binary; default uses build/ffmpeg with
#    -cbr_hold 0 for the old arm (default path is byte-identical to unpatched).
```

## test.sh — what it does, explained

`./test.sh -i inputfile.ext -br TARGET` encodes the *same* input twice — once
with upstream (unshaped) muxing, once with the fix — and shows the difference
in numbers. Everything runs from this folder; outputs land in the current dir.

**Arguments**
- `-i inputfile.ext` — any input ffmpeg can read (mkv/mp4/ts/…). The output
  names come from its basename: `inputfile_old_cbr.ts`, `inputfile_new_cbr.ts`.
- `-br TARGET` — total wire (mux) rate: `4M`, `4500k` or raw bits/s. This is
  the CBR you will *measure* on the wire.
- `-h` — usage. Unknown args and missing/typo'd values fail with rc=2.

**Step 1 — pick binaries.** Both arms default to `build/ffmpeg` (patched
build; `cbr_hold=0` is proven byte-identical to the unpatched muxer, so it
faithfully reproduces "old"). Env overrides: `FFMPEG=/path` for the new arm,
`FFMPEG_OLD=/path` for a real pre-patch binary (it doesn't know `-cbr_hold`,
so the flag is simply omitted for that arm).

**Step 2 — compute bitrates.** Muxrate `M` = `-br`. The video encoder budget
is `B = M − 230000` bits/s: 128 k for AAC + PSI/PCR/null-packet overhead
(the 230 k constant is the measured overhead band; see the step-by-step
section). `B` must stay ≥ 200 k or the script refuses (muxrate below ~450 k
can't carry audio + video). x264's vbv params want kbit/s, so `VK = B/1000`.

**Step 3 — encode twice, identically except for one mux flag.** Both arms run
the strict-CBR H.264 recipe (`-b:v B -minrate B -maxrate B -bufsize B` in raw
bits/s + `nal-hrd=cbr:vbv-maxrate=VK:vbv-bufsize=VK`) with 128k fdk-aac
(automatic fallback to native `aac` if the build lacks libfdk_aac). The ONLY
difference: OLD arm muxes with plain `-muxrate M`; NEW arm adds `-cbr_hold 100`
(100 ms = measured optimum; the PES hold window from the patch).

**Step 4 — measure and print the table.** Each `.ts` goes through
`tools/tsmeasure.py` (walks PES headers + PCR, in 90 kHz wire time):

```
FILE                        size% skew_ms[min,max]  pcr_ms
motion_old_cbr.ts         100.31%         [599,700]      21
motion_new_cbr.ts         100.31%           [0,100]      21
```

**How to read it** — the two arms already proved equal *average* rate, so:
- `size%` (`size_over_expected_pct`): actual size ÷ expected at M. ~100 on
  **both** rows → the patch doesn't change the rate, only *when* bytes land.
- `skew_ms[min,max]`: how far a packet's arrival drifts ahead/behind perfect
  pacing = the receiver buffer you must afford. Old spans ~600 ms (bursts then
  gaps); new sits near `[-hold, +hold]` → that is the entire point. On
  scene-cut-heavy content the late end can reach ~-260 ms: a scene-change IDR
  is one huge PES and the hold queue releases a PES whole, never mid-unit.
- `pcr_ms` (`pcr_gap_max_ms`): largest PCR gap; < 100 ms = MPEG-TS spec-legal.

Caveats: encodes overwrite existing outputs (`-y`); x264 is not
bit-reproducible between runs, so compare each run's *own* two rows, not a
row against yesterday's file.

## How to run this for right CBR — step by step

**0. Binary.** Use `/home/USER/cbr/cbr/build/ffmpeg` (or `build/fork/ffmpeg`) —
plain upstream ffmpeg has no `cbr_hold` and no SVT-AV1 `prediction-structure`.

**1. Pick the muxrate `M`, then the video bitrate `B = M − 230 k`** (audio
128k + SI/PCR overhead). The encoder's *sustained* output must stay below M
(headroom rule below) — the muxer shapes bursts, it cannot delete bytes.

**2. Encode+mux in one command.** Copy-paste-ready for `M = 4M` (`B = 3770k`);
for other M just scale the two numbers (`M=1M` → `B=770k`; `M=10M` → `B=9770k`):

```
M=4M; B=3770k; V=3770; F=/home/USER/cbr/cbr/build/ffmpeg; HOLD=100

# H.264
$F -i in.mp4 -c:v libx264 -b:v $B -minrate $B -maxrate $B -bufsize $B \
   -x264-params nal-hrd=cbr:vbv-maxrate=$V:vbv-bufsize=$V \
   -c:a aac -b:a 128k -f mpegts -muxrate $M -cbr_hold $HOLD out.ts

# H.265  (preset veryfast — NEVER fast, see recipes table)
$F -i in.mp4 -c:v libx265 -preset veryfast -b:v $B \
   -x265-params vbv-maxrate=$V:vbv-bufsize=$V:strict-cbr=1 \
   -c:a aac -b:a 128k -f mpegts -muxrate $M -cbr_hold $HOLD out.ts

# AV1  (needs this build; rc=2 requires prediction-structure=1 — the wrapper patch)
$F -i in.mp4 -c:v libsvtav1 -preset 8 -b:v $B \
   -svtav1-params rc=2:tbr=$V:buf-sz=400:buf-initial-sz=200:buf-optimal-sz=100:prediction-structure=1 \
   -c:a aac -b:a 128k -f mpegts -muxrate $M -cbr_hold $HOLD out.ts

# Already-encoded file / VBR source? Remux instead (no re-encode).
# Requires the source's AVERAGE below M — a VBR source averaging over M
# comes out proportionally over (e.g. 24M VBR @ muxrate 10M → ~257%):
# correct passthrough, since a muxer cannot delete bytes.
$F -i in.mkv -c copy -f mpegts -muxrate $M -cbr_hold $HOLD out.ts
```

**3. Verify the wire is actually CBR** (seconds per file, no decode needed):
```
python3 /home/USER/cbr/cbr/tools/tsmeasure.py out.ts --muxrate 4000000
```
Healthy CBR: `size_over_expected_pct` ≈ 100 (±1), `pcr_gap_max_ms` < 100 (spec
max; ~21 here), `skew_ms_min/max` ≈ [−15, 100] with hold=100 (with `-cbr_hold 0`
you instead get the old ~[586,700] band — same average rate, but the receiver
must budget ~700 ms of buffer). Run the same command twice, `-cbr_hold 0` vs
`100`, to see exactly what the patch changes.

**4. Gotchas that fake "broken CBR"** (all encoder-side, not the muxer):
x265 `fast` preset (use veryfast/medium); SVT-AV1 without
`prediction-structure=1` (errors) or on extreme-noise content (~3.4× overshoot,
BRC has no hard VBV clamp — raise M or switch codec); any encoder whose average
already exceeds M (then flush/passthrough kicks in and the wire runs over —
correctly, since dropping bytes is not a muxer's job). AV1 `.ts` from *any*
FFmpeg build won't open in FFmpeg players (no AV1-in-TS demux upstream) —
test AV1 output with a hardware/other-standards player.

`-cbr_hold 100` measured best on the full 27-config matrix — fresh sweeps of
50 / 100 / 200 / ≥500: skew improves −25% (3 regressed configs) / **−44%**
(zero) / −25% / ~0%; 100 dominates 200 on 18 of 21 well-sized configs (0
configs where 200 wins).

## Encoder recipes (verified, target video bitrate B = muxrate − 230 k)
| codec | flags |
|---|---|
| H.264 | `-c:v libx264 -b:v B -minrate B -maxrate B -bufsize B -x264-params nal-hrd=cbr:vbv-maxrate=Vk:vbv-bufsize=Vk` |
| H.265 | `-c:v libx265 -preset veryfast -b:v B -x265-params vbv-maxrate=Vk:vbv-bufsize=Vk:strict-cbr=1` — **use `veryfast` (or `medium`), NOT `fast`**: x265's `fast` preset overshoots 1.5–6× on high-entropy/scene-cut content (its RC misbehaves with strict-cbr there — the earlier "x265 can't do noisy ≤4 M" note was this preset). `veryfast` holds ±2% at 770k–9.77M on that same content |
| AV1 | `-c:v libsvtav1 -preset 8 -b:v B -svtav1-params rc=2:tbr=Vk:buf-sz=400:buf-initial-sz=200:buf-optimal-sz=100:prediction-structure=1` (needs this tree's wrapper patch; v4 rc: 0 CRF / 1 VBR / 2 CBR) ✓ tracks on normal content; on extreme noise/scene-cut material SVT's CBR overshoots ~3.4× regardless of buf-sz/preset (BRC lacks a hard VBV clamp — not muxer-fixable) |

**Headroom rule:** muxrate ≥ sustained encoder output + 5–10%. If the encoder's
average exceeds muxrate, *no* muxer setting can make output CBR.

**VBR inputs (`-c copy` remux) validated:** when the VBR average sits below
muxrate the gate clips bursts and otherwise stays out of the way (output
matches upstream where upstream was already on-target); on sustained overload
it degrades exactly like upstream — in-order flush, one warning, clean decode,
no stall. Audio-only muxing with tiny payload relative to muxrate is padded
coarsely *by upstream* (~89% of target on our test — identical with
`cbr_hold`, pre-existing, not introduced by this patch).

## Regression: default is byte-identical
`cbr_hold 0` (default) reproduces pre-patch muxing bit-for-bit — verified by
re-muxing a pre-patch `.ts` with the patched binary (`-c copy -f mpegts -muxrate`):
identical md5. (Note: the *encoders* here are not bit-stable run-to-run —
repeated x264 runs give different ES bytes — but metrics are: re-muxing the same
grid with the pre/post-patch binaries drifts <0.2% size, <5 ms skew.)

## Measured results (27-config matrix; each run re-encodes — noise floor above)
Canonical matrices `results/rbase4` (hold=0) vs `results/final4` (hold=100) —
both encoded with the **recommended recipes above** (x265 `veryfast` included),
so the table below is reproducible straight from this README. 20 **well-sized**
configs (7 excluded, encoder output itself exceeds muxrate by >3%: svtav1 cut×3,
svtav1 motion 1M/10M, x264 cut 4M/10M — no muxer setting fixes those). Earlier
matrices (`final3`/`pbase`, `x265vf`, `ph*`) are history: `final3` used the
old x265 preset and its zero-regression claim did not survive reproduction.
- Receiver buffer (skew PCR↔dts spread): aggregate mean **353→225 ms**,
  per-config mean **−41%** (best −58%), **19/20 configs improve**. The one
  regression (x265 cut @1M, 565→844 ms, verified same-stream) is the known
  trade: bursts at ~1.3× muxrate build queue backlog bigger than the prefill
  saving — exactly the undersized-headroom case; the same content at 4M
  improves 505→360 ms. **100 is the recommended value** (see sweep above).
- Real footage (20 s of `/home/USER/cbr/encodes/303.mkv`, x264 3.77M + aac @ 4M
  muxrate): size_over_expected 100.08%, p95 1.13%, decode clean; worst single-
  sided skew excursion 700→346 ms (gate queue granularity: a full scene-cut
  frame must fit the budget, so bursts turn into ~hold+frame-time of latency).
- Output validity: all 54 files (both matrices) pass `ffmpeg -v error -xerror
  -i x.ts -f null -` with zero errors; whole-PES queue (one AU = one PES, no
  timestamp duplication) and a queue that flushes in order when saturated (no
  reordering).
- Wire flatness (0.1 s windows): unchanged by design — nulls already pace the
  wire; p95 mean 1.6% both arms, err_max ≤ 1.9% at 4–10 M.
  `cbr_hold` shapes *when* payload is delivered (skew/latency), not bytes/window.
- rxbuf_peak (payload delivered ahead of media clock): mean 85→75 KB —
  dominated by encoder burstiness; the gate converts bursts into ≤ hold ms of
  latency instead of wire excess.
- Added latency: ~2×hold (≈200 ms) replacing upstream 1.4 s prefill → **−1.2 s E2E**
- PCR gaps ≤ 24.1 ms in all configs (H.222 ≤ 100 ms ✓)
- x265 (`-preset veryfast`) paces itself better than the old `fast` preset, so
  its columns move less than x264/AV1's; the headline −41% is carried by the
  burstier deliveries. `cbr_hold` helps exactly in proportion to how bursty the
  delivered payload is, and stays out of the way otherwise (also a no-op on
  VBR remuxes already well below muxrate).
- (Earlier smoke notes quoted err_max 40%→0.6% for hold=50 — artifact of partial
  head/tail windows; `tsmeasure.py` now normalizes by window coverage.)

## Files
- Patch: `ffmpeg-src/libavformat/mpegtsenc.c` (+230 lines), `libavcodec/libsvtav1.c` (+7)
- `tools/tsmeasure.py` — TS CBR metrics; `tools/run_matrix.sh` — stress matrix;
  `tools/compare.py` — A/B tables; `tools/README`-in-HANDOFF for pitfalls
  (build-tree ffmpeg needs `LD_LIBRARY_PATH=$S/libav*`!).
- `HANDOFF.md` — full decision log.
