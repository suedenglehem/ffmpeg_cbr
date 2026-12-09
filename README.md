# MPEG-TS CBR for FFmpeg (`cbr_hold`) — 1–10 Mbps, H.264 / H.265 / AV1

**Download: [ffmpeg-cbr-hold v1 release](https://github.com/suedenglehem/ffmpeg_cbr/releases/tag/cbr-hold-v1)** — static Linux x86_64 binaries (zero runtime deps), GPL corresponding source, the two patch files, SHA256SUMS.

## The problem
`-f mpegts -muxrate N` was never fully CBR, for two reasons (both in `mpegtsenc.c`):
1. **One-sided regulator.** Null stuffing pads the wire *up to* muxrate but nothing
   caps payload *above* it — encoder bursts (scene cuts: 13.9 M vs 4 M muxrate) pass
   straight through.
2. **Hidden buffer band.** Default `max_delay=700ms` prefills PES timestamps by
   2×700 ms and lets PCR lag media by 700 ms. Receiver buffer demand is ~700 ms of
   muxrate (~875 KB @ 4 M) and the muxer adds 1.4 s of latency to every stream.

## The fix (patches in `upstream/`, applied on vanilla FFmpeg master)
New muxer option: `-cbr_hold <ms>` (default 0 = upstream behavior).
- Clamps the implicit band: `max_delay = min(max_delay, hold)` — nulls pace the wire
  continuously, prefill shrinks to 2×hold.
- Adds the missing cap: payload beyond `mux_rate × (media_time + hold)` is queued per
  stream and released later as whole PES packets (one AU = one PES, timestamps
  never rewritten, per-PID order never broken — ISO 13818-1 legal).
  Burst excess becomes bounded latency (≤ hold), not rate excess. The budget is
  charged against **payload bytes only** — null padding keeps owning the total-rate
  side, so padding can never starve payload (Fix 3) — and no stream's PCR is ever
  allowed to overtake its own next DTS (Fix 8).
- Encoder sustained average > muxrate ⇒ bucket saturates ⇒ queue flushes in
  order, then pass-through (never stalls, drops or reorders — a muxer cannot
  delete bytes; the queue is bounded ~5 s of muxrate, min 1 MB per stream).

Also patched: `libsvtav1.c` exposes `prediction-structure` (SVT-AV1 v4 CBR requires
LOW_DELAY and offered no way to set it — AV1 CBR was unreachable from ffmpeg).

## What exactly was changed (code-level, `mpegtsenc.c` +259/−11, `libsvtav1.c` +7)

**Fix 1 — hidden buffer band (init).** Upstream default `max_delay=700ms` prefills
PES timestamps by 2×700 ms and lets PCR lag media by 700 ms: receivers must hold
~700 ms×muxrate of RAM (≈875 KB @4M) and eat 1.4 s latency. With `cbr_hold`:
`s->max_delay = min(max_delay, cbr_hold)` — band shrinks to 2×hold, null stuffing
paces the wire against the media clock continuously instead of pre-bursting.

**Fix 2 — the missing cap (gate on every PES write).** Global media clock = max
DTS seen (90 kHz); budget `allow = mux_rate × (clock + hold) − payload_bytes_written`
— charged against **payload released through the gate**, never total wire bytes.
Payload that would lead the media clock by > hold ms goes into a per-stream FIFO
and is released as the budget recovers. Burst excess becomes ≤ hold ms of
*latency*, never rate excess. Release is whole-PES: one AU = one PES, timestamps
never rewritten, per-PID order never broken (ISO 13818-1 legal at every instant).

**Fix 3 — the gate budget must not count null padding.** This one took two
iterations. v1 charged total wire bytes and suppressed padding by the queued
backlog; that fixed a real +9% oversize, but on streams whose payload rate
sits *below* the muxrate (e.g. 900 k payload on a 1 M wire) the null regulator
pacing the wire to `clock + delay` kept `allow ≈ 0` forever: payload accumulated
a permanent backlog equal to the whole queue, payload arrived up to 700 ms late,
and — because the null PCR packets kept advancing on the wire clock — released
payload violated `dts ≥ pcr` (invalid TS). Charging **payload bytes only** kills
both failure modes at once: the null regulator paces the total wire exactly as
upstream (CBR total preserved, no oversize since padding can never double-write
payload's slots), and payload always drains at muxrate. Verified: 180 s
360 p@1 M goes from `[-727,+99] ms + dts<pcr warnings` to `[-110,+99] ms`,
zero warnings.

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

**Fix 8 — a stream's PCR may never overtake its own next DTS.**
`ISO 13818-1: dts ≥ pcr`, else "TS is invalid". The all-PCR-streams loop stamps
PCR-only packets with the wire clock; when a stream's payload sits in the gate
queue (or bursts ahead of it), that PCR passes the stream's next written DTS.
Only showed up once tests were long *and* underfilled (180 s, payload < muxrate):
186 warnings in the 1 M runs. Each stream's PCR is now capped at
`300 × dts_cap`, where `dts_cap` is the current PES's DTS for the stream being
written, else its queue-head DTS, else its last-written DTS; embedded PCRs get
the same `min(pcr, 300×dts)` clamp. Capping the current stream by its
*last-written* DTS instead starves the PCR and reopens 500–640 ms PCR gaps —
the cap must track the DTS about to be written. Two rounds were needed:
round 1 capped the loop's decision value but `mpegts_insert_pcr_only()`
still stamped packets with the raw wire clock internally — under backlog
that put the *emitted* PCR ahead of queued DTS again (and made PCR within
one PID oscillate between wire and media clocks: non-monotonic). Round 2
passes the capped value into the writer itself. The demuxer cannot catch
this class of bug — it silently rewrites bad timestamps (mpegts.c:1436) —
so `tools/tsvalidate.py` (per-PID `dts ≥ pcr`, PCR monotonicity, ≤100 ms
period) is the ground truth here. With both rounds in: every config
including the 503%-overshoot SVT scene-cut stream validates 0/0/0; the
same content through the *default* upstream path has 243 `dts < pcr`
violations with PCR leading payload by up to 39.7 s — cbr_hold fixes an
upstream-invalid case, not only jitter.

All of it behind `cbr_hold` default 0 = upstream path, byte-identical (remux md5
verified). Out of scope, stated openly: encoders that themselves exceed muxrate
(x265 `fast`-preset RC, SVT-AV1's VBV-less BRC) — handled by the headroom rule
and the honest passthrough path, not by the muxer.

## Try it yourself

Get the [v1 release](https://github.com/suedenglehem/ffmpeg_cbr/releases/tag/cbr-hold-v1) — fully static ffmpeg+ffprobe (vanilla master + the 2 patches), no runtime deps. Unpack, then:

```
FF=./ffmpeg
SRC=your_clips   # any video; a scene-cut-heavy clip shows burst-smoothing best

# A/B the shaping, same input — watch the wire + the numbers:
$FF -y -ss 2 -t 8 -i $SRC/motion.mkv -c:v libx264 -b:v 3770k -minrate 3770k -maxrate 3770k \
   -bufsize 3770k -x264-params nal-hrd=cbr:vbv-maxrate=3770:vbv-bufsize=3770 \
   -c:a aac -b:a 128k -f mpegts -muxrate 4M -cbr_hold 0   /tmp/hold0.ts
# repeat with -cbr_hold 100 -> /tmp/hold100.ts, then:
python3 tools/tsmeasure.py /tmp/hold0.ts   --muxrate 4000000
python3 tools/tsmeasure.py /tmp/hold100.ts --muxrate 4000000
```
What to look for in the JSON: `skew_ms_min/max` (receiver buffer band — hold=0
spans ~600 ms high near 700; hold=100 stays near 0..100), `size_over_expected_pct`
(≈100 both arms — the wire rate doesn't change, only *when* payload lands),
`pcr_gap_max_ms` (< 100 = spec). `tools/run_matrix.sh <ffmpeg> <outdir> <tag>
"-cbr_hold 100"` reruns the whole 27-config matrix; `tools/compare.py dirA dirB`
diffs two runs.

One command does the whole A/B:

```
./test.sh -i input.mkv -br 4M   # from the repo root
# -> input_old_cbr.ts (pre-patch behavior) + input_new_cbr.ts (-cbr_hold 100),
#    both H.264 video + 128k fdk_aac (falls back to native aac), then prints a
#    skew/side table. FFMPEG_OLD=/path/to/unpatched/ffmpeg ./test.sh ... to
#    compare against a real old binary; default uses build/ffmpeg with
#    -cbr_hold 0 for the old arm (default path is byte-identical to unpatched).
```

**Checking validity yourself — two things that will bite:**

1. **Never use ffmpeg/ffprobe demuxing as the validity check.** The TS
   demuxer silently *repairs* `dts < pcr` (mpegts.c:1436), so an invalid
   stream demuxes "clean" with zero warnings. The ground truth is
   `tools/tsvalidate.py FILE` (per-PID `dts >= pcr`, non-decreasing PCR,
   gaps ≤ 100 ms; `OK`/`BAD` + event counts) — batch:
   `for f in *.ts; do python3 tools/tsvalidate.py "$f"; done`
2. **A `BAD` line in the OLD arm is usually the fill ratio, not the muxer
   choice.** Above 100% fill (encoder payload > muxrate — check
   `size_over_expected_pct` from tsmeasure) the default path produces
   genuinely invalid TS (thousands of `dts<pcr` per 180 s); `-cbr_hold`
   stays clean on the same input. Below 100% fill both arms are valid —
   only the skew band differs. So classify any failure by fill before
   blaming either arm.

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
  gaps); new sits near `[-hold, +hold]` → that is the entire point. Measured
  late end on scene-cut-heavy 180 s content: ~-113 ms (≈1.15×hold) — the
  queue releases a PES whole, never mid-unit, and a scene-change IDR costs
  one extra PES duration of delay, not more.
- `pcr_ms` (`pcr_gap_max_ms`): largest PCR gap; < 100 ms = MPEG-TS spec-legal.

Caveats: encodes overwrite existing outputs (`-y`); x264 is not
bit-reproducible between runs, so compare each run's *own* two rows, not a
row against yesterday's file.

## tests/ — 3-minute A/B bench (rate constancy)

`test.sh` runs are seconds long; rate drift over minutes is what a broadcast
link feels. `tests/make_bench.sh` builds the long harness:

- `tests/make_bench.sh` — creates `tests/input/bench_{360p,720p,1080p}.mp4`
  (each exactly **180 s**, hard-gated: the script aborts if ffprobe says
  179.5–180.5 s fails; sources are looped from `src_clips/` — drop any
  video `motion.mkv` + audio `audio.m4a` (and friends the script names)
  in there), then runs `test.sh` on every input at **1, 3, 8 Mbps**, old
  vs new, into `tests/output/<rate>/<input>_{old,new}_cbr.ts`, and profiles
  each output.  Override the NEW-arm binary with `FFMPEG=/path/to/ffmpeg`
  (e.g. your own patched build).
- `tests/rateprofile.py OUT.ts --muxrate M` — per-window rate profiler with
  **two views**, both essential (this distinction bit us once — see below):
  1. **PCR-keyed windows** (cols 2–8): bytes per window of the muxer's
     *declared clock* — what the decoder's compliance buffer sees. The old
     muxer's PCR *is* its byte counter, so its PCR-keyed totals are flat BY
     CONSTRUCTION, even when that clock is illegal (see validity below).
     `cbr_hold` pins PCR to real media time, so the same flat wire plots
     with variation in this view: it measures timestamps, not the link.
  2. **Byte-position windows** (cols 9–10): slicing by bytes consumed at
     muxrate = the **physical link**. Flat here == no wire peaks. Padding
     is MPEG-TS's own CBR device (null PID 0x1FFF): `cbr_hold` keeps the
     null stream flowing at exact muxrate while held payload re-times —
     peak absorption *by* padding, not around it.

Measured (180 s × 3 inputs × {1,3,8M} × old/new, submission-base binary):

- **Physical wire (byte-position 100 ms stdev)**: identical between arms at
  every rate — 0.752% @1M, 0.250% @3M, 0.052% @8M both arms. Payload byte
  stdev: NEW slightly *smoother* than OLD (e.g. 8M: 0.053–0.058% vs
  0.075–0.077%). **Neither arm peaks on the link.**
- **Receiver-visible timing** (skew = dts−pcr, ms; violations counted
  offline by `tools/tsvalidate.py` — ffmpeg's demuxer silently *repairs*
  them, so demux warnings understate this):
  | fill | OLD skew | OLD dts<pcr/180s | NEW skew | NEW dts<pcr |
  |---|---|---|---|---|
  | well-sized (1M) | [218..396, 700] | 0 | **[−97, 99]** | **0** |
  | 101% (3M) | [−1156..−1424, 699] | 3040–3609 | **[−113, 99]** | **0** |
  | 102% (8M) | [−2784..−2984, 699] | 4207–4302 | **[−113, 99]** | **0** |
  i.e. once payload slightly exceeds muxrate (normal for strict-CBR), the
  OLD output is an **invalid TS** (its byte-counter clock overtakes media,
  leading payload by up to 2.77 s); NEW is valid with the receiver envelope
  inside ±~113 ms (≈ hold + one PES) instead of a 700 ms–3 s swing.
- PCR period ≤ 51 ms everywhere (ISO 13818-1 limit: 100 ms).

## How to run this for right CBR — step by step

**0. Binary.** Use the [release binary](https://github.com/suedenglehem/ffmpeg_cbr/releases/tag/cbr-hold-v1) or build it yourself from `upstream/*.patch` —
plain upstream ffmpeg has no `cbr_hold` and no SVT-AV1 `prediction-structure`.

**1. Pick the muxrate `M`, then the video bitrate `B = M − 230 k`** (audio
128k + SI/PCR overhead). The encoder's *sustained* output must stay below M
(headroom rule below) — the muxer shapes bursts, it cannot delete bytes.

**2. Encode+mux in one command.** Copy-paste-ready for `M = 4M` (`B = 3770k`);
for other M just scale the two numbers (`M=1M` → `B=770k`; `M=10M` → `B=9770k`):

```
M=4M; B=3770k; V=3770; F=./ffmpeg; HOLD=100   # F = release binary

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
python3 tools/tsmeasure.py out.ts --muxrate 4000000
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
Canonical matrices `results/rbase6` (hold=0) vs `results/final6` (hold=100) —
both encoded with the **recommended recipes above** (x265 `veryfast` included)
on the submission-base binary, so the table below is reproducible straight
from this README. 20 **well-sized** configs (7 excluded where the encoder
output itself exceeds muxrate by >3%: svtav1 cut×3, svtav1 motion 1M/10M,
x264 cut 4M/10M — no muxer setting fixes those). Earlier matrices
(`final3`/`pbase`, `x265vf`, `ph*`, `rbase4`/`final4`, `rbase5`/`final5`) are
history: `final3` used the old x265 preset, and `final4`/`final5` predate the
payload-only budget + PCR-bytes fixes (Fixes 3/8) — do not quote their
numbers.
- Receiver buffer (skew = dts−pcr spread, per-config mean over the 20
  well-sized): **354→167 ms (−53%)**. The residual is whole-PES release
  granularity (a scene-cut IDR must release as one unit), bounded by
  hold + one PES duration — bench measurement: ±~100–113 ms across nine
  180 s runs. **100 is the recommended value** (see sweep above).
- **Validity (the part the old matrices could not see — see tsvalidate
  caveat): 27/27 final6 outputs clean** — zero `dts < pcr`, zero
  non-monotonic PCRs, every PCR gap ≤ 52 ms. Every OLD config whose
  payload runs >100% of muxrate was an *invalid TS* (bench: 3040–4302
  `dts<pcr` events per 180 s, clock leading payload by up to 2.77 s;
  SVT-overshoot content: up to 39.7 s — upstream default path, pre-existing
  upstream defect that `cbr_hold` also fixes).
- Wire flatness (byte-position windows, col 9–10 of the bench table):
  unchanged by design — the null stream paces the link; both arms identical
  (stdev 0.05–0.75% per rate). `cbr_hold` shapes *when* payload is delivered
  (skew/validity), not bytes/window; the PCR-keyed `win_err_p95` column
  rising on oversized configs is payload re-timing inside the hold band,
  not link variation.
- rxbuf_peak (payload delivered ahead of media clock): well-sized mean
  85→85 KB (unchanged — dominated by encoder burstiness; OLD's real cost is
  the 700 ms prefill in skew terms, not payload-ahead), oversized ~3.6 MB
  both arms (encoder defect: 135–503% overshoot; muxer cannot delete bytes).
- Added latency: ~2×hold (≈200 ms) replacing upstream 700 ms prefill
  (+ multi-second backlog once oversized) → typical **−0.5 s E2E**
- PCR gaps ≤ 52 ms in all configs (H.222 ≤ 100 ms ✓; the cap machinery
  widens the gap vs OLD's 22 ms mean — still half the legal limit).
- (Earlier smoke notes quoted err_max 40%→0.6% for hold=50 — artifact of partial
  head/tail windows; `tsmeasure.py` now normalizes by window coverage.)

## Files
- `upstream/0001-*.patch` — mpegtsenc.c `cbr_hold` (+259/−11);
  `upstream/0002-*.patch` — libsvtav1.c `prediction-structure` (+7);
  `upstream/README` + `cover.txt` — the submission kit (patched base, verify recipe).
- [Release](https://github.com/suedenglehem/ffmpeg_cbr/releases/tag/cbr-hold-v1) — static binaries + corresponding source + SHA256SUMS
  (release notes: `release/notes.md`).
- `tools/tsmeasure.py` — TS CBR metrics; `tools/tsvalidate.py` — TS validity
  (the ground-truth checks from the Gotchas section); `tools/run_matrix.sh` —
  stress matrix; `tools/compare.py` — A/B tables.
- `tests/make_bench.sh` — builds the 3-min bench inputs + full harness;
  `tests/rateprofile.py` — byte-window/PCR-window rate profiles.
- (Building FFmpeg `--enable-shared` and running from the build tree? Binaries
  there need `LD_LIBRARY_PATH` pointed at the tree's `libav*` dirs — system
  libs with the same SONAME silently shadow them.)
