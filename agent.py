#!/usr/bin/env python3
"""
agent.py v15.1.0 — SMC Engine (HTF POI + LTF MSS + RANGE MODE) — HARDENED

WHAT CHANGED (v15.0 → v15.1):
  - FIX P0-3a: MIN SL floor — reject noise-level stops (< 0.5×ATR)
  - FIX P0-3b: MAX RR cap — cap unreachable TPs at 3.0R
  - TUNE: TRAIL_TRIGGER_PIPS 50→100, TRAIL_BE_CUSHION 0.20→0.30
  - FEAT: Stats snapshot included in every signal notification
  - FEAT: Range mode — ADX < 17 → M15 POI + M15 MSS fallback
  - FEAT: "smc_range" kind, 12h hold

PHILOSOPHY:
  Price moves IRL→ERL and ERL→IRL.
  HTF defines WHERE (POI). LTF defines WHEN (MSS/BOS).
  In range (ADX<17): step down to M15 POI + M15 MSS.
"""

import os, json, datetime, requests
from collections import defaultdict

try:
    import websocket as ws_client
    HAS_WS = True
except ImportError:
    HAS_WS = False
    print("[deriv] websocket-client not installed — pip install websocket-client")

UTC = datetime.timezone.utc
PKT = datetime.timezone(datetime.timedelta(hours=5))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
PIP = 0.10
STATE_FILE = "signal_state.json"
HEARTBEAT_HOURS = 1
NEAR_MISS_HOURS = 0.5
NEWS_BUFFER_MIN = 30
DXY_CONFLICT_PCT = 0.4
GAP_MAX_USD = 8.0
GAP_ATR_MULT = 2.0
M15_BAR_SECONDS = 900
M5_BAR_SECONDS = 300
ATR_MIN = 2.0
ATR_MAX = 60.0
H1_STALE_MIN = 90
FRI_CLOSE_UTC = 21.0
SUN_OPEN_UTC = 22.0
MAX_OPEN_SIGNALS = 1
POST_LOSS_COOLDOWN_MIN = 30
MAX_CONSEC_LOSSES = 3
CIRCUIT_BREAKER_HOURS = 2
ABORT_DEDUP_MIN = 60
KIND_HOLD_HOURS = {"smc": 24, "breakout": 6, "smc_range": 12}
MAX_HOURS_OPEN = 24
COOLDOWN_HOURS = 1

# ===== SMC constants =====
SWING_LB = 2
OB_LOOKBACK = 80
OB_MIN_DISP_ATR = 0.5
FVG_LOOKBACK = 80
POI_TOL_ATR = 0.25
MSS_LOOKBACK = 20
LIQ_LOOKBACK = 80
POI_MIN_AGE_BARS = 3

MAX_SL_PIPS = 250
MIN_RR = 2.0
MAX_RR_CAP = 3.0
TRAIL_TRIGGER_PIPS = 100
TRAIL_M5_BARS = 10
TRAIL_BE_CUSHION = 0.30

STRATEGY_V = "15.1.0"

ADX_CHOP = 17.0
RSI_EXTREME_HIGH = 82.0
RSI_EXTREME_LOW = 18.0
D1_VETO_THRESHOLD = 0.5

_DERIV_GRAN = {"5m": 300, "15m": 900, "30m": 1800,
               "1h": 3600, "4h": 14400, "1d": 86400}
_DERIV_SYMBOL = "frxXAUUSD"
_DERIV_CACHE = {}
_NEAR_MISSES = []


# ==================== LABEL HELPERS ====================
def bias_word(v):
    if v is None: return "n/a"
    try: v = float(v)
    except (TypeError, ValueError): return "n/a"
    if v >= 0.75: return "BULLISH"
    if v >= 0.25: return "bullish"
    if v > -0.25: return "neutral"
    if v > -0.75: return "bearish"
    return "BEARISH"

def rsi_zone(v):
    if v is None: return "n/a"
    try: v = float(v)
    except (TypeError, ValueError): return "n/a"
    if v <= 18: return "extreme oversold"
    if v <= 30: return "oversold"
    if v < 45: return "weak, bearish lean"
    if v <= 55: return "neutral"
    if v <= 70: return "strong, bullish lean"
    if v < 82: return "overbought"
    return "extreme overbought"

def adx_zone(v):
    if v is None: return "n/a"
    try: v = float(v)
    except (TypeError, ValueError): return "n/a"
    if v < 18: return "chop, no trend"
    if v < 25: return "weak trend"
    if v < 40: return "trending"
    return "strong trend"


def dxy_label(v):
    if v is None: return "N/A"
    if v > 0.5: return f"{v:+.2f}% (USD STRONG → Gold bearish)"
    if v > 0.1: return f"{v:+.2f}% (USD firm → Gold mild bearish)"
    if v < -0.5: return f"{v:+.2f}% (USD WEAK → Gold bullish)"
    if v < -0.1: return f"{v:+.2f}% (USD soft → Gold mild bullish)"
    return f"{v:+.2f}% (USD flat)"

def volume_label(v):
    if v is None: return "N/A"
    if v < 0.3: return f"{v:.2f}x (DEAD)"
    if v < 0.5: return f"{v:.2f}x (VERY WEAK)"
    if v < 0.8: return f"{v:.2f}x (WEAK)"
    if v < 1.3: return f"{v:.2f}x (NORMAL)"
    if v < 2.0: return f"{v:.2f}x (STRONG)"
    return f"{v:.2f}x (VERY STRONG)"


# ==================== NEAR-MISS ====================
def _miss(side, finder, stage, reason):
    key = (side, finder, stage, str(reason)[:80])
    for nm in _NEAR_MISSES:
        if (nm["side"], nm["finder"], nm["stage"], nm["reason"][:80]) == key:
            nm["count"] = nm.get("count", 1) + 1
            return
    _NEAR_MISSES.append({
        "side": side, "finder": finder, "stage": stage,
        "reason": str(reason)[:200], "count": 1,
    })

def print_near_miss_summary():
    if not _NEAR_MISSES:
        print("📋 NEAR-MISS: none — clean pass")
        return
    print(f"\n📋 NEAR-MISS SUMMARY ({len(_NEAR_MISSES)} unique)")
    by_stage = defaultdict(list)
    for nm in _NEAR_MISSES:
        by_stage[nm["stage"]].append(nm)
    for stage, items in by_stage.items():
        print(f"  🚫 {stage} ({len(items)}):")
        for it in items[:3]:
            c = it.get("count", 1)
            r = it["reason"][:90]
            suffix = f" (×{c})" if c > 1 else ""
            print(f"     · {it['side']:5s} {it['finder']}: {r}{suffix}")
    print()

def format_near_miss_summary(max_per_stage=2, max_stages=5):
    if not _NEAR_MISSES: return ""
    by_stage = defaultdict(list)
    for nm in _NEAR_MISSES:
        by_stage[nm["stage"]].append(nm)
    lines = [f"📋 Near-Miss ({len(_NEAR_MISSES)} unique)"]
    for stage, items in list(by_stage.items())[:max_stages]:
        lines.append(f" 🚫 {stage} ({len(items)})")
        for it in items[:max_per_stage]:
            lines.append(f"   · {it['side']} {it['finder']}: {it['reason'][:70]}")
    return "\n".join(lines)


# ==================== DERIV / DATA ====================
def is_market_open(dt=None):
    dt = dt or datetime.datetime.now(UTC)
    wd = dt.weekday(); hour = dt.hour + dt.minute / 60.0
    if wd == 5: return False
    if wd == 6: return hour >= SUN_OPEN_UTC
    if wd == 4: return hour < FRI_CLOSE_UTC
    return True


def fetch_deriv(interval_name, count=500, retries=2):
    """Per-call retry. No global counter — one TF failing doesn't starve others."""
    if not HAS_WS:
        return []
    ck = (interval_name, count)
    if ck in _DERIV_CACHE:
        return _DERIV_CACHE[ck]
    gran = _DERIV_GRAN.get(interval_name)
    if not gran:
        return []
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    for attempt in range(retries):
        try:
            ws = ws_client.create_connection(url, timeout=8)
            ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                               "adjust_start_time": 1,
                               "count": min(count, 5000),
                               "end": end, "granularity": gran,
                               "style": "candles"}))
            rows = []
            for _ in range(10):
                data = json.loads(ws.recv())
                if "candles" in data:
                    rows = [{"t": int(c["epoch"]), "o": float(c["open"]),
                             "h": float(c["high"]), "l": float(c["low"]),
                             "c": float(c["close"])} for c in data["candles"]]
                    break
                if "error" in data:
                    print(f"[deriv:{interval_name}] {data['error'].get('message', '?')}")
                    break
            ws.close()
            if rows:
                _DERIV_CACHE[ck] = rows
                print(f"[deriv] {interval_name} · {len(rows)} bars")
                return rows
        except Exception as e:
            print(f"[deriv] {interval_name} attempt {attempt+1}/{retries} "
                  f"{type(e).__name__}")
    return []


