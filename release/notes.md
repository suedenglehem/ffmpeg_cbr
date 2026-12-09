# ffmpeg-cbr-hold v1 — tighter MPEG-TS CBR + SVT-AV1 prediction-structure

Prebuilt Linux x86_64 FFmpeg for low-latency constant-bitrate MPEG-TS broadcasting,
plus the two source patches that make it different from stock FFmpeg.

**Base:** FFmpeg master `N-128273` (`44dbe87c63`), exactly vanilla + the two patches below.
These patches are **not merged upstream** (submission in preparation — they are also
the release assets here, so you can apply them to your own FFmpeg).

## What you get

### 1. `cbr_hold` — MPEG-TS muxer option (`-cbr_hold`)

Stock `-muxrate` shaping lets each stream's PES arrive in bursts: the muxer interleaves
whole PES packets whenever a stream is ready, so per-stream byte flow spikes while the
muxrate envelope is only met on average. Streams that must stay inside a fixed-size
receive buffer (`max_delay`) overflow it anyway.

`cbr_hold N` (milliseconds) holds each stream's PES packets in a per-stream FIFO and
releases them on a paced byte budget computed from the muxrate share — payload bytes
counted against the budget, stuffing (PID `0x1FFF`) tops the transport stream up to
`muxrate` exactly. PCR is threaded into the packets it paces, so timestamps stay
consistent with the wire.

```
ffmpeg -re -i in.ts -c:v libsvtav1 -b:v 2M \
       -f mpegts -muxrate 3M -cbr_hold 100 out.ts
```

Measured over a 20-config sweep (h264/h265/AV1 × 1/3/8 Mbps, 3-min sources):
peak-to-peak burst on the wire −53% on average (353.8 → 166.5 ms), all 20 configs
improved, receiver buffer occupancy unchanged. Every output passes full TS validity
checks (per-PID `dts ≥ pcr`, PCR monotonic, no >100 ms gaps) — while stock muxing at
the same muxrate produces `dts < pcr` violations in most configs.

### 2. `prediction-structure` — SVT-AV1 encoder parameter (`-svtav1-params`)

Exposes SVT-AV1's `prediction_structure_type` (low-delay vs regular) through the
existing `-svtav1-params` dictionary:

```
-svtav1-params rc=2:target-bit-rate=2000:prediction-structure=1
```

(`rc=2` is SVT's full-CAPI CBR mode; set the same bitrate as `-b:v`.)

## Static binaries (`ffmpeg-cbr-hold-v1-static-linux-x86_64.tar.xz`)

Truly static: single `ffmpeg` + `ffprobe`, statically linked — **zero runtime
requirements** beyond x86_64 Linux (not even glibc). All codecs embedded, including
SVT-AV1 4.3.0 (AV1 encode works out of the box) and dav1d (AV1 decode). No libvmaf
(never in this build). AVX2 or newer recommended.

```
tar xf ffmpeg-cbr-hold-v1-static-linux-x86_64.tar.xz
./ffmpeg -version   # ffmpeg version N-128273-g44dbe87c63
```

## Source / build from your own FFmpeg

- `ffmpeg-cbr-hold-v1-source.tar.xz` — corresponding complete source (GPL): vanilla
  `44dbe87c63` with both patches already applied. Unpack, `./configure && make -j`.
- `0001-...patch`, `0002-...patch` — the patches on top of plain master:

```
git checkout 21e6c1f57d          # vanilla FFmpeg master these apply to
git am 0001-*.patch 0002-*.patch # result = tree 44dbe87c63, byte-for-byte
./configure && make -j$(nproc)
```

The shipped static binaries were produced with
`--enable-static --disable-shared --extra-ldflags=-static` plus
`--enable-libsvtav1`/`--enable-libdav1d` against static builds of SVT-AV1 4.3.0
(cmake, `BUILD_SHARED_LIBS=OFF`) and dav1d (meson, `default-library=static`),
on top of the usual system `.a` packages (x264/x265/aom/vpx/lame/fdk-aac/opus/
vorbis/webp). Same configure feature set as the dynamic kit; no libvmaf.

`SHA256SUMS` covers every asset.

## Known scope

- MPEG-TS muxer only (`-f mpegts`), CBR via `-muxrate`; `cbr_hold` value is the
  per-stream hold window in ms (typ. 40–200; larger = smoother but more latency).
- Tested 1–10 Mbps, h264 (libx264), h265 (libx265), AV1 (libsvtav1).
- `git am` of the two patches onto vanilla reproduces this build's tree byte-for-byte;
  `SHA256SUMS` + the source tarball let you verify.
