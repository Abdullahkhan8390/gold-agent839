#!/usr/bin/env python3
"""
backtest.py — Agent v15 Strategy Backtester

Replays agent.py v15's SMC logic bar-by-bar over historical H1 data,
reports win rate, PF, expectancy, drawdown.

WHY H1 (not M5):
  Live uses M5 MSS. Free historical M5 is only ~30 days → 2-3 trades,
  no statistical meaning. H1 gives ~5000 bars / ~200 days.

FIDELITY TRADE-OFFS (documented, not bugs):
  - MSS trigger: H1 (live: M5)      → fewer, wider trades
  - Entry: next H1 bar open          → realistic slippage proxy
  - Ambiguous bar: SL checked 1st    → pessimistic
  - Trail: 10 H1 bars (10h)          → wider than live
  - grade_smc sees dxy=None,vol=None → -20 penalty automatic

USAGE:
  python backtest.py                       # auto-source fallback
  python backtest.py --bars 3000
  python backtest.py --grade A             # only grade A
  python backtest.py --source yahoo
  python backtest.py --source auto         # deriv → twelvedata → yahoo
  python backtest.py --window 400          # lighter warmup
"""
import sys, argparse, datetime, csv, os
sys.path.insert(0, ".")

from agent import (
    fetch_deriv, fetch_ohlc_yahoo, fetch_twelvedata,
    bucketed, find_swings, build_poi_list, find_liquidity,
    detect_mss, premium_discount, find_smc_setups,
    build_smc_sig, grade_smc, atr_last,
    PIP, MIN_RR, MAX_SL_PIPS, TRAIL_TRIGGER_PIPS,
    TRAIL_BE_CUSHION, TRAIL_M5_BARS, KIND_HOLD_HOURS, STRATEGY_V,
)

UTC = datetime.timezone.utc


def simulate_trade(sig, entry_price, future_bars, max_bars):
    """Bar-by-bar exit sim. SL checked before TP (pessimistic)."""
    side = sig["side"]
    entry = entry_price
    sl = sig["sl"]
    tp = sig["tp2"]
    sl_init = sig["sl"]
    trail_active = False

    limit = min(len(future_bars), max_bars)

    for i in range(limit):
        bar = future_bars[i]

        # 1) SL / TP on this bar (SL first — pessimistic)
        if side == "LONG":
            if bar["l"] <= sl:
                return ("TRAIL_STOP" if trail_active else "SL"), sl, i
            if bar["h"] >= tp:
                return "TP", tp, i
        else:
            if bar["h"] >= sl:
                return ("TRAIL_STOP" if trail_active else "SL"), sl, i
            if bar["l"] <= tp:
                return "TP", tp, i

        # 2) Trail update from this bar's close
        close = bar["c"]
        profit_pips = ((close - entry) if side == "LONG" else (entry - close)) / PIP
        if profit_pips >= TRAIL_TRIGGER_PIPS:
            recent = future_bars[max(0, i - TRAIL_M5_BARS + 1):i + 1]
            if len(recent) >= TRAIL_M5_BARS:
                risk_amt = abs(entry - sl_init)
                if side == "LONG":
                    floor = entry + TRAIL_BE_CUSHION * risk_amt
                    swing = min(b["l"] for b in recent)
                    new_sl = max(swing, floor)
                    if new_sl > sl and new_sl < close:
                        sl = new_sl
                        trail_active = True
                else:
                    floor = entry - TRAIL_BE_CUSHION * risk_amt
                    swing = max(b["h"] for b in recent)
                    new_sl = min(swing, floor)
                    if new_sl < sl and new_sl > close:
                        sl = new_sl
                        trail_active = True

    # Expired — exit at last available bar's close
    if limit < 1:
        return "EXPIRED", entry, 0
    return "EXPIRED", future_bars[limit - 1]["c"], limit - 1