def fetch_deriv_tick(retries=1):
    if not HAS_WS:
        return None
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    for attempt in range(retries):
        try:
            ws = ws_client.create_connection(url, timeout=8)
            ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                               "style": "ticks", "count": 1, "end": end}))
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
            pass
    return None


def fetch_ohlc_yahoo(interval, rng, symbol="GC=F"):
    end = int(datetime.datetime.now(UTC).timestamp())
    secs = {"1d":86400,"5d":432000,"10d":864000,"30d":2592000,
            "60d":5184000,"3mo":7776000}
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    try:
        r = requests.get(url, headers=UA, timeout=20, params={
            "interval": interval, "period1": end - secs.get(rng, 2592000),
            "period2": end})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        ts = res.get("timestamp") or []
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        o = q.get("open") or []; h = q.get("high") or []
        l = q.get("low") or []; c = q.get("close") or []
        out = []
        for i in range(len(ts)):
            if i >= len(c): break
            if None in (o[i], h[i], l[i], c[i]): continue
            out.append({"t": int(ts[i]), "o": float(o[i]), "h": float(h[i]),
                        "l": float(l[i]), "c": float(c[i])})
        return out
    except Exception:
        return []


def fetch_twelvedata(interval="1h", outputsize=500):
    key = os.environ.get("TWELVEDATA_KEY")
    if not key: return []
    try:
        r = requests.get("https://api.twelvedata.com/time_series",
            params={"symbol": "XAU/USD", "interval": interval,
                    "outputsize": outputsize, "apikey": key,
                    "timezone": "UTC", "order": "ASC"}, timeout=30)
        j = r.json()
    except Exception:
        return []
    if j.get("status") == "error" or "values" not in j: return []
    rows = []
    for v in j["values"]:
        try:
            ds = v["datetime"]
            fmt = "%Y-%m-%d %H:%M:%S" if " " in ds else "%Y-%m-%d"
            dt = datetime.datetime.strptime(ds, fmt).replace(tzinfo=UTC)
            rows.append({"t": int(dt.timestamp()),
                         "o": float(v["open"]), "h": float(v["high"]),
                         "l": float(v["low"]), "c": float(v["close"])})
        except Exception:
            continue
    return rows


def closed_only(rows, tf_hours):
    if not rows: return rows
    now_ts = datetime.datetime.now(UTC).timestamp()
    if now_ts - rows[-1]["t"] < tf_hours * 3600:
        return rows[:-1]
    return rows


def bucketed(rows, hours):
    sec = hours * 3600; b = {}
    for r in rows:
        k = r["t"] // sec
        if k not in b:
            b[k] = {"t": r["t"], "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"]}
        else:
            b[k]["h"] = max(b[k]["h"], r["h"])
            b[k]["l"] = min(b[k]["l"], r["l"])
            b[k]["c"] = r["c"]
    return [b[k] for k in sorted(b)]


def derive_core_tfs():
    raw = fetch_deriv("1h", 5000)
    if raw and len(raw) >= 2000:
        raw_c = closed_only(raw, 1.0)
        return (raw_c[-500:], bucketed(raw_c, 4), bucketed(raw_c, 24),
                f"Deriv 1h ({len(raw_c)})")
    raw = fetch_twelvedata("1h", 5000)
    if raw and len(raw) >= 4000:
        raw = closed_only(raw, 1.0)
        return raw[-500:], bucketed(raw, 4), bucketed(raw, 24), "TwelveData 1h"
    raw = fetch_ohlc_yahoo("1h", "60d")
    if raw and len(raw) >= 400:
        raw = closed_only(raw, 1.0)
        return raw[-500:], bucketed(raw, 4), bucketed(raw, 24), "Yahoo 1h"
    return [], [], [], None


def derive_tf(name, min_bars):
    """Generic TF deriver. name = '5m'|'15m'|'30m'. FIX P1-10: slice to last 500."""
    td_map = {"5m": "5min", "15m": "15min", "30m": "30min"}
    hours = {"5m": 5/60, "15m": 0.25, "30m": 0.5}[name]
    raw = fetch_deriv(name, 500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"Deriv {name}"
    raw = fetch_twelvedata(td_map[name], 500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"TwelveData {td_map[name]}"
    raw = fetch_ohlc_yahoo(name, "30d")
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"Yahoo {name}"
    return [], None


def get_live_quote():
    p = fetch_deriv_tick()
    if p: return p, "Deriv"
    if os.environ.get("TWELVEDATA_KEY"):
        try:
            r = requests.get("https://api.twelvedata.com/price",
                params={"symbol": "XAU/USD",
                        "apikey": os.environ["TWELVEDATA_KEY"]}, timeout=15)
            p = float(r.json().get("price", 0))
            if p > 0: return p, "TwelveData"
        except Exception:
            pass
    for name, url in [
        ("XAUUSD=X", "https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD=X?interval=1m&range=1d"),
        ("GC=F", "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1m&range=1d"),
    ]:
        try:
            r = requests.get(url, headers=UA, timeout=15)
            res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
            p = (res.get("meta") or {}).get("regularMarketPrice")
            if p: return float(p), name
        except Exception:
            continue
    return None, None


# ==================== INDICATORS ====================
def ema(vals, n):
    n = max(2, min(n, len(vals)))
    k = 2.0 / (n + 1); e = vals[0]; out = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k); out.append(e)
    return out

def rsi_last(vals, n=14):
    if len(vals) < n + 1: return 50.0
    seg = vals[-(n + 1):]; g = 0.0; l = 0.0
    for i in range(1, len(seg)):
        d = seg[i] - seg[i - 1]
        if d > 0: g += d
        else: l += -d
    if l == 0: return 100.0
    return 100 - 100 / (1 + g / l)

def atr_last(hs, ls, cs, n=14):
    if len(cs) < n + 1: return 0.0
    trs = []
    for i in range(len(cs) - n, len(cs)):
        trs.append(max(hs[i] - ls[i], abs(hs[i] - cs[i - 1]), abs(ls[i] - cs[i - 1])))
    return sum(trs) / len(trs)

def compute_adx(bars, period=14):
    if len(bars) < period * 2: return 0.0
    trs, pdm, mdm = [], [], []
    for i in range(1, len(bars)):
        h, l = bars[i]["h"], bars[i]["l"]
        ph, pl, pc = bars[i-1]["h"], bars[i-1]["l"], bars[i-1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up, dn = h - ph, pl - l
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)
    if len(trs) < period: return 0.0
    atr = sum(trs[:period]) / period
    ps = sum(pdm[:period]) / period
    ms = sum(mdm[:period]) / period
    dxs = []
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        ps = (ps * (period - 1) + pdm[i]) / period
        ms = (ms * (period - 1) + mdm[i]) / period
        if atr == 0: continue
        pdi = 100 * ps / atr; mdi = 100 * ms / atr
        tot = pdi + mdi
        if tot == 0: continue
        dxs.append(100 * abs(pdi - mdi) / tot)
    if not dxs: return 0.0
    if len(dxs) < period: return sum(dxs) / len(dxs)
    adx = sum(dxs[:period]) / period
    for i in range(period, len(dxs)):
        adx = (adx * (period - 1) + dxs[i]) / period
    return adx


# ==================== FILTERS ====================
def fetch_news_events():
    """FIX P1-8: fail-closed. Returns None on failure, [] on legit empty."""
    try:
        r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                         headers=UA, timeout=10)
        if r.status_code != 200:
            print(f"[news] feed returned {r.status_code}")
            return None
        events = r.json()
    except Exception as e:
        print(f"[news] feed fail: {type(e).__name__}")
        return None
    out = []
    for e in events:
        try:
            if (e.get("country") or "").upper() not in ("USD", "US"): continue
            if (e.get("impact") or "").lower() != "high": continue
            ds = (e.get("date") or "").strip()
            if not ds: continue
            dt = datetime.datetime.fromisoformat(ds.replace("Z", "+00:00"))
            if dt.tzinfo is None: dt = dt.replace(tzinfo=UTC)
            out.append({"title": (e.get("title") or "?")[:40], "dt": dt})
        except Exception:
            continue
    return out


def check_news_blackout(now, events, buffer_min=NEWS_BUFFER_MIN):
    if events is None:
        return False, {"title": "feed down"}
    for e in events:
        if abs((now - e["dt"]).total_seconds()) < buffer_min * 60:
            mins = int((e["dt"] - now).total_seconds() / 60)
            return False, {"title": e["title"], "in_min": mins}
    return True, None


def format_news(news_ok, news_event, news_events, now):
    if not news_ok:
        ne = news_event or {}
        title = ne.get("title", "?")
        if "in_min" not in ne:
            return f"🚫 FAIL-CLOSED — {title}"
        mins = ne.get("in_min", 0)
        if mins >= 0: return f"🚫 BLACKOUT — {title} in {mins}min"
        return f"🚫 BLACKOUT — {title} {abs(mins)}min ago"
    if not news_events:
        return "✅ clear (no high-impact USD)"
    up = [e for e in news_events if (e["dt"] - now).total_seconds() > 0]
    if up:
        ne = min(up, key=lambda e: e["dt"])
        mins = int((ne["dt"] - now).total_seconds() / 60)
        if mins < 120:
            return f"✅ clear (next: {ne['title']} in {mins}min)"
    return f"✅ clear ({len(up)} upcoming)"


