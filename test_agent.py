#!/usr/bin/env python3
"""
test_agent.py — regression harness for agent.py (v11.5)

Run:   python test_agent.py

PASS = passes now, must keep passing
FAIL = fails now = known bug. Phase-1 fixes ke baad PASS ho jana chahiye.
"""
import datetime
import agent as A

UTC = datetime.timezone.utc
_TESTS = []


def test(fn):
    _TESTS.append(fn)
    return fn


# ---------------- helpers ----------------

def mk_bars(n=30, base=3600.0, last_body=4.0, up=True):
    bars = []
    for i in range(n - 1):
        bars.append({"t": 1_000_000 + i * 900,
                     "o": base, "h": base + 1.0, "l": base - 1.0, "c": base})
    t = 1_000_000 + (n - 1) * 900
    if up:
        bars.append({"t": t, "o": base, "h": base + last_body,
                     "l": base - 0.5, "c": base + last_body})
    else:
        bars.append({"t": t, "o": base, "h": base + 0.5,
                     "l": base - last_body, "c": base - last_body})
    return bars


def mk_state(bias=0.0, atr=8.0, rsi=50.0, price=3600.0, e20=None,
             hi_prev=None, lo_prev=None, bars=None):
    e20 = price + 100.0 if e20 is None else e20
    hi_prev = price + 1000.0 if hi_prev is None else hi_prev
    lo_prev = price - 1000.0 if lo_prev is None else lo_prev
    return {"label": "TEST", "price": price, "e20": e20, "e50": e20, "e200": e20,
            "rsi": rsi, "atr": atr, "bias": bias,
            "hi_prev": hi_prev, "lo_prev": lo_prev,
            "_bars": bars if bars is not None else mk_bars(30, base=price)}


def empty_st(*sigs):
    return {"open_signals": [dict(s) for s in sigs], "history": [],
            "stats": {"total": 0, "wins": 0, "losses": 0,
                      "expired": 0, "breakeven": 0, "total_pips": 0}}


# ================= BASELINE (must stay green) =================

@test
def t01_breakeven_pips():
    """TP1 hit then SL -> +0.5R, exit = entry."""
    sig = {"side": "SHORT", "entry": 3608.28462, "sl": 3600.28462,
           "tp1": 3600.28462, "tp2": 3592.28462, "risk": 8.0}
    now = datetime.datetime(2026, 12, 1, 16, 45, 23, tzinfo=UTC)
    A._resolve_sig(sig, "SL", 3608.28462, 3592.28462,
                   3608.28462, 3608.28462, 8.0, now, 0.7, True)
    assert sig["result"] == "BREAKEVEN", sig["result"]
    assert abs(sig["pips"] - 40.0) < 0.1, sig["pips"]
    assert abs(sig["exit_price"] - 3608.28462) < 1e-6


@test
def t02_win_pips():
    """TP2 -> +1.5R (50% at TP1 + 100% remaining at TP2)."""
    sig = {"side": "LONG", "entry": 3628.18373, "risk": 8.0}
    now = datetime.datetime(2026, 11, 27, 23, 38, tzinfo=UTC)
    A._resolve_sig(sig, "TP2", 3644.18373, 3644.18373,
                   3628.18373, 3628.18373, 8.0, now, 8.2, True)
    assert sig["result"] == "WIN", sig["result"]
    assert abs(sig["pips"] - 120.0) < 0.1, sig["pips"]


# ================= KNOWN BUGS (fail now) =================

@test
def t03_expiry_must_not_preempt_intrabar():
    """Bot 2h late chala. Trade ki life ke andar TP2 hit ho chuka tha.
    Current: age>max_hours -> EXPIRED (0R). Honest: WIN (+1.5R)."""
    created = datetime.datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)  # expiry Dec 3 10:00
    sig = {"side": "LONG", "entry": 3600.0, "sl": 3592.0,
           "tp1": 3608.0, "tp2": 3616.0, "risk": 8.0, "id": "T03",
           "created_at": created.isoformat(), "max_hours": 24,
           "checked_until_ts": int(created.timestamp())}
    t0 = int(datetime.datetime(2026, 12, 3, 8, 0, tzinfo=UTC).timestamp())
    bars = [{"t": t0, "o": 3610.0, "h": 3617.0, "l": 3609.0, "c": 3616.0}]
    now = datetime.datetime(2026, 12, 3, 12, 0, tzinfo=UTC)  # age 26h
    st = empty_st(sig)
    resolved, still, tp1e = A.check_open_signals(st, 3616.0, now, bars=bars)
    assert len(resolved) == 1, [s.get("result") for s in resolved]
    assert resolved[0]["result"] == "WIN", \
        f"TP2 life ke andar hit hua, par result={resolved[0]['result']}"


@test
def t04_sl_initial_must_survive_be_move():
    """TP1 ke baad sl->entry hota hai, par sl_initial mar jata hai."""
    created = datetime.datetime(2026, 12, 1, 11, 45, 24, tzinfo=UTC)
    sig = {"side": "LONG", "entry": 3645.24478, "sl": 3637.24478,
           "tp1": 3653.24478, "tp2": 3661.24478, "risk": 8.0, "id": "T04",
           "created_at": created.isoformat(), "max_hours": 24,
           "checked_until_ts": int(created.timestamp())}
    now = datetime.datetime(2026, 12, 1, 12, 45, 24, tzinfo=UTC)
    bars = [{"t": int(created.timestamp()) + 60,
             "o": 3646.0, "h": 3654.0, "l": 3645.5, "c": 3653.0}]
    st = empty_st(sig)
    resolved, still, tp1e = A.check_open_signals(st, 3653.0, now, bars=bars)
    s = (still or resolved)[0]
    assert s.get("sl_initial") is not None, \
        "sl_initial field hi nahi — R baad mein compute nahi ho sakta"
    assert abs(s["sl_initial"] - 3637.24478) < 1e-6, s["sl_initial"]
    assert abs(s["sl"] - 3645.24478) < 1e-6, f"sl BE pe move nahi hua: {s['sl']}"


