#!/usr/bin/env python3
"""MPEG-TS CBR quality metrics.

Walks a .ts file in PCR time and reports:
  - instantaneous bitrate in fixed PCR-time windows (error vs muxrate)
  - PCR <-> media-dts skew (min/max ms)  [receiver buffer swing]
  - max PCR gap (ITU-T H.222.0 requires <= 100ms)
  - total size vs muxrate * media duration
  - null vs payload byte breakdown
"""
import sys, json, bisect

TS = 188
PCR_TB = 27_000_000
NULL_PID = 0x1FFF


def _pes_pts(b):
    return (((b[0] >> 1) & 7) << 30 | (b[1] << 22) |
            ((b[2] >> 1) & 0x7F) << 15 | (b[3] << 7) | (b[4] >> 1))


def parse(path):
    with open(path, 'rb') as f:
        data = f.read()
    n = len(data) // TS
    pkts = memoryview(data)[: n * TS]

    pcrs = []        # (idx, pcr27)
    pes = []         # (idx, pid, ts90)
    pcr_pids = set()
    last_pcr_pid = {}    # per-PID PCR spec check (ISO 13818-1: period <= 100 ms per PID)
    max_gap = 0.0
    is_payload = bytearray(n)
    is_null = bytearray(n)
    pids = [0] * n

    idx = 0
    while idx < n:
        off = idx * TS
        if pkts[off] != 0x47:                      # lost sync: resync to next 0x47
            nxt = bytes(pkts[off:]).find(b'\x47')
            if nxt < 0:
                break
            idx += nxt // TS + 1
            continue
        pid = ((pkts[off + 1] & 0x1f) << 8) | pkts[off + 2]
        afi = (pkts[off + 3] >> 4) & 0x3
        pusi = (pkts[off + 1] >> 6) & 1
        body = off + 4
        pcr27 = None
        if afi & 2:
            afl = pkts[body]
            if afl > 0:
                af = pkts[body + 1: body + 1 + afl]
                if af[0] & 0x10:
                    v = af[1:7]
                    pcr27 = ((v[0] << 25 | v[1] << 17 | v[2] << 9 | v[3] << 1 | v[4] >> 7)
                             * 300 + ((v[4] & 1) << 8) | v[5])
                body += 1 + afl

        if pcr27 is not None:
            pcrs.append((idx, pcr27))
            pcr_pids.add(pid)
            lp = last_pcr_pid.get(pid)
            if lp is not None and pcr27 >= lp:
                g = (pcr27 - lp) / 27e6
                if g > max_gap:
                    max_gap = g
            last_pcr_pid[pid] = pcr27
        if afi & 1:
            is_payload[idx] = 1
            if pid == NULL_PID:
                is_null[idx] = 1
        if pusi and (afi & 1) and pid != NULL_PID:
            d = pkts[body: body + 19]
            if len(d) >= 9 and d[:3] == b'\x00\x00\x01':
                flags = d[7] >> 6
                ts90 = None
                if len(d) >= 14 and flags in (2, 3):
                    ts90 = _pes_pts(d[9:14])
                if len(d) >= 19 and flags == 3:
                    ts90 = _pes_pts(d[14:19])      # dts preferred for skew
                if ts90 is not None:
                    pes.append((idx, pid, ts90))
        pids[idx] = pid
        idx += 1
    return dict(n=n, pcrs=pcrs, pes=pes, pcr_pids=pcr_pids, pids=pids,
                is_payload=is_payload, is_null=is_null, max_gap=max_gap)


