#!/usr/bin/env python3
"""
agent.py — Clean SMC Engine Skeleton (HTF POI + LTF MSS/BOS + ERL)
Note: Tune parameters with backtest.py before live/paper deployment.
"""

import os
import json
import datetime
import requests
from collections import defaultdict

try:
    import websocket as ws_client
    HAS_WS = True
except ImportError:
    HAS_WS = False

UTC = datetime.timezone.utc
PKT = datetime.timezone(datetime.timedelta(hours=5))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}

# Gold contract pip definition: set according to your broker/feed spec
# (e.g., 0.10 = $0.10 per pip on XAU/USD; 1.0 = $1.00 move)
PIP = 0.10
STATE_FILE = "signal_state.json"

# SMC parameters
SWING_LB = 2
OB_LOOKBACK = 80
OB_MIN_DISP_ATR = 0.5
FVG_LOOKBACK = 80
POI_TOL_ATR = 0.25
MSS_LOOKBACK = 20
LIQ_LOOKBACK = 80

MIN_SL_PIPS = 40
MAX_SL_PIPS = 250
MIN_RR = 2.0

TRAIL_TRIGGER_PIPS = 50
TRAIL_M5_BARS = 5
TRAIL_BE_BUFFER_MULT = 0.20

KIND_HOLD_HOURS = {"smc": 12, "breakout": 6}
MAX_OPEN_SIGNALS = 1
HEARTBEAT_HOURS = 1
H1_STALE_MIN = 120

_DERIV_CACHE = {}
_DERIV_SYMBOL = "frxXAUUSD"
_DERIV_GRAN = {"5m": 300, "15m": 900, "1h": 3600}
_NEAR_MISSES = []


def _miss(side, stage, code, reason):
    _NEAR_MISSES.append({"side": side, "stage": stage, "code": code, "reason": reason})


def is_market_open(dt=None):
    dt = dt or datetime.datetime.now(UTC)
    wd = dt.weekday()
    hour = dt.hour + dt.minute / 60.0
    if wd == 5:
        return False
    if wd == 6:
        return hour >= 22.0
    if wd == 4:
        return hour < 21.0
    return True


def fetch_deriv(interval_name, count=500, retries=2):
    ck = (interval_name, count)
    if ck in _DERIV_CACHE:
        return _DERIV_CACHE[ck]
    if not HAS_WS:
        return []
    gran = _DERIV_GRAN.get(interval_name)
    if not gran:
        return []

    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())

    for _ in range(max(1, retries)):
        try:
            ws = ws_client.create_connection(url, timeout=8)
            ws.send(json.dumps({
                "ticks_history": _DERIV_SYMBOL,
                "adjust_start_time": 1,
                "count": min(count, 5000),
                "end": end,
                "granularity": gran,
                "style": "candles",
            }))
            rows = []
            for _ in range(10):
                data = json.loads(ws.recv())
                if "candles" in data:
                    rows = [{
                        "t": int(c["epoch"]),
                        "o": float(c["open"]),
                        "h": float(c["high"]),
                        "l": float(c["low"]),
                        "c": float(c["close"]),
                    } for c in data["candles"]]
                    break
                if "error" in data:
                    break
            ws.close()
            if rows:
                _DERIV_CACHE[ck] = rows
                return rows
        except Exception:
            continue

    _DERIV_CACHE[ck] = []
    return []


def fetch_deriv_tick(retries=1):
    if not HAS_WS:
        return None
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())

    for _ in range(max(1, retries)):
        try:
            ws = ws_client.create_connection(url, timeout=8)
            ws.send(json.dumps({
                "ticks_history": _DERIV_SYMBOL,
                "style": "ticks",
                "count": 1,
                "end": end,
            }))
            for _ in range(5):
                data = json.loads(ws.recv())
                prices = (data.get("history") or {}).get("prices") or []
                if prices:
                    ws.close()
                    return float(prices[-1])
                if "error" in data:
                    break
            ws.close()
        except Exception:
            continue
    return None


