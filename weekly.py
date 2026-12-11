#!/usr/bin/env python3
"""weekly.py — Sunday report. Pure stdlib."""
import csv, collections
from pathlib import Path

TH = {"expectancy": 5.0, "pf": 1.15, "maxdd": 750, "slippage": 8.0}
T = Path("./journal/trades.csv"); B = Path("./journal/blocked.csv")
rows = list(csv.DictReader(T.open())) if T.exists() else []
blk  = list(csv.DictReader(B.open())) if B.exists() else []
f = lambda r, k: float(r[k]) if r.get(k) not in (None, "", "None") else 0.0

wins  = [r for r in rows if f(r,"pips") > 0]
loss  = [r for r in rows if f(r,"pips") < 0]
be    = [r for r in rows if f(r,"pips") == 0]
net   = sum(f(r,"pips") for r in rows)
gw, gl = sum(f(r,"pips") for r in wins), abs(sum(f(r,"pips") for r in loss))
pf    = round(gw/gl, 2) if gl else float("inf")
exp   = round(net/len(rows), 1) if rows else 0

# max drawdown on cumulative pips (chronological)
eq, peak, dd = 0, 0, 0
for r in sorted(rows, key=lambda x: x["ts_close"]):
    eq += f(r,"pips"); peak = max(peak, eq); dd = max(dd, peak-eq)

slips = [f(r,"slippage_pips") for r in rows if r.get("slippage_pips") not in (None,"")]
avg_slip = round(sum(slips)/len(slips), 1) if slips else 0
deg   = sum(1 for r in rows if str(r.get("data_degraded")).lower() == "true")
na    = sum(1 for r in rows if r.get("vol_bucket") == "NA")

print(f"=== WEEK REPORT · {len(rows)} trades ===")
print(f"W/L/BE      : {len(wins)}/{len(loss)}/{len(be)}  ({100*len(wins)//max(len(rows),1)}%)")
print(f"Net / Exp   : {net:+.0f}p / {exp:+.1f}p per trade")
print(f"PF / MaxDD  : {pf} / {dd:.0f}p")
print(f"Avg slippage: {avg_slip}p   |  data_degraded: {deg}  |  vol NA: {na}")

def verdict(name, val, limit, low_is_bad=True):
    ok = val >= limit if low_is_bad else val <= limit
    print(f"  {'✅ PASS' if ok else '❌ FAIL'}  {name}: {val} (limit {limit})")
print("\n-- thresholds --")
verdict("Expectancy", exp, TH["expectancy"])
verdict("ProfitFactor", pf, TH["pf"])
verdict("MaxDD", dd, TH["maxdd"], low_is_bad=False)
verdict("Slippage", avg_slip, TH["slippage"], low_is_bad=False)

print("\n-- by vol bucket --")
g = collections.defaultdict(list)
for r in rows: g[r.get("vol_bucket","?")].append(f(r,"pips"))
for k,v in sorted(g.items()):
    print(f"  {k:10s} n={len(v):3d}  net={sum(v):+7.0f}p  avg={sum(v)/len(v):+6.1f}p")

print("\n-- by setup x grade --")
g2 = collections.defaultdict(list)
for r in rows: g2[(r.get("setup","?"), r.get("grade","?"))].append(f(r,"pips"))
for k,v in sorted(g2.items()):
    print(f"  {k[0]:18s} {k[1]:3s}  n={len(v):3d}  net={sum(v):+7.0f}p")

print("\n-- shadow clamp (ATR-relative) --")
cmp = collections.Counter(r.get("shadow_outcome","?") for r in rows if r.get("shadow_sl_pips"))
for k,v in cmp.items(): print(f"  {k:14s} {v}")
print("  clamp_cost = clamped-loss jo shadow-win hota | clamp_saved = dono loss")

print("\n-- blocked / near-miss --")
bc = collections.Counter(b.get("block_reason","?") for b in blk)
for k,v in bc.most_common(): print(f"  {k:12s} {v}")
bv = collections.Counter(b.get("verdict","unresolved") for b in blk
                         if b.get("block_reason") != "duplicate")
print("  verdicts (duplicates excluded):")
for k,v in bv.most_common(): print(f"    {k:14s} {v}")
