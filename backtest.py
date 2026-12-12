#!/usr/bin/env python3
"""
backtest.py — Bar-by-bar backtester for agent.py SMC logic.
Conservative same-bar SL/TP handling + spread/slippage cost model.
"""

import argparse
from agent import (
    PIP,
    KIND_HOLD_HOURS,
    atr_last,
    bucketed,
    build_smc_sig,
    build_poi_list,
    detect_bos,
    fetch_ohlc_yahoo,
    find_liquidity,
    find_smc_setups,
    find_swings,
    grade_smc,
    premium_discount,
    update_trail,
)


def run_backtest(m5_bars, spread_cost=0.30, slippage_cost=0.10):
    total_cost = spread_cost + slippage_cost
    h1_bars = bucketed(m5_bars, 1)
    h4_bars = bucketed(m5_bars, 4)

    open_trade = None
    trades = []

    for i in range(120, len(m5_bars)):
        cur = m5_bars[i]
        spot = cur["c"]
        m5_slice = m5_bars[max(0, i - 250) : i + 1]
        h1_slice = [b for b in h1_bars if b["t"] <= cur["t"]][-300:]
        h4_slice = [b for b in h4_bars if b["t"] <= cur["t"]][-200:]

        if len(h1_slice) < 30 or len(h4_slice) < 20:
            continue

        # Manage open trade
        if open_trade is not None:
            update_trail(open_trade, spot, m5_slice)
            side = open_trade["side"]
            sl = open_trade["sl"]
            tp = open_trade["tp2"]
            entry = open_trade["entry"]
            bars_held = i - open_trade["entry_idx"]
            max_bars = int(KIND_HOLD_HOURS.get(open_trade["kind"], 8) * 12)

            hit_sl = (cur["l"] <= sl) if side == "LONG" else (cur["h"] >= sl)
            hit_tp = (cur["h"] >= tp) if side == "LONG" else (cur["l"] <= tp)

            exit_price = None
            outcome = None

            # Conservative: if both SL and TP touched in same bar, assume SL first
            if hit_sl and hit_tp:
                exit_price = sl
                outcome = "TRAIL_STOP_AMBIG" if open_trade.get("trail_active") else "LOSS_AMBIG"
            elif hit_sl:
                exit_price = sl
                outcome = "TRAIL_STOP" if open_trade.get("trail_active") else "LOSS"
            elif hit_tp:
                exit_price = tp
                outcome = "WIN"
            elif bars_held >= max_bars:
                exit_price = spot
                outcome = "EXPIRED"

            if outcome is not None:
                raw_move = (exit_price - entry) if side == "LONG" else (entry - exit_price)
                net_move = raw_move - total_cost
                pips = net_move / PIP
                r_mult = net_move / max(open_trade["risk"], 1e-6)
                trades.append({
                    "side": side,
                    "kind": open_trade["kind"],
                    "outcome": outcome,
                    "pips": round(pips, 1),
                    "r": round(r_mult, 2),
                    "bars_held": bars_held,
                })
                open_trade = None
            continue

        # Look for new entry
        h4_pois = build_poi_list(h4_slice, "H4")
        h1_pois = build_poi_list(h1_slice, "H1")
        h4_liq = find_liquidity(h4_slice, lb=3)
        h1_liq = find_liquidity(h1_slice, lb=3)
        m5_liq = find_liquidity(m5_slice, lb=2)

        h4_swings = find_swings(h4_slice, lb=3)
        h1_swings = find_swings(h1_slice, lb=3)
        h4_range = (
            (min(s[1] for s in h4_swings[-20:]), max(s[1] for s in h4_swings[-20:]))
            if len(h4_swings) >= 5
            else (spot - 50.0, spot + 50.0)
        )
        h1_range = (
            (min(s[1] for s in h1_swings[-20:]), max(s[1] for s in h1_swings[-20:]))
            if len(h1_swings) >= 5
            else (spot - 30.0, spot + 30.0)
        )

        h4_atr = atr_last([b["h"] for b in h4_slice], [b["l"] for b in h4_slice], [b["c"] for b in h4_slice], 14)
        h1_atr = atr_last([b["h"] for b in h1_slice], [b["l"] for b in h1_slice], [b["c"] for b in h1_slice], 14)
        m5_atr = atr_last([b["h"] for b in m5_slice], [b["l"] for b in m5_slice], [b["c"] for b in m5_slice], 14)

        setups = find_smc_setups(
            h4_pois, h1_pois, None, m5_slice, spot, h4_atr, h1_atr, h4_liq, h1_liq, h4_range, h1_range
        )
        if not setups:
            bos = detect_bos(m5_slice, lb=2, lookback=12)
            if bos:
                if bos["type"] == "bull":
                    tp = next((l[1] for l in m5_liq["buy_side"] if l[1] > spot + 1.5 * m5_atr), spot + 2.5 * m5_atr)
                    setups.append({
                        "side": "LONG",
                        "kind": "breakout",
                        "why": f"M5 BOS above {bos['level']:.2f}",
                        "sl": spot - max(40 * PIP, 1.0 * m5_atr),
                        "tp": tp,
                        "pois": [],
                        "zone": premium_discount(spot, h4_range[0], h4_range[1]),
                    })
                else:
                    tp = next((l[1] for l in m5_liq["sell_side"] if l[1] < spot - 1.5 * m5_atr), spot - 2.5 * m5_atr)
                    setups.append({
                        "side": "SHORT",
                        "kind": "breakout",
                        "why": f"M5 BOS below {bos['level']:.2f}",
                        "sl": spot + max(40 * PIP, 1.0 * m5_atr),
                        "tp": tp,
                        "pois": [],
                        "zone": premium_discount(spot, h4_range[0], h4_range[1]),
                    })

        valid_sigs = []
        for s in setups:
            sig = build_smc_sig(s, spot, h4_atr if s["kind"] == "smc" else m5_atr, "BT")
            if not sig:
                continue
            g, sc, _ = grade_smc(sig)
            if g in ("A", "B"):
                sig["score"] = sc
                sig["entry_idx"] = i
                valid_sigs.append(sig)

        if valid_sigs:
            valid_sigs.sort(key=lambda x: x["score"], reverse=True)
            open_trade = valid_sigs[0]

    return trades


