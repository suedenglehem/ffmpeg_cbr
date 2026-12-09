#!/usr/bin/env python3
"""Offline MPEG-TS validity validator (the demuxer silently repairs dts<pcr,
so demux warnings are NOT ground truth). Checks, per PID:
  dts<pcr      : every PES dts >= most recent PCR on its PID (ISO 13818-1)
  nonmono      : PCR non-decreasing within a PID (no discontinuity marked)
  gap>100ms    : PCR period <= 100 ms per PID (spec limit)
usage: tsvalidate.py FILE.ts [FILE.ts ...]   (uses tools/tsmeasure.py parser)
"""
import importlib.util, os, sys

_spec = importlib.util.spec_from_file_location(
    "tsm", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tsmeasure.py"))
tsm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tsm)


def validate(fn):
    r = tsm.parse(fn)
    ev = [(idx, 'P', pcr27) for idx, pcr27 in r['pcrs']]
    # pes entries carry dts (preferred) or pts; compare vs PCR per ISO rule
    ev += [(idx, 'D', (pid, ts90)) for idx, pid, ts90 in r['pes']]
    ev.sort(key=lambda e: e[0])
    last_pcr = {}
    v_dts = v_mono = v_gap = 0
    worst_lead = 0.0
    worst_gap = 0.0
    for idx, kind, val in ev:
        if kind == 'P':
            pid = r['pids'][idx]
            lp = last_pcr.get(pid)
            if lp is not None:
                if val < lp:
                    v_mono += 1
                else:
                    g = (val - lp) / 27e6
                    if g > 0.1:
                        v_gap += 1
                    worst_gap = max(worst_gap, g)
            last_pcr[pid] = max(lp, val) if lp is not None else val
        else:
            pid, ts90 = val
            lp = last_pcr.get(pid)
            if lp is not None and ts90 * 300 < lp:
                v_dts += 1
                worst_lead = max(worst_lead, (lp - ts90 * 300) / 27e6)
    return v_dts, v_mono, v_gap, worst_lead, worst_gap


if __name__ == '__main__':
    bad = 0
    for fn in sys.argv[1:]:
        v_dts, v_mono, v_gap, lead, gap = validate(fn)
        ok = (v_dts == 0 and v_mono == 0 and v_gap == 0)
        bad += 0 if ok else 1
        print(f"{'OK ' if ok else 'BAD'} {os.path.basename(fn):34} "
              f"dts<pcr={v_dts} nonmono={v_mono} gap>100ms={v_gap} "
              f"worst_lead={lead * 1000:.0f}ms worst_gap={gap * 1000:.0f}ms")
    sys.exit(1 if bad else 0)