def run_backtest(bars, window_size=600, grade_filter=None):
    """Main replay loop."""
    trades = []
    i = window_size
    total = len(bars)

    while i < total - 1:
        window = bars[i - window_size + 1:i + 1]
        spot = bars[i]["c"]

        h4_window = bucketed(window, 4)

        h4_atr = atr_last([b["h"] for b in h4_window],
                          [b["l"] for b in h4_window],
                          [b["c"] for b in h4_window], 14)
        h1_atr = atr_last([b["h"] for b in window],
                          [b["l"] for b in window],
                          [b["c"] for b in window], 14)
        if h4_atr <= 0 or h1_atr <= 0:
            i += 1
            continue

        h4_pois = build_poi_list(h4_window, "H4")
        h1_pois = build_poi_list(window, "H1")
        h4_liq = find_liquidity(h4_window, lb=3)
        h1_liq = find_liquidity(window, lb=3)

        h4_swings = find_swings(h4_window, lb=3)
        h1_swings = find_swings(window, lb=3)
        h4_range = ((min(s[1] for s in h4_swings[-20:]),
                     max(s[1] for s in h4_swings[-20:]))
                    if len(h4_swings) >= 5 else (spot - 50, spot + 50))
        h1_range = ((min(s[1] for s in h1_swings[-20:]),
                     max(s[1] for s in h1_swings[-20:]))
                    if len(h1_swings) >= 5 else (spot - 30, spot + 30))

        # H1 as both LTF and MTF — approximation
        setups = find_smc_setups(
            h4_pois, h1_pois, window, window, spot,
            h4_atr, h1_atr, h4_liq, h1_liq, h4_range, h1_range,
        )

        fired = False
        for setup in setups:
            sig = build_smc_sig(setup, spot, h4_atr, "H4/H1")
            if sig is None:
                continue

            # Backtest ctx — no historical news/DXY/volume
            ctx = {"news_ok": True, "dxy_change_4h": None, "volume_ratio": None}
            g, sc, _ = grade_smc(sig, ctx)
            if grade_filter and g != grade_filter:
                continue
            if g not in ("A", "B"):
                continue

            if i + 1 >= total:
                break
            entry_price = bars[i + 1]["o"]
            max_hours = KIND_HOLD_HOURS.get(sig["kind"], 8)
            max_bars = int(max_hours)

            future = bars[i + 1:]
            result, exit_price, exit_idx = simulate_trade(
                sig, entry_price, future, max_bars
            )

            pips = (((exit_price - entry_price) if sig["side"] == "LONG"
                     else (entry_price - exit_price)) / PIP)

            trades.append({
                "side": sig["side"],
                "entry": round(entry_price, 2),
                "sl": round(sig["sl"], 2),
                "tp": round(sig["tp2"], 2),
                "exit": round(exit_price, 2),
                "result": result,
                "pips": round(pips, 1),
                "rr_target": sig["rr"],
                "risk_pips": round(sig["risk"] / PIP, 1),
                "grade": g, "score": sc,
                "entry_ts": bars[i + 1]["t"],
                "entry_iso": datetime.datetime.fromtimestamp(
                    bars[i + 1]["t"], tz=UTC).isoformat(),
                "why": sig["why"][:120],
            })

            fired = True
            # Skip past the trade's life + 1 more bar
            i = i + exit_idx + 2
            break

        if not fired:
            i += 1

    return trades


def compute_stats(trades):
    if not trades:
        return {"total": 0, "wins": 0, "losses": 0, "be": 0, "expired": 0,
                "win_rate": 0, "total_pips": 0, "avg_pips": 0,
                "avg_win": 0, "avg_loss": 0, "pf": 0, "max_dd": 0,
                "longs": 0, "shorts": 0}

    wins = [t for t in trades if t["pips"] > 5]
    losses = [t for t in trades if t["pips"] < -5]
    be = [t for t in trades if -5 <= t["pips"] <= 5]
    expired = [t for t in trades if t["result"] == "EXPIRED"]

    gp = sum(t["pips"] for t in wins)
    gl = abs(sum(t["pips"] for t in losses))

    cum = peak = max_dd = 0.0
    for t in trades:
        cum += t["pips"]
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)

    total = len(trades)
    dec = len(wins) + len(losses)

    return {
        "total": total,
        "wins": len(wins), "losses": len(losses),
        "be": len(be), "expired": len(expired),
        "win_rate": (len(wins) / dec * 100) if dec > 0 else 0,
        "total_pips": round(sum(t["pips"] for t in trades), 1),
        "avg_pips": round(sum(t["pips"] for t in trades) / total, 1),
        "avg_win": round(gp / len(wins), 1) if wins else 0,
        "avg_loss": round(-gl / len(losses), 1) if losses else 0,
        "pf": round(gp / gl, 2) if gl > 0 else 0,
        "max_dd": round(max_dd, 1),
        "longs": sum(1 for t in trades if t["side"] == "LONG"),
        "shorts": sum(1 for t in trades if t["side"] == "SHORT"),
    }


