#!/usr/bin/env python3
"""Rate constancy of an MPEG-TS, TWO views, 100 ms windows.

PCR-keyed (columns 2-8): bytes per window of the muxer's DECLARED clock.
This is what the decoder's compliance buffer sees. Old muxer's PCR IS the
byte counter, so its PCR-keyed total is flat BY CONSTRUCTION (and its clock
is invalid when payload runs over muxrate). cbr_hold pins PCR to media time,
so the same flat wire plots with variation here - this view measures
timestamps, not the link.

Byte-position (cols 9-10 stdevs): slicing by bytes consumed at muxrate = the
physical link. Total flat here == no wire peaks, period (null PID 0x1FFF
stuffing fills around held payload - padding IS MPEG-TS's CBR mechanism).
Payload stdev here shows how much the muxer moved payload vs NULL around.

Prints CSV: muxrate, pcr_total_stdev_pct, payload_mean_bps, payload_min, p1,
p99, max, payload_stdev_pct, byte_total_stdev_pct, byte_payload_stdev_pct
Usage: rateprofile.py FILE --muxrate BITS_S
"""
import sys

PKT = 188
WIN_US = 100_000  # 100 ms

def stats(vals):
    if not vals:
        return (0, 0, 0, 0, 0, 0.0)
    mean = sum(vals) / len(vals)
    sd = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
    sv = sorted(vals)
    return (round(mean), sv[0], sv[max(0, len(sv) // 100)],
            sv[min(len(sv) - 1, len(sv) * 99 // 100)], sv[-1],
            100.0 * sd / mean if mean else 0.0)

def main():
    args = sys.argv[1:]
    data = open(args[0], "rb").read()
    mux = int(args[args.index("--muxrate") + 1])
    off = 0
    while off < PKT and data[off] != 0x47:
        off += 1
    n = (len(data) - off) // PKT
    tot, pay = {}, {}
    t_us = None
    last_pcr = None
    for k in range(n):
        i = off + k * PKT
        if data[i] != 0x47:
            break
        afi = (data[i + 3] >> 4) & 3
        if afi >= 2 and data[i + 4] > 0 and (data[i + 5] & 0x10):  # adaptation w/ PCR
            b = data[i + 6:i + 12]
            base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
            ext = ((b[4] & 1) << 8) | b[5]
            pcr = base * 1000000 // 90000 + ext * 1000000 // 27000000
            if t_us is None:
                t_us = pcr
            elif abs(pcr - last_pcr) > 700_000:
                t_us += pcr - last_pcr
            else:
                t_us = pcr
            last_pcr = pcr
        if t_us is None:
            continue
        w = t_us // WIN_US
        tot[w] = tot.get(w, 0) + PKT
        pid = ((data[i + 1] & 0x1F) << 7) | data[i + 2]
        if pid != 0x1FFF and not (afi == 2) and not (afi == 3 and data[i + 4] >= 182):
            pay[w] = pay.get(w, 0) + PKT  # payload-bearing real packet
    ws = sorted(tot)
    mid = ws[1:-1] if len(ws) > 3 else ws
    tv = [tot[w] * 10 * 8 for w in mid]
    pv = [pay.get(w, 0) * 10 * 8 for w in mid]
    _, tmin, _, _, _, tsd = stats(tv)
    pm, pmin, pp1, pp99, pmax, psd = stats(pv)
    # Physical view: a device draining at muxrate slices by BYTE POSITION
    # (payload+NULL total is flat there iff the wire is CBR at the link).
    wb = mux // 8 // 10  # 100 ms of wire, bytes
    btot, bpay = {}, {}
    for k in range(n):
        i = off + k * PKT
        if data[i] != 0x47:
            break
        w = (k * PKT) // wb
        btot[w] = btot.get(w, 0) + PKT
        afi = (data[i + 3] >> 4) & 3
        pid = ((data[i + 1] & 0x1F) << 7) | data[i + 2]
        if pid != 0x1FFF and afi != 2 and not (afi == 3 and data[i + 4] >= 182):
            bpay[w] = bpay.get(w, 0) + PKT
    bws = sorted(btot)[1:-1]
    _, _, _, _, _, btsd = stats([btot[w] * 10 * 8 for w in bws])
    _, _, _, _, _, bpsd = stats([bpay.get(w, 0) * 10 * 8 for w in bws])
    print("%d,%.3f,%d,%d,%d,%d,%d,%.3f,%.3f,%.3f"
          % (mux, tsd, pm, pmin, pp1, pp99, pmax, psd, btsd, bpsd))

if __name__ == "__main__":
    main()