def fetch_dxy_4h_change():
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB",
                        headers=UA, timeout=15,
                        params={"interval": "1h", "range": "5d"})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        c = [x for x in (q.get("close") or []) if x is not None and x > 0]
        if len(c) < 5: return None
        return round((c[-1] - c[-5]) / c[-5] * 100, 2)
    except Exception:
        return None


def fetch_gc_volume_ratio():
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/GC=F",
                        headers=UA, timeout=15,
                        params={"interval": "1h", "range": "5d"})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        raw = q.get("volume") or []
        v = [0 if x is None else x for x in raw]
        if len(v) < 22: return None
        closed = v[:-1]; last = closed[-1]
        avg = sum(closed[-21:-1]) / 20
        if avg <= 0: return None
        ratio = last / avg
        if ratio < 0.10 or ratio > 5.00: return None
        return round(ratio, 2)
    except Exception:
        return None


# ==================== TF STATE ====================
def state(rows, label):
    if not rows or len(rows) < 60: return None
    closes = [r["c"] for r in rows]
    highs = [r["h"] for r in rows]; lows = [r["l"] for r in rows]
    p = closes[-1]
    e20 = ema(closes, 20)[-1]; e50 = ema(closes, 50)[-1]; e200 = ema(closes, 200)[-1]
    rv = rsi_last(closes)
    a = atr_last(highs, lows, closes) or max(p * 0.0005, 0.01)
    score = 0
    score += 1 if p > e200 else -1
    score += 1 if e20 > e50 else -1
    score += 1 if p > e20 else -1
    return {"label": label, "price": p, "e20": e20, "e50": e50, "e200": e200,
            "rsi": rv, "atr": a, "bias": score / 3.0, "_bars": rows}


# ============================================================
# ================ SMC ENGINE (THE REAL BRAIN) ================
# ============================================================

def find_swings(bars, lb=SWING_LB):
    """Fractal swing points. lb bars on each side."""
    out = []
    if not bars or len(bars) < lb * 2 + 1: return out
    for i in range(lb, len(bars) - lb):
        h, l = bars[i]["h"], bars[i]["l"]
        is_h = (all(bars[i-k]["h"] <= h for k in range(1, lb+1)) and
                all(bars[i+k]["h"] <= h for k in range(1, lb+1)))
        is_l = (all(bars[i-k]["l"] >= l for k in range(1, lb+1)) and
                all(bars[i+k]["l"] >= l for k in range(1, lb+1)))
        if is_h: out.append((i, h, "H"))
        if is_l: out.append((i, l, "L"))
    return out


def find_order_blocks(bars, lookback=OB_LOOKBACK, min_disp_atr=OB_MIN_DISP_ATR):
    """FIX P0-1: mitigation → touches/invalidated (close-through only)."""
    if not bars or len(bars) < 20: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr <= 0: return []
    obs = []
    start = max(2, len(bars) - lookback)
    for i in range(start, len(bars) - 2):
        b = bars[i]
        is_down = b["c"] < b["o"]
        is_up   = b["c"] > b["o"]
        forward = bars[i+1:i+4]
        if not forward: continue
        max_high = max(f["h"] for f in forward)
        min_low  = min(f["l"] for f in forward)
        if is_down:
            disp = (max_high - b["h"]) / atr
            if disp >= min_disp_atr and max_high > b["h"]:
                obs.append({"type": "bull", "top": b["o"], "bottom": b["l"],
                            "idx": i, "t": b["t"], "disp": disp,
                            "touches": 0, "invalidated": False})
        if is_up:
            disp = (b["l"] - min_low) / atr
            if disp >= min_disp_atr and min_low < b["l"]:
                obs.append({"type": "bear", "top": b["h"], "bottom": b["o"],
                            "idx": i, "t": b["t"], "disp": disp,
                            "touches": 0, "invalidated": False})
    for ob in obs:
        for lb in bars[ob["idx"]+1:]:
            if ob["type"] == "bull":
                if lb["l"] <= ob["top"] and lb["h"] >= ob["bottom"]:
                    ob["touches"] += 1
                if lb["c"] < ob["bottom"]:
                    ob["invalidated"] = True
                    break
            else:
                if lb["h"] >= ob["bottom"] and lb["l"] <= ob["top"]:
                    ob["touches"] += 1
                if lb["c"] > ob["top"]:
                    ob["invalidated"] = True
                    break
    return obs


def find_fvgs(bars, lookback=FVG_LOOKBACK):
    """3-candle fair value gaps. Filled = later bar traded THROUGH the gap."""
    if not bars or len(bars) < 5: return []
    fvgs = []
    start = max(1, len(bars) - lookback)
    for i in range(start, len(bars) - 1):
        c1, c2, c3 = bars[i-1], bars[i], bars[i+1]
        if c1["h"] < c3["l"]:
            fvgs.append({"type": "bull", "top": c3["l"], "bottom": c1["h"],
                         "idx": i, "t": c2["t"], "filled": False})
        if c1["l"] > c3["h"]:
            fvgs.append({"type": "bear", "top": c1["l"], "bottom": c3["h"],
                         "idx": i, "t": c2["t"], "filled": False})
    for fvg in fvgs:
        for lb in bars[fvg["idx"]+2:]:
            if fvg["type"] == "bull" and lb["l"] <= fvg["bottom"]:
                fvg["filled"] = True; break
            if fvg["type"] == "bear" and lb["h"] >= fvg["top"]:
                fvg["filled"] = True; break
    return fvgs


def find_ifvgs(bars, fvgs):
    """Inverse FVGs: filled FVGs → role reversal."""
    out = []
    for f in fvgs:
        if not f["filled"]: continue
        if f["type"] == "bull":
            out.append({"type": "bear", "top": f["top"], "bottom": f["bottom"],
                        "idx": f["idx"], "t": f["t"], "kind": "IFVG"})
        else:
            out.append({"type": "bull", "top": f["top"], "bottom": f["bottom"],
                        "idx": f["idx"], "t": f["t"], "kind": "IFVG"})
    return out


def find_breakers(bars, obs):
    """FIX P1-7: zone stays same (top/bottom not swapped), role flips."""
    out = []
    for ob in obs:
        if not ob.get("invalidated"):
            continue
        if ob["type"] == "bear":
            out.append({"type": "bull", "top": ob["top"], "bottom": ob["bottom"],
                        "idx": ob["idx"], "t": ob["t"], "kind": "BB"})
        else:
            out.append({"type": "bear", "top": ob["top"], "bottom": ob["bottom"],
                        "idx": ob["idx"], "t": ob["t"], "kind": "BB"})
    return out


def find_rejection_blocks(bars, lookback=40):
    """Candle with wick > 2× body → rejection area (RB)."""
    if not bars or len(bars) < 5: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr <= 0: return []
    out = []
    start = max(1, len(bars) - lookback)
    for i in range(start, len(bars) - 1):
        b = bars[i]
        body = abs(b["c"] - b["o"])
        upper_wick = b["h"] - max(b["c"], b["o"])
        lower_wick = min(b["c"], b["o"]) - b["l"]
        if body < 0.1 * atr: continue
        if upper_wick > 2 * body:
            out.append({"type": "bear", "top": b["h"], "bottom": max(b["c"], b["o"]),
                        "idx": i, "t": b["t"], "kind": "RB"})
        if lower_wick > 2 * body:
            out.append({"type": "bull", "top": min(b["c"], b["o"]), "bottom": b["l"],
                        "idx": i, "t": b["t"], "kind": "RB"})
    return out


def build_poi_list(bars, tf_label):
    """FIX P0-1 & P1-7: use touches/invalidated consistently for ALL POI kinds."""
    if not bars or len(bars) < 25: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr <= 0: return []
    n = len(bars)
    obs  = find_order_blocks(bars, lookback=min(OB_LOOKBACK, n - 3))
    fvgs = find_fvgs(bars, lookback=min(FVG_LOOKBACK, n - 3))
    bbs  = find_breakers(bars, obs)
    ifvgs = find_ifvgs(bars, fvgs)
    rbs  = find_rejection_blocks(bars, lookback=min(40, n - 2))
    pois = []
    for ob in obs:
        pois.append({"kind": "OB", "type": ob["type"],
                     "top": ob["top"], "bottom": ob["bottom"],
                     "idx": ob["idx"], "t": ob["t"], "tf": tf_label,
                     "invalidated": ob["invalidated"],
                     "touches": ob.get("touches", 0), "atr": atr})
    for f in fvgs:
        pois.append({"kind": "FVG", "type": f["type"],
                     "top": f["top"], "bottom": f["bottom"],
                     "idx": f["idx"], "t": f["t"], "tf": tf_label,
                     "invalidated": f["filled"],
                     "touches": 0, "atr": atr})
    for b in bbs:
        pois.append({"kind": b["kind"], "type": b["type"],
                     "top": b["top"], "bottom": b["bottom"],
                     "idx": b["idx"], "t": b["t"], "tf": tf_label,
                     "invalidated": False, "touches": 0, "atr": atr})
    for ifg in ifvgs:
        pois.append({"kind": ifg["kind"], "type": ifg["type"],
                     "top": ifg["top"], "bottom": ifg["bottom"],
                     "idx": ifg["idx"], "t": ifg["t"], "tf": tf_label,
                     "invalidated": False, "touches": 0, "atr": atr})
    for rb in rbs:
        pois.append({"kind": rb["kind"], "type": rb["type"],
                     "top": rb["top"], "bottom": rb["bottom"],
                     "idx": rb["idx"], "t": rb["t"], "tf": tf_label,
                     "invalidated": False, "touches": 0, "atr": atr})
    return pois


