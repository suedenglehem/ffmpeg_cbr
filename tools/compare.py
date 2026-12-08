#!/usr/bin/env python3
"""Compare two matrix result dirs config-by-config (CBR A/B tables).
usage: compare.py DIR_A DIR_B [win_suffix]   (win_suffix default .m01.json)"""
import glob, json, os, sys

da, db, suf = sys.argv[1], sys.argv[2], (sys.argv[3] if len(sys.argv) > 3 else '.m01.json')
KEYS = ['size_over_expected_pct', 'win_err_p95_pct', 'skew_spread_ms',
        'rxbuf_peak_kb', 'pcr_gap_max_ms']


def load(d):
    out = {}
    for j in glob.glob(os.path.join(d, '*' + suf)):
        name = os.path.basename(j)[:-len(suf)]
        dd = json.load(open(j))
        if 'error' not in dd:
            out[name] = dd
    return out


A, B = load(da), load(db)
hdr = f"{'config':26}" + ''.join(f"{k[:12]:>26}" for k in KEYS)
print(hdr)
print('-' * len(hdr))
for name in sorted(A):
    if name not in B:
        print(f"{name:26} MISSING in {db}")
        continue
    row = f"{name:26}"
    for k in KEYS:
        a, b = A[name].get(k, float('nan')), B[name].get(k, float('nan'))
        row += f"{a:12.1f}->{b:11.1f}   "
    print(row)

# aggregate
print(f"\n{'AGGREGATE':26}" + ''.join(f"{k[:12]:>26}" for k in KEYS))
for k in KEYS:
    common = [n for n in A if n in B]
    mean_a = sum(A[n][k] for n in common) / len(common)
    mean_b = sum(B[n][k] for n in common) / len(common)
    mx_a = max(A[n][k] for n in common)
    mx_b = max(B[n][k] for n in common)
    print(f"{k:26}{mean_a:12.1f}->{mean_b:11.1f}  max {mx_a:.1f}->{mx_b:.1f}")