def metrics(path, muxrate, win=0.1):
    r = parse(path)
    n, pcrs = r['n'], r['pcrs']
    max_gap = r['max_gap']
    pidx = [i for i, _ in pcrs]
    pt = [t for _, t in pcrs]

    cum = [0] * (n + 1)
    cumn = [0] * (n + 1)
    for i in range(n):
        cum[i + 1] = cum[i] + (TS if r['is_payload'][i] else 0)
        cumn[i + 1] = cumn[i] + (TS if r['is_null'][i] else 0)

    win_bytes, win_null, win_cov = {}, {}, {}
    Wu = max(1, int(round(win * 1e6)))           # window in integer µs
    # NOTE: pcr_gap_max_ms is computed per-PID during parsing (above), as the
    # ISO 13818-1 100 ms period limit applies per PID. Do NOT compute it from
    # the global pcrs list: adjacent PCR packets of different PIDs can carry
    # legitimately diverged clocks (wire-paced vs media-paced), which would
    # show up as fake multi-second "gaps".
    for k in range(len(pcrs) - 1):
        i0, t0 = pcrs[k]
        i1, t1 = pcrs[k + 1]
        t1 = max(t1, t0)
        b = cum[i1] - cum[i0]
        nu = cumn[i1] - cumn[i0]
        # integer microsecond windows (exact, always advances)
        t0u, t1u = t0 // 27, t1 // 27
        if t1u <= t0u:
            w0 = t0u // Wu
            win_bytes[w0] = win_bytes.get(w0, 0) + b
            win_null[w0] = win_null.get(w0, 0) + nu
            continue
        t = t0u
        while t < t1u:
            w0 = t // Wu
            seg_end = min(t1u, (w0 + 1) * Wu)
            frac = (seg_end - t) / (t1u - t0u)
            win_bytes[w0] = win_bytes.get(w0, 0) + b * frac
            win_null[w0] = win_null.get(w0, 0) + nu * frac
            win_cov[w0] = win_cov.get(w0, 0) + (seg_end - t) / Wu
            t = seg_end
    total = cum[n]
    nbytes_null = cumn[n]

    # Receiver buffer demand: payload bytes delivered minus what the media
    # clock (max dts reached) at that byte position permits consuming at
    # mux_rate. A wire-time burst (payload arriving ahead of its media time)
    # raises it; null stuffing / cbr_hold release pacing lowers it.
    # NOTE: draining on the PCR axis is vacuous for this muxer -- its PCR is
    # an exact linear function of total_size, so that drain ≡ total byte rate.
    # Peak positive excess is tracked in the payload-attribution walk below.
    pb_hi = 0.0

    dts_by_pid = {}
    for i, pid, t in r['pes']:
        dts_by_pid.setdefault(pid, []).append(t)
    all_dts = [t for v in dts_by_pid.values() for t in v]
    if not all_dts or len(pcrs) < 2:
        return dict(error='no pcr/pes found', size=total)

    d_lo, d_hi = min(all_dts), max(all_dts)
    media_dur = (d_hi - d_lo) / 90000
    size_expected = max(media_dur, 1e-9) * muxrate / 8

    skew = {}
    for pid in dts_by_pid:
        vals = []
        for i, p, t in r['pes']:
            if p != pid:
                continue
            j = bisect.bisect_left(pidx, i)
            if j < len(pidx):
                vals.append((t * 300 - pt[j]) / 27000)
        if vals:
            skew[pid] = [round(min(vals), 1), round(max(vals), 1)]

    # payload bytes per media-time (dts) window: the real CBR discriminator.
    # Each packet is attributed to the dts of the PES currently open on its PID.
    pes_sorted = sorted(r['pes'])
    cur = {}
    ptr = 0
    payload_win = {}
    deliver = 0
    clk = d_lo
    for k in range(n):
        while ptr < len(pes_sorted) and pes_sorted[ptr][0] <= k:
            _, pid_, t_ = pes_sorted[ptr]
            cur[pid_] = t_
            if t_ > clk:
                clk = t_
            ptr += 1
        pk = r['pids'][k]
        if r['is_payload'][k] and pk != NULL_PID:
            deliver += TS
            exc = deliver - muxrate * (clk - d_lo) / 720000.0
            if exc > pb_hi:
                pb_hi = exc
            if pk in cur:
                w = (cur[pk] * 1000000 // 90000) // Wu
                payload_win[w] = payload_win.get(w, 0) + TS
    pbps = sorted(v / win * 8 for v in payload_win.values())
    budget = muxrate * win / 8
    n_over = sum(1 for v in payload_win.values() if v > budget * 1.02)

    # normalize partial head/tail windows by their covered fraction (else a
    # half-covered window reads as ~50% rate error); drop slivers <40% covered
    rates, err = [], []
    for w, b in win_bytes.items():
        c = win_cov.get(w, 0.0)
        if c >= 0.4:
            r = b / (c * win) * 8
            rates.append(r)
            err.append(abs(r / muxrate - 1))
    rates.sort()
    err.sort()

    def q(vals, f):
        if not vals:
            return float('nan')
        return vals[min(int(f * len(vals)), len(vals) - 1)]

    mean = sum(rates) / len(rates) if rates else 0
    var = sum((x - mean) ** 2 for x in rates) / len(rates) if rates else 0

    return dict(
        size=total,
        media_dur_s=round(media_dur, 3),
        actual_avg_bps=round(total * 8 / max(media_dur, 1e-9)),
        rate_vs_target_pct=round(total * 8 / media_dur / muxrate * 100, 2),
        size_over_expected_pct=round(total / size_expected * 100, 2),
        win_s=win, n_windows=len(rates),
        win_rate_mean=round(mean), win_rate_std=round(var ** 0.5),
        win_err_p50_pct=round(q(err, 0.50) * 100, 2),
        win_err_p95_pct=round(q(err, 0.95) * 100, 2),
        win_err_max_pct=round(err[-1] * 100, 1) if err else 0,
        pcr_gap_max_ms=round(max_gap * 1000, 1),
        skew_ms_min=min([v[0] for v in skew.values()], default=0),
        skew_ms_max=max([v[1] for v in skew.values()], default=0),
        skew_spread_ms=round(max([v[1] for v in skew.values()], default=0)
                            - min([v[0] for v in skew.values()], default=0), 1),
        pcr_gap_max_ms_ok=max_gap <= 0.1,
        payload_p50_bps=round(q(pbps, 0.50)),
        payload_p95_bps=round(q(pbps, 0.95)),
        payload_max_bps=round(pbps[-1]) if pbps else 0,
        payload_over_budget_windows=n_over,
        rxbuf_peak_kb=round(pb_hi / 1024, 1),
    )


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('ts')
    ap.add_argument('--muxrate', type=int, required=True, help='bit/s')
    ap.add_argument('--win', type=float, default=0.1)
    a = ap.parse_args()
    print(json.dumps(metrics(a.ts, a.muxrate, a.win), indent=1))