def find_liquidity(bars, lb=3, lookback=LIQ_LOOKBACK):
    """ERL: swing highs (buy-side) above price, swing lows (sell-side) below price."""
    if not bars: return {"buy_side": [], "sell_side": [], "swings": []}
    swings = find_swings(bars, lb)
    price = bars[-1]["c"]
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    buy_side  = sorted([s for s in recent if s[2] == "H" and s[1] > price],
                     key=lambda s: s[1])
    sell_side = sorted([s for s in recent if s[2] == "L" and s[1] < price],
                     key=lambda s: s[1], reverse=True)
    return {"buy_side": buy_side[:5], "sell_side": sell_side[:5], "swings": recent}


def detect_mss(bars, lb=2, lookback=MSS_LOOKBACK):
    """Bullish MSS: last structure was down (high → low) and close > last swing high."""
    if not bars or len(bars) < lookback: return None
    swings = find_swings(bars, lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if len(recent) < 2: return None
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]
    if not highs or not lows: return None
    last_high = max(highs, key=lambda s: s[0])
    last_low = max(lows, key=lambda s: s[0])
    close = bars[-1]["c"]
    if last_high[0] > last_low[0]:
        if close > last_high[1]:
            return {"type": "bull", "level": last_high[1], "idx": last_high[0]}
    else:
        if close < last_low[1]:
            return {"type": "bear", "level": last_low[1], "idx": last_low[0]}
    return None