def fetch_ohlc_yahoo(interval, rng, symbol="GC=F", max_bars=500):
    end = int(datetime.datetime.now(UTC).timestamp())
    secs = {
        "1d": 86400, "5d": 432000, "10d": 864000,
        "30d": 2592000, "60d": 5184000, "3mo": 7776000,
    }
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    try:
        r = requests.get(
            url,
            headers=UA,
            timeout=20,
            params={
                "interval": interval,
                "period1": end - secs.get(rng, 2592000),
                "period2": end,
            },
        )
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        ts = res.get("timestamp") or []
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        o = q.get("open") or []
        h = q.get("high") or []
        l = q.get("low") or []
        c = q.get("close") or []
        out = []
        for i in range(len(ts)):
            if i >= len(c):
                break
            if None in (o[i], h[i], l[i], c[i]):
                continue
            out.append({
                "t": int(ts[i]),
                "o": float(o[i]),
                "h": float(h[i]),
                "l": float(l[i]),
                "c": float(c[i]),
            })
        return out[-max_bars:] if max_bars else out
    except Exception:
        return []


def closed_only(rows, tf_hours):
    if not rows:
        return rows
    now_ts = datetime.datetime.now(UTC).timestamp()
    tf_sec = tf_hours * 3600.0
    return [r for r in rows if (r["t"] + tf_sec) <= now_ts]


