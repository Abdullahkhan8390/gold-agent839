# journal.py — append-only journal · v1
from __future__ import annotations
import csv, os, datetime as dt
from pathlib import Path

JOURNAL_DIR = Path(os.getenv("JOURNAL_DIR", "./journal"))
TRADES_CSV  = JOURNAL_DIR / "trades.csv"
BLOCKED_CSV = JOURNAL_DIR / "blocked.csv"
PIP = 0.10                      # XAUUSD: 80p == $8.00  (tumhare logs se confirm)

TRADE_FIELDS = [
 "trade_id","ts_open","ts_close","symbol","setup","grade","score","direction",
 "entry_expected","entry_actual","slippage_pips","spread_at_fill","fill_latency_ms",
 "sl","tp1","tp2","sl_struct_pips","sl_final_pips","atr_pips","sl_atr_ratio",
 "shadow_sl_pips","shadow_sl_atr_ratio","shadow_outcome","shadow_r",
 "vol_x","vol_bucket","adx_h1","rsi_h1","d1_bias","h4_bias","m15_bias",
 "regime","dxy_pct","data_source","data_degraded",
 "exit_reason","pips","r_multiple","risk_usd","hold_min","notes",
]
BLOCKED_FIELDS = [
 "block_id","ts_block","symbol","setup","direction","entry_level","block_reason","score",
 "vol_x","adx_h1","rsi_h1","d1_bias","data_source","px_at_block",
 "px_30m","px_60m","px_120m","mfe_120m","mae_120m",
 "would_hit_tp","would_hit_sl","verdict","resolved_at","notes",
]

def _now(): return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

def _ensure(path, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with path.open("w", newline="") as f:
            csv.DictWriter(f, fieldnames=fields).writeheader()

def _append(path, fields, row):
    _ensure(path, fields)
    with path.open("a", newline="") as f:
        csv.DictWriter(f, fieldnames=fields, extrasaction="ignore").writerow(
            {k: row.get(k, "") for k in fields})

# ---------- helpers ----------
def vol_bucket(v):
    if v in (None, "", "N/A"): return "NA"
    v = float(v)
    if v < 0.2:  return "DEAD"
    if v < 0.5:  return "VERY_WEAK"
    if v < 0.8:  return "WEAK"
    if v <= 2.0: return "NORMAL"
    return "SPIKE"

def slippage_pips(direction, expected, actual):
    """Adverse slippage = positive."""
    if None in (expected, actual): return ""
    d = (actual - expected) if direction.upper() == "BUY" else (expected - actual)
    return round(d / PIP, 2)

def make_trade(raw: dict) -> dict:
    """Fills all derived fields so your main loop only passes raw values."""
    r = dict(raw); r.setdefault("trade_id", _now() + "-" + str(raw.get("setup","?")))
    d = (r.get("direction") or "").upper()
    r["slippage_pips"]    = slippage_pips(d, r.get("entry_expected"), r.get("entry_actual"))
    r["vol_bucket"]       = vol_bucket(r.get("vol_x"))
    atr, slf = r.get("atr_pips"), r.get("sl_final_pips")
    r["sl_atr_ratio"]     = round(slf / atr, 2) if atr and slf else ""
    sh = r.get("shadow_sl_pips")
    r["shadow_sl_atr_ratio"] = round(sh / atr, 2) if atr and sh else ""
    p, sl = r.get("pips"), slf
    r["r_multiple"]       = round(float(p) / sl, 2) if p not in (None,"") and sl else ""
    r.setdefault("data_degraded", False)
    return r

def log_trade(raw: dict):
    row = make_trade(raw)
    _append(TRADES_CSV, TRADE_FIELDS, row)
    return row["trade_id"]

# ---------- blocked / near-miss ----------
def register_blocked(*, setup, direction, entry_level, block_reason, score=None,
                     vol_x=None, adx_h1=None, rsi_h1=None, d1_bias=None,
                     data_source=None, symbol="GOLD", notes=""):
    bid = f'{_now()}|{setup}|{direction}|{entry_level}'
    _append(BLOCKED_CSV, BLOCKED_FIELDS, dict(
        block_id=bid, ts_block=_now(), symbol=symbol, setup=setup, direction=direction,
        entry_level=entry_level, block_reason=block_reason, score=score, vol_x=vol_x,
        adx_h1=adx_h1, rsi_h1=rsi_h1, d1_bias=d1_bias,
        data_source=data_source, px_at_block=entry_level, notes=notes))
    return bid

def evaluate_blocked(direction, entry, bars, target_pips=80, stop_pips=80):
    """Walk M15 bars in order. Pessimistic: adverse checked first.
    bars = [{'o':..,'h':..,'l':..,'c':..}, ...] after block time."""
    tgt, stp = target_pips * PIP, stop_pips * PIP
    d = direction.upper()
    for b in bars:
        if d == "SHORT":
            if b["h"] >= entry + stp: return "hit_sl", -1.0
            if b["l"] <= entry - tgt: return "hit_tp",  1.0
        else:
            if b["l"] <= entry - stp: return "hit_sl", -1.0
            if b["h"] >= entry + tgt: return "hit_tp",  1.0
    return "none", 0.0

def resolve_blocked(block_id, bars, target_pips=80, stop_pips=80):
    """Call ~120m after block. Rewrites blocked.csv in place (small file)."""
    rows = list(csv.DictReader(BLOCKED_CSV.open()))
    for r in rows:
        if r["block_id"] != block_id: continue
        entry = float(r["entry_level"])
        out, rr = evaluate_blocked(r["direction"], entry, bars, target_pips, stop_pips)
        r["would_hit_tp"] = out == "hit_tp"
        r["would_hit_sl"] = out == "hit_sl"
        r["verdict"] = {"hit_tp":"FILTER_COST","hit_sl":"FILTER_SAVED","none":"NEUTRAL"}[out]
        r["resolved_at"] = _now()
        if bars:
            r["px_120m"] = bars[-1]["c"]
    with BLOCKED_CSV.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BLOCKED_FIELDS); w.writeheader(); w.writerows(rows)