@test
def t05_scalp_must_respect_d1_veto():
    """find_scalp mein D1 veto wired hona chahiye."""
    m = mk_state(bias=0.33, atr=8.0, rsi=55.0, price=3600.0)
    hh = mk_state(bias=0.33, atr=18.0, rsi=55.0, price=3600.0)
    h4s = mk_state(bias=0.33)
    dd = mk_state(bias=-1.00)
    try:
        cands = A.find_scalp(m, hh, h4s, dd)
    except TypeError:
        raise AssertionError("find_scalp mein dd param nahi — D1 veto wired nahi")
    longs = [c for c in cands if c[0] == "LONG"]
    assert not longs, f"D1 bias -1.00, phir bhi {len(longs)} LONG: {longs}"


@test
def t06_very_weak_volume_must_not_fire():
    """0.46x VERY WEAK = grade B fail hona chahiye."""
    sig = {"side": "SHORT", "entry": 3609.3265,
           "why": "M15 momentum (RSI 71)", "risk": 8.0}
    ctx = {"news_ok": True, "news_event": None,
           "dxy_change_4h": None, "volume_ratio": 0.46}
    g, sc, notes = A.grade_signal(sig, ctx, h1_close=None, ref_atr=None)
    assert g not in ("A", "B"), \
        f"0.46x VERY WEAK phir bhi grade {g} (score {sc}) — fires"


@test
def t07_volume_ratio_must_skip_incomplete_bar():
    """v[-1] = abhi ka adhoora bar. Skip hona chahiye."""
    orig = A.fetch
    vols = [100] * 24 + [1]

    def fake(interval, rng, symbol="GC=F", use_periods=False, server="query1"):
        return {"chart": {"result": [{"indicators": {"quote": [{"volume": vols}]}}]}}

    A.fetch = fake
    try:
        r = A.fetch_gc_volume_ratio()
    finally:
        A.fetch = orig
    assert r is not None, "ratio None"
    assert r >= 0.5, f"ratio {r} — incomplete last bar numerator mein aa gaya"


@test
def t08_atr_sanity_floor():
    """gold M15 ATR 0.42 accept nahi hona chahiye."""
    m = A.state(mk_bars(80, base=3600.0), "M15")
    assert m is not None
    m["atr"] = 0.42
    b = A.build("scalp", m, "LONG", "M15 momentum", ref_atr=None)
    assert b is None, \
        f"build() ne atr=0.42 accept kiya -> SL {b['sl_pips']}p on gold"


@test
def t09_friday_late_must_skip():
    """is_market_open() Friday 21:00+ pe closed dena chahiye."""
    assert hasattr(A, "is_market_open"), \
        "is_market_open() nahi — Friday 22:00+ pe stale bars se signal banta hai"
    fri = datetime.datetime(2026, 11, 27, 23, 0, tzinfo=UTC)
    assert not A.is_market_open(fri), "Friday 23:00 UTC closed hona chahiye"


# ---------------- runner ----------------

def run():
    print("=" * 66)
    print(" agent.py regression harness")
    print("=" * 66)
    green = red = 0
    for fn in _TESTS:
        try:
            fn()
            print(f"  PASS   {fn.__name__}")
            green += 1
        except AssertionError as e:
            print(f"  FAIL   {fn.__name__}")
            print(f"         → {e}")
            red += 1
        except Exception as e:
            print(f"  ERROR  {fn.__name__}")
            print(f"         → {type(e).__name__}: {e}")
            red += 1
    print("-" * 66)
    print(f"  {green} pass · {red} fail")
    print("=" * 66)
    if red:
        print("\nHar FAIL ek known bug hai. Phase-1 ke baad 9/9 PASS hona chahiye.")
    return 0 if not red else 1

@test
def t10_gap_allows_fast_moves():
    """Fast move: gap $15 with ATR $20 → threshold $40, should pass."""
    ok, gap, thresh, _ = A.check_gap(3600.0, 3615.0, 20.0)
    assert ok, f"gap ${gap:.2f} vs threshold ${thresh:.2f} — should pass"
    assert abs(gap - 15.0) < 0.01, f"gap calc wrong: {gap}"


@test
def t11_gap_catches_corruption():
    """Real corruption: gap $500, ATR $10 → threshold $20, must abort."""
    ok, gap, thresh, reason = A.check_gap(3600.0, 4100.0, 10.0)
    assert not ok, f"corruption should abort"
    assert reason is not None
    assert "ATR" in reason, f"reason not informative: {reason}"


@test
def t12_todays_real_aborts_would_pass():
    """Aaj ke 4 actual aborts — abhi pass hone chahiye the."""
    scenarios = [
        (3749.25, 3761.17, 22.0),   # gap $11.92
        (3730.93, 3743.45, 22.0),   # gap $12.52
        (3649.90, 3674.61, 25.0),   # gap $24.71
        (3647.90, 3632.20, 25.0),   # gap $15.70
    ]
    for live, close, atr in scenarios:
        ok, gap, thresh, reason = A.check_gap(live, close, atr)
        assert ok, f"gap ${gap:.2f} (ATR ${atr}) wrongly aborted: {reason}"
    
if __name__ == "__main__":
    raise SystemExit(run())