def summarize(trades):
    if not trades:
        print("No trades generated in backtest window.")
        return

    wins = [t for t in trades if t["outcome"] == "WIN"]
    losses = [t for t in trades if "LOSS" in t["outcome"] or "TRAIL_STOP" in t["outcome"]]
    gross_profit = sum(t["pips"] for t in trades if t["pips"] > 0)
    gross_loss = abs(sum(t["pips"] for t in trades if t["pips"] < 0))
    net_pips = sum(t["pips"] for t in trades)
    avg_r = sum(t["r"] for t in trades) / len(trades)
    pf = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")

    # Max drawdown in R
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    for t in trades:
        cum_r += t["r"]
        if cum_r > peak_r:
            peak_r = cum_r
        dd = peak_r - cum_r
        if dd > max_dd_r:
            max_dd_r = dd

    decided = len(wins) + len(losses)
    win_rate = (len(wins) / decided * 100.0) if decided > 0 else 0.0

    print(f"Total trades : {len(trades)}")
    print(f"Wins / Losses: {len(wins)} / {len(losses)} (Win rate: {win_rate:.1f}%)")
    print(f"Net pips     : {net_pips:+.1f}")
    print(f"Profit factor: {pf:.2f}")
    print(f"Expectancy   : {avg_r:+.2f}R per trade")
    print(f"Max drawdown : {max_dd_r:.2f}R")


def main():
    parser = argparse.ArgumentParser(description="Backtest SMC bot on 5m bars")
    parser.add_argument("--symbol", default="GC=F", help="Yahoo symbol (default: GC=F)")
    parser.add_argument("--range", dest="rng", default="30d", help="Yahoo range (default: 30d)")
    parser.add_argument("--spread", type=float, default=0.30, help="Spread cost in price units")
    parser.add_argument("--slippage", type=float, default=0.10, help="Slippage cost in price units")
    args = parser.parse_args()

    bars = fetch_ohlc_yahoo("5m", args.rng, symbol=args.symbol, max_bars=5000)
    print(f"Loaded {len(bars)} bars for {args.symbol} ({args.rng})")
    trades = run_backtest(bars, spread_cost=args.spread, slippage_cost=args.slippage)
    summarize(trades)


if __name__ == "__main__":
    main()