def detect_bos(bars, lb=3, lookback=10):
    """FIX P0-5: latest swing (not highest), use bars[i].c, no premature break."""
    if not bars or len(bars) < 10: return None
    swings = find_swings(bars, lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if not recent: return None
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr <= 0: return None
    if highs:
        last_h = max(highs, key=lambda s: s[0])
        for i in range(max(0, len(bars) - 4), len(bars)):
            if bars[i]["c"] > last_h[1]:
                dist_atr = (bars[i]["c"] - last_h[1]) / atr
                if 0.05 <= dist_atr <= 0.6:
                    return {"type": "bull", "level": last_h[1],
                            "idx": last_h[0], "dist_atr": dist_atr}
    if lows:
        last_l = max(lows, key=lambda s: s[0])
        for i in range(max(0, len(bars) - 4), len(bars)):
            if bars[i]["c"] < last_l[1]:
                dist_atr = (last_l[1] - bars[i]["c"]) / atr
                if 0.05 <= dist_atr <= 0.6:
                    return {"type": "bear", "level": last_l[1],
                            "idx": last_l[0], "dist_atr": dist_atr}
    return None


def price_taps_poi(price, pois, atr, tol_atr=POI_TOL_ATR):
    tol = atr * tol_atr
    tapped = []
    for p in pois:
        if p["bottom"] - tol <= price <= p["top"] + tol:
            tapped.append(p)
    return tapped


def premium_discount(price, lo, hi):
    if hi <= lo: return "equilibrium"
    pct = (price - lo) / (hi - lo)
    if pct > 0.6: return "premium"
    if pct < 0.4: return "discount"
    return "equilibrium"


def find_smc_setups(h4_pois, h1_pois, m15_pois, m15_bars, m5_bars, spot,
                    h4_atr, h1_atr, m15_atr, h4_liq, h1_liq, h4_range, h1_range,
                    adx_val):
    """v15.1: RANGE MODE — ADX < ADX_CHOP → M15 POI + M15 MSS fallback."""
    out = []
    m5_mss = detect_mss(m5_bars, lb=2, lookback=MSS_LOOKBACK)
    m15_mss = detect_mss(m15_bars, lb=2, lookback=MSS_LOOKBACK)

    tapped_h4 = price_taps_poi(spot, h4_pois, h4_atr)
    tapped_h1 = price_taps_poi(spot, h1_pois, h1_atr)
    tapped_all = tapped_h4 + tapped_h1

    bull_pois = [p for p in tapped_all
                 if p["type"] == "bull" and not p.get("invalidated", False)]
    bear_pois = [p for p in tapped_all
                 if p["type"] == "bear" and not p.get("invalidated", False)]

    bias_h4 = premium_discount(spot, h4_range[0], h4_range[1])
    bias_h1 = premium_discount(spot, h1_range[0], h1_range[1])

    # ===== PRIMARY: HTF POI + M5 MSS =====
    if bull_pois and m5_mss and m5_mss["type"] == "bull":
        if bias_h4 == "premium" and bias_h1 == "premium":
            _miss("LONG", "SMC", "premium_block", "both HTF in premium")
        else:
            poi_min = min(p["bottom"] for p in bull_pois)
            sl = poi_min - 0.3 * h4_atr
            tp = None
            for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
                if liq[1] > spot + 1.5 * h4_atr:
                    tp = liq[1]; break
            if tp is None:
                tp = spot + 3.0 * h4_atr
            out.append({
                "side": "LONG", "kind": "smc",
                "why": (f"SMC LONG: {len(bull_pois)}x HTF bull POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bull_pois[:3])}) "
                        f"+ M5 bull MSS @ {m5_mss['level']:.2f} · zone {bias_h4}"),
                "sl": sl, "tp": tp, "pois": bull_pois,
                "mss": m5_mss, "zone": bias_h4,
            })

    if bear_pois and m5_mss and m5_mss["type"] == "bear":
        if bias_h4 == "discount" and bias_h1 == "discount":
            _miss("SHORT", "SMC", "discount_block", "both HTF in discount")
        else:
            poi_max = max(p["top"] for p in bear_pois)
            sl = poi_max + 0.3 * h4_atr
            tp = None
            for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
                if liq[1] < spot - 1.5 * h4_atr:
                    tp = liq[1]; break
            if tp is None:
                tp = spot - 3.0 * h4_atr
            out.append({
                "side": "SHORT", "kind": "smc",
                "why": (f"SMC SHORT: {len(bear_pois)}x HTF bear POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bear_pois[:3])}) "
                        f"+ M5 bear MSS @ {m5_mss['level']:.2f} · zone {bias_h4}"),
                "sl": sl, "tp": tp, "pois": bear_pois,
                "mss": m5_mss, "zone": bias_h4,
            })

    # ===== RANGE MODE: ADX < ADX_CHOP → M15 POI + M15 MSS =====
    if not out and adx_val < ADX_CHOP and m15_pois and m15_bars:
        m15_swings = find_swings(m15_bars, 3)
        if len(m15_swings) >= 5:
            m15_lo = min(s[1] for s in m15_swings[-20:])
            m15_hi = max(s[1] for s in m15_swings[-20:])
            m15_zone = premium_discount(spot, m15_lo, m15_hi)
        else:
            m15_zone = "equilibrium"

        tapped_m15 = price_taps_poi(spot, m15_pois, m15_atr)
        bull_m15 = [p for p in tapped_m15
                    if p["type"] == "bull" and not p.get("invalidated", False)]
        bear_m15 = [p for p in tapped_m15
                    if p["type"] == "bear" and not p.get("invalidated", False)]

        print(f"[range] ADX {adx_val:.0f} < {ADX_CHOP} · "
              f"M15 POIs tapped={len(tapped_m15)} "
              f"(bull={len(bull_m15)} bear={len(bear_m15)}) · "
              f"M15 MSS={'yes' if m15_mss else 'no'} · zone={m15_zone}")

        if bull_m15 and m15_mss and m15_mss["type"] == "bull" and m15_zone != "premium":
            poi_min = min(p["bottom"] for p in bull_m15)
            sl = poi_min - 0.3 * m15_atr
            tp = None
            for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
                if liq[1] > spot + 1.0 * h4_atr:
                    tp = liq[1]; break
            if tp is None:
                tp = spot + 2.0 * h4_atr
            out.append({
                "side": "LONG", "kind": "smc_range",
                "why": (f"SMC-RANGE LONG: {len(bull_m15)}x M15 bull POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bull_m15[:3])}) "
                        f"+ M15 bull MSS @ {m15_mss['level']:.2f} · "
                        f"ADX {adx_val:.0f} · zone {m15_zone}"),
                "sl": sl, "tp": tp, "pois": bull_m15,
                "mss": m15_mss, "zone": m15_zone,
            })

        if bear_m15 and m15_mss and m15_mss["type"] == "bear" and m15_zone != "discount":
            poi_max = max(p["top"] for p in bear_m15)
            sl = poi_max + 0.3 * m15_atr
            tp = None
            for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
                if liq[1] < spot - 1.0 * h4_atr:
                    tp = liq[1]; break
            if tp is None:
                tp = spot - 2.0 * h4_atr
            out.append({
                "side": "SHORT", "kind": "smc_range",
                "why": (f"SMC-RANGE SHORT: {len(bear_m15)}x M15 bear POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bear_m15[:3])}) "
                        f"+ M15 bear MSS @ {m15_mss['level']:.2f} · "
                        f"ADX {adx_val:.0f} · zone {m15_zone}"),
                "sl": sl, "tp": tp, "pois": bear_m15,
                "mss": m15_mss, "zone": m15_zone,
            })

    if not out:
        if bull_pois:
            _miss("LONG", "SMC-EARLY", "waiting_mss",
                  f"HTF bull POI tapped ({len(bull_pois)}) — awaiting M5 MSS")
        if bear_pois:
            _miss("SHORT", "SMC-EARLY", "waiting_mss",
                  f"HTF bear POI tapped ({len(bear_pois)}) — awaiting M5 MSS")
        if m15_mss and not m5_mss:
            _miss(m15_mss["type"].upper(), "SMC-M15-MSS", "want_m5",
                  f"M15 {m15_mss['type']} MSS @ {m15_mss['level']:.2f} but no HTF POI tap")
    return out


def find_breakout_setup(m5_bars, spot, m5_atr, m5_liq):
    """Aggressive BOS breakout."""
    out = []
    bos = detect_bos(m5_bars, lb=3, lookback=10)
    if not bos: return out
    if bos["type"] == "bull":
        entry = spot
        sl = bos["level"] - 0.4 * m5_atr
        tp = None
        for liq in m5_liq["buy_side"]:
            if liq[1] > entry + 1.5 * m5_atr:
                tp = liq[1]; break
        if tp is None:
            tp = entry + 2.5 * m5_atr
        out.append({
            "side": "LONG", "kind": "breakout",
            "why": f"BOS: M5 broke swing high {bos['level']:.2f} (+{bos['dist_atr']:.2f}ATR)",
            "sl": sl, "tp": tp,
        })
    elif bos["type"] == "bear":
        entry = spot
        sl = bos["level"] + 0.4 * m5_atr
        tp = None
        for liq in m5_liq["sell_side"]:
            if liq[1] < entry - 1.5 * m5_atr:
                tp = liq[1]; break
        if tp is None:
            tp = entry - 2.5 * m5_atr
        out.append({
            "side": "SHORT", "kind": "breakout",
            "why": f"BOS: M5 broke swing low {bos['level']:.2f} (-{bos['dist_atr']:.2f}ATR)",
            "sl": sl, "tp": tp,
        })
    return out


def build_smc_sig(setup, spot, atr_val, tf_label):
    """v15.1: MIN SL filter (noise) + MAX RR cap (unreachable TP)."""
    side = setup["side"]; entry = spot
    sl = setup["sl"]; tp = setup["tp"]
    kind = setup.get("kind", "smc")

    risk = abs(entry - sl)
    if risk <= 0:
        return None

    # MAX SL — POI too far
    if risk > MAX_SL_PIPS * PIP:
        return None

    # MIN SL — reject noise-level stops
    min_sl_mult = {"smc": 0.5, "breakout": 0.15, "smc_range": 0.5}.get(kind, 0.3)
    if risk < min_sl_mult * atr_val:
        return None

    target_dist = abs(tp - entry)
    if target_dist <= 0:
        return None

    rr = target_dist / risk
    if rr < MIN_RR:
        return None

    # MAX RR — cap unreachable TP at 3.0R
    if rr > MAX_RR_CAP:
        adj = MAX_RR_CAP * risk
        tp = entry + adj * (1 if side == "LONG" else -1)
        rr = MAX_RR_CAP

    return {
        "kind": setup["kind"], "side": side,
        "entry": entry, "sl": sl, "sl_initial": sl,
        "tp1": tp, "tp2": tp,
        "risk": risk, "why": setup["why"],
        "tp_display": tp, "atr_used": atr_val,
        "tf": tf_label, "hold": KIND_HOLD_HOURS.get(setup["kind"], "2-8h"),
        "sl_pips": round(risk/PIP, 1), "rr": round(rr, 2),
        "strategy_v": STRATEGY_V,
        "zone": setup.get("zone"),
        "pois_summary": ", ".join(f"{p['kind']}/{p['tf']}" for p in setup.get("pois", [])[:3]),
        "poi_count": len(setup.get("pois", [])),
        "mss_level": setup.get("mss", {}).get("level") if setup.get("mss") else None,
    }


def grade_smc(sig, ctx):
    """FIX P1-6: baseline 50, hard gates, DXY/vol None = penalty."""
    notes = []
    side = sig["side"]

    if not ctx.get("news_ok", False):
        return "D", 0, ["❌ news blackout"]
    poi_count = sig.get("poi_count", 0)
    if poi_count < 1:
        return "D", 0, ["❌ no POI"]
    rr = sig.get("rr", 0)
    if rr < MIN_RR:
        return "D", 0, [f"❌ RR {rr:.1f} < {MIN_RR}"]

    score = 50
    zone = sig.get("zone")

    if poi_count >= 3:
        score += 15; notes.append(f"✅ {poi_count} POI confluence")
    elif poi_count == 2:
        score += 8; notes.append("✅ 2 POI confluence")

    if side == "LONG" and zone == "discount":
        score += 10; notes.append("✅ Discount zone (LONG)")
    elif side == "LONG" and zone == "premium":
        score -= 20; notes.append("⚠️ LONG in premium")
    elif side == "SHORT" and zone == "premium":
        score += 10; notes.append("✅ Premium zone (SHORT)")
    elif side == "SHORT" and zone == "discount":
        score -= 20; notes.append("⚠️ SHORT in discount")

    if rr >= 3.0:
        score += 10; notes.append(f"✅ RR {rr:.1f}")

    dxy = ctx.get("dxy_change_4h")
    if dxy is None:
        score -= 10; notes.append("⚠️ DXY unknown")
    elif side == "LONG" and dxy > DXY_CONFLICT_PCT:
        score -= 15; notes.append(f"⚠️ DXY +{dxy:.2f}% vs LONG")
    elif side == "SHORT" and dxy < -DXY_CONFLICT_PCT:
        score -= 15; notes.append(f"⚠️ DXY {dxy:.2f}% vs SHORT")

    vr = ctx.get("volume_ratio")
    if vr is None:
        score -= 10; notes.append("⚠️ Volume unknown")
    elif vr < 0.5:
        score -= 25; notes.append(f"⚠️ very weak vol {vr}x")

    grade = "A" if score >= 85 else "B" if score >= 65 else "C" if score >= 45 else "D"
    return grade, score, notes


def shadow_log(sig, notes, now):
    try:
        os.makedirs("signals", exist_ok=True)
        fn = f"signals/shadow_{now.strftime('%Y%m%d')}.log"
        line = (f"\n=== {now.isoformat()} ===\n"
                f"  {sig['side']} @ {sig['entry']:.2f} [{sig.get('grade','?')} "
                f"score={sig.get('score','?')}]\n"
                f"  SL {sig['sl']:.2f} · TP {sig['tp1']:.2f}\n"
                f"  Why: {sig['why']}\n"
                f"  Notes: {' | '.join(notes) if notes else 'none'}\n")
        with open(fn, "a") as f:
            f.write(line)
    except Exception as e:
        print(f"[shadow] {e}")


# ==================== STATE ====================
def load_state():
    st = {"open_signals": [], "history": [],
          "stats": {"total": 0, "wins": 0, "losses": 0, "expired": 0,
                    "breakeven": 0, "total_pips": 0},
          "last_heartbeat": None, "last_abort": None, "last_near_miss": None}
    if not os.path.exists(STATE_FILE): return st
    try: loaded = json.load(open(STATE_FILE))
    except Exception: return st
    st["open_signals"] = [s for s in loaded.get("open_signals", [])
                          if not str(s.get("id", "")).startswith("TEST-")]
    st["history"] = [s for s in loaded.get("history", [])
                     if not str(s.get("id", "")).startswith("TEST-")]
    for k in st["stats"]:
        try: st["stats"][k] = loaded.get("stats", {}).get(k, 0) or 0
        except Exception: st["stats"][k] = 0
    for k in ("last_heartbeat", "last_abort", "last_near_miss"):
        st[k] = loaded.get(k)
    return st


def save_state(st):
    """FIX P2: atomic write — power loss won't corrupt state."""
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=2, default=str)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[state] {e}")


def should_notify_abort(st, category, now):
    last = st.get("last_abort") or {}
    if last.get("key") == category:
        try:
            lt = datetime.datetime.fromisoformat(last["ts"])
            if lt.tzinfo is None: lt = lt.replace(tzinfo=UTC)
            if (now - lt).total_seconds() < ABORT_DEDUP_MIN * 60:
                return False
        except Exception:
            pass
    st["last_abort"] = {"key": category, "ts": now.isoformat()}
    return True