def bucketed(h1_rows, hours):
    if not h1_rows:
        return []
    sec = hours * 3600
    buckets = defaultdict(list)
    for b in h1_rows:
        b_start = (b["t"] // sec) * sec
        buckets[b_start].append(b)
    out = []
    for ts in sorted(buckets.keys()):
        grp = buckets[ts]
        out.append({
            "t": ts,
            "o": grp[0]["o"],
            "h": max(x["h"] for x in grp),
            "l": min(x["l"] for x in grp),
            "c": grp[-1]["c"],
        })
    return out


def derive_core_tfs():
    raw = fetch_deriv("1h", 2500)
    if raw and len(raw) >= 500:
        raw_c = closed_only(raw, 1.0)[-1500:]
        return raw_c[-500:], bucketed(raw_c, 4), bucketed(raw_c, 24), f"Deriv 1h ({len(raw_c)})"
    raw = fetch_ohlc_yahoo("1h", "60d", symbol="GC=F", max_bars=1500)
    if raw and len(raw) >= 200:
        raw_c = closed_only(raw, 1.0)[-1500:]
        return raw_c[-500:], bucketed(raw_c, 4), bucketed(raw_c, 24), "Yahoo GC=F 1h"
    return [], [], [], None


def derive_tf(name, min_bars):
    hours = {"5m": 5 / 60, "15m": 0.25, "30m": 0.5}[name]
    raw = fetch_deriv(name, 500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"Deriv {name}"
    raw = fetch_ohlc_yahoo(name, "30d", symbol="GC=F", max_bars=500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"Yahoo GC=F {name}"
    return [], None


def get_live_quote(fallback_close=None):
    p = fetch_deriv_tick(retries=1)
    if p and p > 0:
        return float(p), "Deriv tick"
    for sym in ("XAUUSD=X", "GC=F"):
        bars = fetch_ohlc_yahoo("1m", "1d", symbol=sym, max_bars=1)
        if bars:
            return float(bars[-1]["c"]), f"Yahoo {sym}"
    if fallback_close is not None:
        return float(fallback_close), "Fallback close"
    return None, None


def atr_last(hs, ls, cs, n=14):
    if len(cs) < 2:
        return 1.0
    trs = []
    for i in range(1, len(cs)):
        tr = max(
            hs[i] - ls[i],
            abs(hs[i] - cs[i - 1]),
            abs(ls[i] - cs[i - 1]),
        )
        trs.append(tr)
    use = trs[-n:] if len(trs) >= n else trs
    return sum(use) / len(use) if use else 1.0


def find_swings(bars, lb=SWING_LB):
    out = []
    if not bars or len(bars) < (2 * lb + 1):
        return out
    for i in range(lb, len(bars) - lb):
        h = bars[i]["h"]
        l = bars[i]["l"]
        is_h = all(bars[i - k]["h"] < h for k in range(1, lb + 1)) and all(
            bars[i + k]["h"] <= h for k in range(1, lb + 1)
        )
        is_l = all(bars[i - k]["l"] > l for k in range(1, lb + 1)) and all(
            bars[i + k]["l"] >= l for k in range(1, lb + 1)
        )
        if is_h:
            out.append((i, h, "H"))
        if is_l:
            out.append((i, l, "L"))
    return out


def find_order_blocks(bars, lookback=OB_LOOKBACK, min_disp_atr=OB_MIN_DISP_ATR):
    if not bars or len(bars) < 10:
        return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    start_idx = max(1, len(bars) - lookback)
    obs = []

    for i in range(start_idx, len(bars) - 2):
        b = bars[i]
        is_down = b["c"] < b["o"]
        is_up = b["c"] > b["o"]
        fwd = bars[i + 1 : min(len(bars), i + 4)]
        if not fwd:
            continue

        if is_down:
            max_h = max(x["h"] for x in fwd)
            disp = (max_h - b["h"]) / max(atr, 1e-6)
            if disp >= min_disp_atr and max_h > b["h"]:
                top = max(b["o"], b["c"])
                bottom = min(b["o"], b["c"], b["l"])
                obs.append({
                    "type": "bull",
                    "top": top,
                    "bottom": bottom,
                    "idx": i,
                    "t": b["t"],
                    "kind": "OB",
                    "touches": 0,
                    "invalidated": False,
                })
        elif is_up:
            min_l = min(x["l"] for x in fwd)
            disp = (b["l"] - min_l) / max(atr, 1e-6)
            if disp >= min_disp_atr and min_l < b["l"]:
                top = max(b["o"], b["c"], b["h"])
                bottom = min(b["o"], b["c"])
                obs.append({
                    "type": "bear",
                    "top": top,
                    "bottom": bottom,
                    "idx": i,
                    "t": b["t"],
                    "kind": "OB",
                    "touches": 0,
                    "invalidated": False,
                })

    for ob in obs:
        for lb in bars[ob["idx"] + 2 :]:
            tapped = (lb["l"] <= ob["top"]) and (lb["h"] >= ob["bottom"])
            if tapped:
                ob["touches"] += 1
            if ob["type"] == "bull" and lb["c"] < ob["bottom"]:
                ob["invalidated"] = True
            elif ob["type"] == "bear" and lb["c"] > ob["top"]:
                ob["invalidated"] = True

    return obs


def find_fvgs(bars, lookback=FVG_LOOKBACK):
    if not bars or len(bars) < 5:
        return []
    start_idx = max(1, len(bars) - lookback)
    fvgs = []
    for i in range(start_idx, len(bars) - 1):
        c1 = bars[i - 1]
        c2 = bars[i]
        c3 = bars[i + 1]
        if c1["h"] < c3["l"]:
            fvgs.append({
                "type": "bull",
                "top": c3["l"],
                "bottom": c1["h"],
                "idx": i,
                "t": c2["t"],
                "kind": "FVG",
                "touches": 0,
                "invalidated": False,
            })
        elif c1["l"] > c3["h"]:
            fvgs.append({
                "type": "bear",
                "top": c1["l"],
                "bottom": c3["h"],
                "idx": i,
                "t": c2["t"],
                "kind": "FVG",
                "touches": 0,
                "invalidated": False,
            })

    for fvg in fvgs:
        for lb in bars[fvg["idx"] + 2 :]:
            tapped = (lb["l"] <= fvg["top"]) and (lb["h"] >= fvg["bottom"])
            if tapped:
                fvg["touches"] += 1
            if fvg["type"] == "bull" and lb["c"] < fvg["bottom"]:
                fvg["invalidated"] = True
            elif fvg["type"] == "bear" and lb["c"] > fvg["top"]:
                fvg["invalidated"] = True

    return fvgs


def build_poi_list(bars, tf_label):
    obs = find_order_blocks(bars)
    fvgs = find_fvgs(bars)
    out = []
    for p in (obs + fvgs):
        if p["invalidated"]:
            continue
        out.append({**p, "tf": tf_label})
    return out


def find_liquidity(bars, lb=2, lookback=LIQ_LOOKBACK):
    if not bars or len(bars) < (2 * lb + 2):
        return {"buy_side": [], "sell_side": []}
    price = bars[-1]["c"]
    swings = find_swings(bars, lb=lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    buy_side = sorted([s for s in recent if s[2] == "H" and s[1] > price], key=lambda s: s[1])
    sell_side = sorted([s for s in recent if s[2] == "L" and s[1] < price], key=lambda s: s[1], reverse=True)
    return {"buy_side": buy_side, "sell_side": sell_side}


def detect_mss(bars, lb=SWING_LB, lookback=MSS_LOOKBACK):
    if not bars or len(bars) < (2 * lb + 3):
        return None
    swings = find_swings(bars, lb=lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]
    close = bars[-1]["c"]
    if highs and close > highs[-1][1]:
        return {"type": "bull", "level": highs[-1][1], "idx": highs[-1][0]}
    if lows and close < lows[-1][1]:
        return {"type": "bear", "level": lows[-1][1], "idx": lows[-1][0]}
    return None


def detect_bos(bars, lb=2, lookback=12):
    if not bars or len(bars) < (2 * lb + 4):
        return None
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr <= 0:
        return None
    swings = find_swings(bars, lb=lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]

    start_scan = max(1, len(bars) - 4)
    if highs:
        latest_h = max(highs, key=lambda s: s[0])
        for i in range(start_scan, len(bars)):
            if bars[i]["c"] > latest_h[1]:
                dist_atr = (bars[i]["c"] - latest_h[1]) / atr
                if 0.05 <= dist_atr <= 2.5:
                    return {"type": "bull", "level": latest_h[1], "dist_atr": dist_atr}

    if lows:
        latest_l = max(lows, key=lambda s: s[0])
        for i in range(start_scan, len(bars)):
            if bars[i]["c"] < latest_l[1]:
                dist_atr = (latest_l[1] - bars[i]["c"]) / atr
                if 0.05 <= dist_atr <= 2.5:
                    return {"type": "bear", "level": latest_l[1], "dist_atr": dist_atr}

    return None


def premium_discount(price, low_val, high_val):
    if high_val <= low_val:
        return "equilibrium"
    pct = (price - low_val) / (high_val - low_val)
    if pct > 0.6:
        return "premium"
    if pct < 0.4:
        return "discount"
    return "equilibrium"


def price_near_poi(price, poi, atr):
    tol = POI_TOL_ATR * max(atr, 0.5)
    return (poi["bottom"] - tol) <= price <= (poi["top"] + tol)


def find_smc_setups(h4_pois, h1_pois, m15, m5, spot, h4_atr, h1_atr, h4_liq, h1_liq, h4_range, h1_range):
    out = []
    if not m5:
        return out
    m5_mss = detect_mss(m5, lb=SWING_LB, lookback=MSS_LOOKBACK)
    if not m5_mss:
        return out

    zone_h4 = premium_discount(spot, h4_range[0], h4_range[1])
    all_pois = h4_pois + h1_pois

    if m5_mss["type"] == "bull":
        if zone_h4 == "premium":
            _miss("LONG", "SMC", "premium_zone", f"spot in H4 premium ({zone_h4})")
            return out
        bull_pois = [
            p for p in all_pois
            if p["type"] == "bull" and price_near_poi(spot, p, h4_atr if p["tf"] == "H4" else h1_atr)
        ]
        if not bull_pois:
            return out
        poi_low = min(p["bottom"] for p in bull_pois)
        sl = poi_low - 0.25 * h4_atr
        tp = None
        for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
            if liq[1] > spot + 1.5 * h4_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot + 2.5 * h4_atr
        out.append({
            "side": "LONG",
            "kind": "smc",
            "why": f"HTF bull POI ({len(bull_pois)}) + M5 bull MSS @ {m5_mss['level']:.2f}",
            "sl": sl,
            "tp": tp,
            "pois": bull_pois,
            "zone": zone_h4,
        })

    elif m5_mss["type"] == "bear":
        if zone_h4 == "discount":
            _miss("SHORT", "SMC", "discount_zone", f"spot in H4 discount ({zone_h4})")
            return out
        bear_pois = [
            p for p in all_pois
            if p["type"] == "bear" and price_near_poi(spot, p, h4_atr if p["tf"] == "H4" else h1_atr)
        ]
        if not bear_pois:
            return out
        poi_high = max(p["top"] for p in bear_pois)
        sl = poi_high + 0.25 * h4_atr
        tp = None
        for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
            if liq[1] < spot - 1.5 * h4_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot - 2.5 * h4_atr
        out.append({
            "side": "SHORT",
            "kind": "smc",
            "why": f"HTF bear POI ({len(bear_pois)}) + M5 bear MSS @ {m5_mss['level']:.2f}",
            "sl": sl,
            "tp": tp,
            "pois": bear_pois,
            "zone": zone_h4,
        })

    return out


def build_smc_sig(setup, spot, atr_val, tf_label):
    side = setup["side"]
    entry = float(spot)
    sl = float(setup["sl"])
    tp = float(setup["tp"])

    if side == "LONG" and not (sl < entry < tp):
        return None
    if side == "SHORT" and not (tp < entry < sl):
        return None

    risk = abs(entry - sl)
    sl_pips = risk / PIP
    if sl_pips < MIN_SL_PIPS or sl_pips > MAX_SL_PIPS:
        return None

    reward = abs(tp - entry)
    rr = reward / risk if risk > 0 else 0.0
    if rr < MIN_RR:
        return None

    poi_list = setup.get("pois") or []
    pois_summary = ", ".join(f"{p['kind']}/{p['tf']}" for p in poi_list[:4]) or "BOS"

    return {
        "side": side,
        "kind": setup["kind"],
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "tp2": round(tp, 2),
        "risk": risk,
        "rr": round(rr, 2),
        "poi_count": len(poi_list),
        "pois_summary": pois_summary,
        "zone": setup.get("zone", "equilibrium"),
        "why": setup["why"],
        "atr_used": round(atr_val, 2),
        "tf": tf_label,
        "hold": f"{KIND_HOLD_HOURS.get(setup['kind'], 8)}h",
    }


def grade_smc(sig):
    score = 50
    notes = []
    if sig.get("poi_count", 0) >= 2:
        score += 15
        notes.append(f"{sig['poi_count']} POI confluence")
    if sig.get("rr", 0) >= 2.5:
        score += 10
        notes.append(f"RR {sig['rr']:.1f}")
    if (sig["side"] == "LONG" and sig.get("zone") == "discount") or (
        sig["side"] == "SHORT" and sig.get("zone") == "premium"
    ):
        score += 10
        notes.append(f"favorable {sig.get('zone')} zone")

    if score >= 80:
        return "A", score, notes
    if score >= 65:
        return "B", score, notes
    return "C", score, notes


def update_trail(sig, price, m5_bars):
    if not m5_bars or len(m5_bars) < TRAIL_M5_BARS:
        return
    entry = sig["entry"]
    sl = sig["sl"]
    risk = sig["risk"]
    side = sig["side"]
    profit_pips = ((price - entry) if side == "LONG" else (entry - price)) / PIP
    if profit_pips < TRAIL_TRIGGER_PIPS:
        return

    recent = m5_bars[-TRAIL_M5_BARS:]
    if side == "LONG":
        be_floor = entry + TRAIL_BE_BUFFER_MULT * risk
        swing_low = min(b["l"] for b in recent)
        candidate = max(be_floor, swing_low)
        if candidate > sl and candidate < price:
            sig["sl"] = round(candidate, 2)
            sig["trail_active"] = True
    else:
        be_ceiling = entry - TRAIL_BE_BUFFER_MULT * risk
        swing_high = max(b["h"] for b in recent)
        candidate = min(be_ceiling, swing_high)
        if candidate < sl and candidate > price:
 