def load_bars(source, bars_count):
    """Fetch H1 bars with fallback chain. source='auto' → deriv→twelvedata→yahoo."""
    chain = (["deriv", "twelvedata", "yahoo"]
             if source == "auto" else [source])
    bars = []
    for src in chain:
        print(f"[data] trying {src}...")
        if src == "deriv":
            bars = fetch_deriv("1h", bars_count)
            need = 700
        elif src == "twelvedata":
            bars = fetch_twelvedata("1h", bars_count)
            need = 700
        else:
            bars = fetch_ohlc_yahoo("1h", "60d")
            need = 500
        got = len(bars) if bars else 0
        print(f"[data] {src}: {got} bars (need {need})")
        if bars and got >= need:
            print(f"[data] using {src}")
            return bars, src
        bars = []
    return [], None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=5000)
    ap.add_argument("--window", type=int, default=600)
    ap.add_argument("--grade", choices=["A", "B"], default=None)
    ap.add_argument("--source",
                    choices=["deriv", "yahoo", "twelvedata", "auto"],
                    default="auto")
    ap.add_argument("--csv", default=None,
                    help="save trades to CSV (path)")
    args = ap.parse_args()

    print(f"=== Backtest · agent v{STRATEGY_V} ===")
    print(f"Source: {args.source} · bars: {args.bars} · window: {args.window}")
    if args.grade:
        print(f"Grade filter: {args.grade} only")
    print()

    # Fetch data — fallback chain for 'auto'
    bars, used_src = load_bars(args.source, args.bars)
    if not bars:
        print("[error] no data from any source in chain")
        sys.exit(1)

    # Drop final partial bar
    if len(bars) > 1:
        bars = bars[:-1]

    if len(bars) < args.window + 100:
        print(f"[error] insufficient data: {len(bars)} bars "
              f"(need {args.window + 100}). Try --bars 1000 --window 400.")
        sys.exit(1)

    first = datetime.datetime.fromtimestamp(bars[0]["t"], tz=UTC)
    last = datetime.datetime.fromtimestamp(bars[-1]["t"], tz=UTC)
    print(f"Loaded {len(bars)} H1 bars from {used_src} · "
          f"{first.date()} → {last.date()}")
    print(f"Running backtest (window={args.window})...")
    print()

    trades = run_backtest(bars, args.window, args.grade)
    stats = compute_stats(trades)

    print("=== RESULT ===")
    print(f"Total trades: {stats['total']}")
    print(f"  Longs: {stats['longs']}  Shorts: {stats['shorts']}")
    print(f"  Wins: {stats['wins']}  Losses: {stats['losses']}  "
          f"BE: {stats['be']}  Expired: {stats['expired']}")
    print(f"  Win rate: {stats['win_rate']:.1f}%")
    print(f"  Total pips: {stats['total_pips']:+.1f}")
    print(f"  Avg pips/trade: {stats['avg_pips']:+.1f}")
    print(f"  Avg win: {stats['avg_win']:+.1f}  "
          f"Avg loss: {stats['avg_loss']:+.1f}")
    print(f"  Profit factor: {stats['pf']:.2f}")
    print(f"  Max drawdown: {stats['max_dd']:.1f} pips")

    if not trades:
        print()
        print("⚠️  ZERO trades in window.")
        print("    Possible reasons:")
        print("    - MIN_RR=2.0 + hard gates too strict for H1 MSS")
        print("    - window too short (try --window 400)")
        print("    - HTF POI tap rare at H1 entry"
              " (expected: live uses M5 for tighter taps)")
        sys.exit(0)

    # Grade breakdown
    a_trades = [t for t in trades if t["grade"] == "A"]
    b_trades = [t for t in trades if t["grade"] == "B"]
    print()
    print("=== GRADE BREAKDOWN ===")
    print(f"  A: {len(a_trades)} trades · "
          f"{sum(t['pips'] for t in a_trades):+.1f} pips")
    print(f"  B: {len(b_trades)} trades · "
          f"{sum(t['pips'] for t in b_trades):+.1f} pips")

    # Recent sample
    print()
    print("=== Last 8 trades ===")
    for t in trades[-8:]:
        ts = datetime.datetime.fromtimestamp(t["entry_ts"], tz=UTC)
        print(f"  {ts.strftime('%Y-%m-%d %H:%M')}  {t['side']:5s} "
              f"@ {t['entry']:.2f} → {t['exit']:.2f} "
              f"({t['pips']:+.1f}p) [{t['result']:12s}] [{t['grade']}]")

    # CSV export
    if args.csv:
        os.makedirs(os.path.dirname(args.csv) or ".", exist_ok=True)
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0].keys()))
            w.writeheader()
            for t in trades:
                w.writerow(t)
        print(f"\nCSV saved → {args.csv}")


if __name__ == "__main__":
    main()