def compute_perf(st):
    hist = st.get("history") or []
    gp = gl = cum = peak = max_dd = 0.0
    for h in hist:
        pips = h.get("pips", 0) or 0
        if pips > 0: gp += pips
        elif pips < 0: gl += abs(pips)
        cum += pips
        if cum > peak: peak = cum
        max_dd = max(max_dd, peak - cum)
    pf = (gp / gl) if gl > 0 else (gp if gp > 0 else 0.0)
    rf = (cum / max_dd) if max_dd > 0 else 0.0
    return {"pf": pf, "rf": rf, "max_dd": max_dd, "net": cum}


def circuit_breaker(st, now):
    hist = st.get("history") or []
    if len(hist) < MAX_CONSEC_LOSSES: return None
    last_n = hist[-MAX_CONSEC_LOSSES:]
    if not all(h.get("result") == "LOSS" for h in last_n): return None
    try:
        ct = datetime.datetime.fromisoformat(last_n[-1]["closed_at"])
        if ct.tzinfo is None: ct = ct.replace(tzinfo=UTC)
        age_h = (now - ct).total_seconds() / 3600.0
        if age_h < CIRCUIT_BREAKER_HOURS:
            return f"circuit breaker ({age_h:.1f}h)"
    except Exception:
        pass
    return None


# ==================== OPEN TRADE MANAGER ====================
def check_open_signals(st, price, now, m5_bars=None, m15_bars=None):
    """FIX P0-4: trail BE floor = max(swing, entry + 0.3*risk)."""
    resolved, still = [], []
    for sig in st["open_signals"]:
        try:
            cr = datetime.datetime.fromisoformat(sig["created_at"])
            if cr.tzinfo is None: cr = cr.replace(tzinfo=UTC)
            created_ts = cr.timestamp()
        except Exception:
            still.append(sig); continue
        age = (now - cr).total_seconds() / 3600.0
        side = sig["side"]; entry = sig["entry"]; sl = sig["sl"]; tp = sig["tp2"]
        risk = sig["risk"]
        sl_init = sig.get("sl_initial", sl)
        max_h = sig.get("max_hours", MAX_HOURS_OPEN)
        expiry_ts = created_ts + max_h * 3600
        expired_now = now.timestamp() >= expiry_ts

        if m5_bars and len(m5_bars) >= TRAIL_M5_BARS:
            profit_pips = ((price - entry) if side == "LONG" else (entry - price)) / PIP
            if profit_pips >= TRAIL_TRIGGER_PIPS:
                recent = m5_bars[-TRAIL_M5_BARS:]
                risk_amt = abs(entry - sl_init)
                if side == "LONG":
                    floor = entry + TRAIL_BE_CUSHION * risk_amt
                    swing = min(b["l"] for b in recent)
                    new_sl = max(swing, floor)
                    if new_sl > sl and new_sl < price:
                        sig["sl"] = round(new_sl, 2); sl = sig["sl"]
                        sig["trail_active"] = True
                        print(f"[trail] {sig.get('id','?')} LONG SL→{sl:.2f} "
                              f"(BE+, +{profit_pips:.0f}p)")
                else:
                    floor = entry - TRAIL_BE_CUSHION * risk_amt
                    swing = max(b["h"] for b in recent)
                    new_sl = min(swing, floor)
                    if new_sl < sl and new_sl > price:
                        sig["sl"] = round(new_sl, 2); sl = sig["sl"]
                        sig["trail_active"] = True
                        print(f"[trail] {sig.get('id','?')} SHORT SL→{sl:.2f} "
                              f"(BE+, +{profit_pips:.0f}p)")

        hit = None; hit_exit = None
        bars_drive = m5_bars if m5_bars else m15_bars
        bar_secs = M5_BAR_SECONDS if m5_bars else M15_BAR_SECONDS
        if bars_drive:
            now_ts = now.timestamp()
            checked_ts = sig.get("checked_until_ts", int(created_ts))
            new_bars = [b for b in bars_drive
                        if b["t"] > checked_ts
                        and (b["t"] + bar_secs) < now_ts
                        and (b["t"] + bar_secs) <= expiry_ts]
            for bar in new_bars:
                if side == "LONG":
                    if bar["l"] <= sl:
                        hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"
                        hit_exit = sl; break
                    if bar["h"] >= tp:
                        hit = "TP"; hit_exit = tp; break
                else:
                    if bar["h"] >= sl:
                        hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"
                        hit_exit = sl; break
                    if bar["l"] <= tp:
                        hit = "TP"; hit_exit = tp; break
                sig["checked_until_ts"] = bar["t"] + bar_secs

        if hit is None:
            if side == "LONG":
                if price <= sl:
                    hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"; hit_exit = sl
                elif price >= tp:
                    hit = "TP"; hit_exit = tp
            else:
                if price >= sl:
                    hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"; hit_exit = sl
                elif price <= tp:
                    hit = "TP"; hit_exit = tp

        if hit == "TP":
            pips = abs(tp - entry) / PIP
            sig.update({"result": "WIN", "pips": round(pips, 1),
                        "exit_price": tp,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        elif hit == "TRAIL_STOP":
            rr = ((hit_exit - entry) if side == "LONG" else (entry - hit_exit)) / PIP
            pips = round(rr, 1)
            result = "WIN" if pips > 5 else ("BREAKEVEN" if pips > -5 else "LOSS")
            sig.update({"result": result, "pips": pips, "exit_price": hit_exit,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        elif hit == "SL":
            sig.update({"result": "LOSS", "pips": round(-risk/PIP, 1),
                        "exit_price": sl,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        elif expired_now:
            rr = ((price - entry) if side == "LONG" else (entry - price)) / PIP
            sig.update({"result": "EXPIRED", "pips": round(rr, 1),
                        "exit_price": price,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        else:
            still.append(sig)

    for sig in resolved:
        st["history"].append(sig)
        r = sig["result"]
        key = {"WIN":"wins","LOSS":"losses","EXPIRED":"expired","BREAKEVEN":"breakeven"}.get(r)
        if key: st["stats"][key] += 1
        st["stats"]["total"] += 1
        st["stats"]["total_pips"] = round(st["stats"]["total_pips"] + sig.get("pips", 0), 1)
    st["history"] = st["history"][-100:]
    return resolved, still


def filter_cooldown(cands, st):
    if len(st["open_signals"]) >= MAX_OPEN_SIGNALS:
        _miss("—", "FILTER", "open_cap",
              f"already {len(st['open_signals'])} open")
        return []
    out = []; seen = set()
    for sig in cands:
        k = (sig["side"], round(sig["entry"], 1))
        if k in seen:
            _miss(sig["side"], "DEDUP", "duplicate", f"same entry {sig['entry']:.1f}")
            continue
        seen.add(k); out.append(sig)
    if not out: return []
    def _sc(s): return s.get("score", 0) if "score" in s else 0
    out.sort(key=_sc, reverse=True)
    return out[:1]


# ==================== FORMAT ====================
def fmt_signal(sig, notes=None):
    pips = sig["risk"] / PIP
    arrow = "🟢 BUY" if sig["side"] == "LONG" else "🔴 SELL"
    grade = sig.get("grade", "?")
    badge = {"A": "🏆 A", "B": "⚠️ B", "C": "🟡 C", "D": "⚪ D"}.get(grade, grade)
    rr = sig.get("rr", 0)
    tp = sig.get("tp_display", sig["tp2"])
    bias_line = ""
    bs = sig.get("bias_snapshot")
    if bs:
        parts = []
        for k in ("m15", "h1", "h4", "d1"):
            v = bs.get(k)
            if v is not None:
                tf = {"m15": "M15", "h1": "H1", "h4": "H4", "d1": "D1"}[k]
                parts.append(f"{tf} {bias_word(v)} {v:+.2f}")
        if parts:
            bias_line = "\n Bias: " + " · ".join(parts)
    return (f"{arrow} @ {sig['entry']:.2f} [{badge} · {sig.get('score','?')}]\n"
            f" SL: {sig['sl']:.2f} ({pips:.0f}p) — beyond POI\n"
            f" TP: {tp:.2f} ({rr:.1f}R — next liquidity)\n"
            f" Trail: SL→M5 swing after +{TRAIL_TRIGGER_PIPS}p (BE floor +{int(TRAIL_BE_CUSHION*100)}%)\n"
            f" Why: {sig['why']}\n"
            f" POIs: {sig.get('pois_summary','—')}\n"
            f" ATR: {sig.get('atr_used',0):.2f} · Hold: {sig['hold']} · {sig['tf']}"
            f"{bias_line}"
            + (("\n " + "\n ".join(notes)) if notes else ""))


def fmt_prev(res):
    if not res: return ""
    lines = ["📈 RESULT(S)"]
    for s in res:
        ic = {"WIN":"🟢","LOSS":"🔴","BREAKEVEN":"🟡","EXPIRED":"⚪"}.get(s["result"],"⚪")
        arr = "BUY" if s["side"] == "LONG" else "SELL"
        lines.append(f" {ic} {s['result']} · {arr} {s['entry']:.2f} → "
                     f"{s['exit_price']:.2f} ({s['pips']:+.0f} pips) · {s['age_hours']}h")
    return "\n".join(lines)


def fmt_stats(st):
    s = st["stats"]
    if s["total"] == 0: return ""
    dec = s["wins"] + s["losses"]
    wr = (s["wins"] / dec * 100) if dec > 0 else 0
    perf = compute_perf(st)
    return (f"📊 STATS ({s['total']} trades)\n"
            f" W:{s['wins']} L:{s['losses']} BE:{s['breakeven']} Exp:{s['expired']} · "
            f"Win {wr:.0f}% · {s['total_pips']:+.0f} pips net\n"
            f" PF:{perf['pf']:.2f} · RF:{perf['rf']:.2f} · MaxDD:{perf['max_dd']:.0f} pips")


def _chunk(text, n=3900):
    while text:
        yield text[:n]
        text = text[n:]


def send_tg(text):
    """FIX P2-11: chunk to 3900 chars + log Telegram errors."""
    pairs = [("TG_TOKEN","TG_CHAT"), ("TELEGRAM_TOKEN","TELEGRAM_CHAT_ID"),
             ("TELEGRAM_TOKEN","TELEGRAM_CHAT"), ("TELEGRAM_BOT_TOKEN","TELEGRAM_CHAT_ID"),
             ("TELEGRAM_BOT_TOKEN","CHAT_ID"), ("BOT_TOKEN","CHAT_ID")]
    tk = ck = None
    for a, b in pairs:
        if os.environ.get(a) and os.environ.get(b):
            tk, ck = a, b; break
    try:
        os.makedirs("signals", exist_ok=True)
        fn = f"signals/{datetime.datetime.now(UTC).strftime('%Y%m%d')}.log"
        with open(fn, "a") as f:
            f.write(f"\n\n=== {datetime.datetime.now(UTC).isoformat()} ===\n{text}\n")
    except Exception:
        pass
    if not tk: return
    url = f"https://api.telegram.org/bot{os.environ[tk]}/sendMessage"
    for part in _chunk(text):
        try:
            r = requests.post(url, data={"chat_id": os.environ[ck],
                                          "text": part}, timeout=15)
            if r.status_code != 200:
                print(f"[tg] FAIL {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"[tg] {e}")


def build_heartbeat(st, spot, hh, h4s, dd, news_ok, news_event, news_events,
                    dxy, vol, now_pkt, adx_val, h4_pois, h1_pois,
                    h4_liq, h1_liq, h4_range, h1_range, live_src):
    has_open = len(st["open_signals"]) > 0
    lines = [f"{'🔓' if has_open else '⏸'} GOLD — {'Active' if has_open else 'No position'}",
             f"⏰ {now_pkt}",
             f"💰 Spot: {spot:.2f}", "",
             "📊 Market:",
             f" H1 ATR ${hh['atr']:.2f} · ADX {adx_val:.0f} ({adx_zone(adx_val)})"]
    bp = [f"H1 {bias_word(hh['bias'])} {hh['bias']:+.2f}",
          f"H4 {bias_word(h4s['bias'])} {h4s['bias']:+.2f}",
          f"D1 {bias_word(dd['bias'])} {dd['bias']:+.2f}"]
    lines.append(" Bias: " + " · ".join(bp))
    zone = premium_discount(spot, h4_range[0], h4_range[1])
    zone_emoji = {"premium": "🔴", "discount": "🟢", "equilibrium": "⚪"}.get(zone, "⚪")
    lines.append(f" Zone: {zone_emoji} {zone.upper()}  "
                 f"(range {h4_range[0]:.2f}-{h4_range[1]:.2f})")
    if adx_val < ADX_CHOP:
        lines.append(f" 🟡 RANGE MODE active (ADX {adx_val:.0f} < {ADX_CHOP}) — M15 fallback")
    near_pois = [p for p in (h4_pois + h1_pois)
                 if abs((p["top"]+p["bottom"])/2 - spot) < 2 * hh["atr"]]
    if near_pois:
        lines.append(f" POIs nearby: {len(near_pois)}")
        for p in near_pois[:3]:
            inv = " (invalidated)" if p.get("invalidated", False) else ""
            lines.append(f"  · {p['tf']} {p['kind']} {p['type'].upper()} "
                         f"{p['bottom']:.2f}-{p['top']:.2f}{inv}")
    if h1_liq["buy_side"]:
        lines.append(f" Liquidity above: {h1_liq['buy_side'][0][1]:.2f}")
    if h1_liq["sell_side"]:
        lines.append(f" Liquidity below: {h1_liq['sell_side'][0][1]:.2f}")
    lines.append("")
    lines.append("🔍 Filters:")
    lines.append(f" News: {format_news(news_ok, news_event, news_events, datetime.datetime.now(UTC))}")
    lines.append(f" DXY 4h: {dxy_label(dxy)}")
    lines.append(f" Volume: {volume_label(vol)}")
    if live_src:
        lines.append(f" Source: {live_src}")
    lines.append("")
    if st["open_signals"]:
        lines.append(f"🔓 OPEN ({len(st['open_signals'])})")
        for s in st["open_signals"]:
            arr = "🟢" if s["side"] == "LONG" else "🔴"
            pnl = (spot - s["entry"])/PIP if s["side"] == "LONG" else (s["entry"] - spot)/PIP
            tag = " · 📈 trailing" if s.get("trail_active") else ""
            risk_pips = s.get("risk", 0) / PIP
            lines.append(f" · {arr} {s['side']} @ {s['entry']:.2f} "
                         f"[{s.get('grade','?')}] · {risk_pips:.0f}p risk{tag}")
            lines.append(f"   SL {s['sl']:.2f} · TP {s['tp2']:.2f}")
            lines.append(f"   Now {spot:.2f} → {pnl:+.0f} pips")
    else:
        lines.append("🔓 OPEN: 0")
    stats = fmt_stats(st)
    if stats: lines.append(""); lines.append(stats)
    return "\n".join(lines)


# ==================== DIAGNOSTIC ====================
def print_diag(h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range,
               m5_bars, m15_bars, spot, h4_atr):
    print("───── SMC DIAGNOSTIC ─────")
    h4_act = len([p for p in h4_pois if not p.get("invalidated", False)])
    h1_act = len([p for p in h1_pois if not p.get("invalidated", False)])
    print(f"[pois] H4: {len(h4_pois)} total · {h4_act} active · "
          f"H1: {len(h1_pois)} total · {h1_act} active")
    taps = price_taps_poi(spot, h4_pois + h1_pois, h4_atr)
    if taps:
        print(f"[tap]  price INSIDE {len(taps)} POI(s):")
        for p in taps[:3]:
            print(f"       · {p['tf']} {p['kind']} {p['type'].upper()} "
                  f"{p['bottom']:.2f}-{p['top']:.2f}")
    else:
        nearest = None; nd = 1e9
        for p in h4_pois + h1_pois:
            mid = (p["top"]+p["bottom"])/2
            d = abs(spot - mid)
            if d < nd: nd = d; nearest = p
        if nearest:
            print(f"[tap]  NO tap · nearest POI {nearest['tf']} {nearest['kind']} "
                  f"{nearest['type'].upper()} {nearest['bottom']:.2f}-{nearest['top']:.2f} "
                  f"({nd:.2f} away)")
    m5_mss = detect_mss(m5_bars, lb=2) if m5_bars else None
    m15_mss = detect_mss(m15_bars, lb=2) if m15_bars else None
    print(f"[mss]  M5: {m5_mss['type']+' @'+str(round(m5_mss['level'],2)) if m5_mss else 'none'} · "
          f"M15: {m15_mss['type']+' @'+str(round(m15_mss['level'],2)) if m15_mss else 'none'}")
    bos = detect_bos(m5_bars, lb=3) if m5_bars else None
    if bos:
        print(f"[bos]  M5 {bos['type']} BOS: priced broken swing @ {bos['level']:.2f} "
              f"({bos['dist_atr']:.2f}ATR)")
    if h4_liq["buy_side"]:
        print(f"[erl]  H4 buy-side @ {h4_liq['buy_side'][0][1]:.2f}")
    if h4_liq["sell_side"]:
        print(f"[erl]  H4 sell-side @ {h4_liq['sell_side'][0][1]:.2f}")
    zone = premium_discount(spot, h4_range[0], h4_range[1])
    pct = (spot - h4_range[0]) / (h4_range[1] - h4_range[0]) * 100 if h4_range[1] > h4_range[0] else 50
    print(f"[zone] {zone.upper()} ({pct:.0f}% of H4 range "
          f"{h4_range[0]:.2f}-{h4_range[1]:.2f})")
    print("──────────────────────────")


# ==================== MAIN ====================
def main():
    _NEAR_MISSES.clear()
    print(f"=== agent.py v{STRATEGY_V} · SMC Engine (POI+MSS+ERL+RANGE) ===")
    now = datetime.datetime.now(UTC)
    now_pkt = now.astimezone(PKT).strftime("%Y-%m-%d %H:%M PKT")
    if not is_market_open(now):
        print("[skip] market closed"); return
    st = load_state()

    h1, h4, d1, core_src = derive_core_tfs()
    if not h1 or not h4 or not d1 or len(h1) < 100 or len(d1) < 10:
        if should_notify_abort(st, "core_fail", now):
            send_tg("🚨 GOLD ABORT\nCore TFs failed.")
        save_state(st); return
    last_ts = h1[-1]["t"] + 3600
    if (now.timestamp() - last_ts) / 60 > H1_STALE_MIN:
        print(f"[stale] H1 stale")
        save_state(st); return

    live_p, live_src = get_live_quote()
    if live_p is None:
        live_p = h1[-1]["c"]; live_src = f"{core_src}(close)"
    print(f"[live] {live_p:.2f} from {live_src}")

    m5, _ = derive_tf("5m", 80)
    m15, _ = derive_tf("15m", 60)
    print(f"[tfs] M5={len(m5) if m5 else 0} M15={len(m15) if m15 else 0} "
          f"H1={len(h1)} H4={len(h4)} D1={len(d1)}")

    hh = state(h1, "H1")
    h4s = state(h4, "H4")
    dd = state(d1, "D1")
    if not (hh and h4s and dd):
        if should_notify_abort(st, "state_fail", now):
            send_tg("🚨 GOLD ABORT\nState failed.")
        save_state(st); return
    spot = live_p
    adx_val = compute_adx(h1, 14)
    m5_atr = atr_last([b["h"] for b in m5], [b["l"] for b in m5], [b["c"] for b in m5], 14) if m5 else hh["atr"]
    h4_atr = atr_last([b["h"] for b in h4], [b["l"] for b in h4], [b["c"] for b in h4], 14)
    h1_atr = hh["atr"]
    m15_atr = atr_last([b["h"] for b in m15], [b["l"] for b in m15], [b["c"] for b in m15], 14) if m15 else h1_atr

    h4_pois = build_poi_list(h4, "H4")
    h1_pois = build_poi_list(h1, "H1")
    d1_pois = build_poi_list(d1, "D1") if d1 and len(d1) > 20 else []
    m15_pois = build_poi_list(m15, "M15") if m15 and len(m15) > 25 else []
    h4_liq = find_liquidity(h4, lb=3)
    h1_liq = find_liquidity(h1, lb=3)
    m5_liq = find_liquidity(m5, lb=2) if m5 else {"buy_side": [], "sell_side": []}
    h4_swings = find_swings(h4, lb=3)
    h1_swings = find_swings(h1, lb=3)
    h4_range = (min(s[1] for s in h4_swings[-20:]), max(s[1] for s in h4_swings[-20:])) if len(h4_swings) >= 5 else (spot-50, spot+50)
    h1_range = (min(s[1] for s in h1_swings[-20:]), max(s[1] for s in h1_swings[-20:])) if len(h1_swings) >= 5 else (spot-30, spot+30)

    print_diag(h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range,
               m5, m15, spot, h4_atr)

    news_events = fetch_news_events()
    if news_events is None:
        news_ok = False
        news_event = {"title": "feed down"}
        news_events = []
    else:
        news_ok, news_event = check_news_blackout(now, news_events)
    dxy_change = fetch_dxy_4h_change()
    volume_ratio = fetch_gc_volume_ratio()
    print(f"[filters] news={format_news(news_ok, news_event, news_events, now)} "
          f"vol={volume_label(volume_ratio)} dxy={dxy_label(dxy_change)}")

    resolved, still = check_open_signals(st, spot, now, m5_bars=m5, m15_bars=m15)
    st["open_signals"] = still
    for r in resolved:
        print(f"[result] {r['result']} {r['side']} @ {r['entry']:.2f} → "
              f"{r['exit_price']:.2f} ({r['pips']:+.0f} pips)")

    gate = circuit_breaker(st, now)
    cands = []
    if gate:
        print(f"[scan] blocked — {gate}")
        _miss("—", "ALL", "scan_blocked", gate)
    else:
        ctx = {"news_ok": news_ok, "dxy_change_4h": dxy_change,
               "volume_ratio": volume_ratio}
        smc_setups = find_smc_setups(
            h4_pois, h1_pois, m15_pois, m15, m5, spot,
            h4_atr, h1_atr, m15_atr, h4_liq, h1_liq, h4_range, h1_range,
            adx_val)
        print(f"[scan] SMC setups={len(smc_setups)} "
              f"(ADX {adx_val:.0f} {'< RANGE' if adx_val < ADX_CHOP else '≥ trend'})")
        for s in smc_setups:
            if s["kind"] == "smc":
                atr_use = h4_atr; tf_lbl = "H4/M5"
            elif s["kind"] == "smc_range":
                atr_use = m15_atr; tf_lbl = "M15"
            else:
                atr_use = m5_atr; tf_lbl = "M5"
            sig = build_smc_sig(s, spot, atr_use, tf_lbl)
            if sig is None:
                reason = "risk/RR out of bounds"
                rs = abs(spot - s["sl"])
                if rs <= 0:
                    reason = f"risk<=0 (SL {s['sl']:.2f})"
                elif rs > MAX_SL_PIPS * PIP:
                    reason = f"risk too wide (${rs:.2f})"
                elif rs < 0.5 * atr_use:
                    reason = f"noise SL (${rs:.2f} < 0.5×ATR ${atr_use:.2f})"
                else:
                    rr0 = abs(s["tp"] - spot) / rs if rs > 0 else 0
                    reason = f"RR {rr0:.2f} < {MIN_RR}"
                _miss(s["side"], s["kind"].upper(), "sig_reject", reason)
                continue
            g, sc, notes = grade_smc(sig, ctx)
            sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
            print(f"[grade] {s['side']} {sig['kind']}: {g} ({sc}) {notes}")
            if g in ("A", "B"):
                cands.append(sig)
            else:
                _miss(sig["side"], s["kind"].upper(), f"grade_{g}",
                      f"score {sc} — {' | '.join(notes)}")
                shadow_log(sig, notes, now)
        if not cands:
            bo_setups = find_breakout_setup(m5, spot, m5_atr, m5_liq)
            for s in bo_setups:
                sig = build_smc_sig(s, spot, m5_atr, "M5")
                if sig is None:
                    _miss(s["side"], "BOS", "sig_reject", "risk/RR out of bounds")
                    continue
                g, sc, notes = grade_smc(sig, ctx)
                sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
                print(f"[grade] BOS {s['side']}: {g} ({sc}) {notes}")
                if g in ("A", "B"):
                    cands.append(sig)
                else:
                    _miss(s["side"], "BOS", f"grade_{g}",
                          f"score {sc} — {' | '.join(notes)}")

    to_fire = filter_cooldown(cands, st) if cands else []
    if to_fire:
        for sig in to_fire:
            sig["bias_snapshot"] = {
                "h1": hh["bias"], "h4": h4s["bias"], "d1": dd["bias"],
            }
            sid = f"{sig['side'][0]}{now.strftime('%Y%m%d%H%M%S')}"
            st["open_signals"].append({
                **sig, "id": sid, "created_at": now.isoformat(),
                "max_hours": KIND_HOLD_HOURS.get(sig["kind"], 8),
                "checked_until_ts": int(now.timestamp()),
            })
            print(f"[fire] {sig['side']} {sig['kind']} @ {sig['entry']:.2f} "
                  f"SL {sig['sl']:.2f} TP {sig['tp2']:.2f}")
    save_state(st)

    sections = []
    if to_fire:
        head = f"🥇 GOLD — {now_pkt}\nSpot: {spot:.2f}"
        bodies = [f"{s['kind'].upper()} [{s.get('grade','?')}]\n"
                  f"{fmt_signal(s, s.get('filter_notes'))}" for s in to_fire]
        section = f"{head}\n\n" + "\n\n".join(bodies)
        stats_snapshot = fmt_stats(st)
        if stats_snapshot:
            section += f"\n\n{stats_snapshot}"
        sections.append(section)
    if resolved:
        sections.append(fmt_prev(resolved))

    print_near_miss_summary()

    last_hb = st.get("last_heartbeat")
    should_hb = True
    if last_hb:
        try:
            lt = datetime.datetime.fromisoformat(last_hb)
            if lt.tzinfo is None: lt = lt.replace(tzinfo=UTC)
            if (now - lt).total_seconds() < HEARTBEAT_HOURS * 3600:
                should_hb = False
        except Exception:
            pass
    nm_text = format_near_miss_summary()
    parts_to_send = []
    if sections:
        parts_to_send.extend(sections)
    if should_hb:
        parts_to_send.append(build_heartbeat(
            st, spot, hh, h4s, dd, news_ok, news_event, news_events,
            dxy_change, volume_ratio, now_pkt, adx_val,
            h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range, live_src))
        st["last_heartbeat"] = now.isoformat()
    elif nm_text:
        parts_to_send.append(nm_text)
    if not parts_to_send:
        print("[quiet] no events")
        save_state(st); return
    send_tg("\n\n".join(parts_to_send))
    save_state(st)
    print(f"→ sent")


if __name__ == "__main__":
    main()
