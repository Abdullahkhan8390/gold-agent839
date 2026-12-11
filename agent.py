#!/usr/bin/env python3
""" agent.py v13.0.0 — Journal + Data-Gap Fix + Shadow SL + Feed Drift

v13.0.0 CHANGES (over v12.9.3):
  - NEW: journal.py integration — every closed trade → journal/trades.csv
  - NEW: blocked / near-miss outcome tracking → journal/blocked.csv
  - NEW: weekly.py — Sunday performance report
  - FIX: Vol N/A on breakout → grade cap 59 (C = reject). Dec-8 -80p root cause.
  - FIX: Shadow SL (ATR-relative) logged on every trade for clamp A/B testing
  - FIX: Data source degradation alerts in heartbeat
  - NEW: Feed drift check at fire time (slippage proxy for paper mode)

All v12.9.3 logic preserved. Only behaviour change: vol-N/A breakouts now reject.
"""
import os, json, datetime, requests
from collections import defaultdict

try:
    from journal import log_trade as _j_log_trade
    from journal import register_blocked as _j_register_blocked
    from journal import resolve_pending as _j_resolve_pending
    HAS_JOURNAL = True
except ImportError:
    HAS_JOURNAL = False
    _j_log_trade = _j_register_blocked = _j_resolve_pending = None
    print("[journal](journal.py) not found — journaling disabled")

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
COOLDOWN_HOURS = 1
MAX_HOURS_OPEN = 24
MAX_SL_PIPS = 150
STATE_FILE = "signal_state.json"
HEARTBEAT_HOURS = 1
NEAR_MISS_HOURS = 0.5
NEWS_BUFFER_MIN = 30
DXY_CONFLICT_PCT = 0.4
VOLUME_WEAK_RATIO = 0.8
VOLUME_VERY_WEAK = 0.5
VOLUME_DEAD = 0.3
GAP_MAX_USD = 8.0
GAP_ATR_MULT = 2.0
M15_BAR_SECONDS = 900
D1_VETO_THRESHOLD = 0.5
ATR_MIN = 2.0
ATR_MAX = 60.0
VOLUME_VERY_WEAK_PENALTY = 50
FRI_CLOSE_UTC = 21.0
SUN_OPEN_UTC = 22.0
STRONG_SCALP_TP2_R = 1.2
H1_STALE_MIN = 90
VOL_RATIO_MIN = 0.10
VOL_RATIO_MAX = 5.00
MAX_OPEN_SIGNALS = 1
POST_LOSS_COOLDOWN_MIN = 30
MAX_CONSEC_LOSSES = 3
CIRCUIT_BREAKER_HOURS = 2
ABORT_DEDUP_MIN = 60
KIND_HOLD_HOURS = {"scalp": 4, "intraday": 24, "reversal": 8}
STRONG_VOL_RATIO = 1.3

# ---- v13 additions ----
VOL_NA_BREAKOUT_MAX_SCORE = int(os.environ.get("VOL_NA_BREAKOUT_MAX_SCORE", "59"))
SHADOW_SL_ATR_MULT        = float(os.environ.get("SHADOW_SL_ATR_MULT", "1.2"))
JOURNAL_ENABLED           = os.environ.get("JOURNAL_ENABLED", "1") == "1"

ADX_CHOP = 17.0
RSI_ENTRY_MAX_LONG  = 82.0
RSI_ENTRY_MIN_SHORT = 18.0
RSI_EXTREME_HIGH    = 82.0
RSI_EXTREME_LOW     = 18.0
MAX_SL_ATR_MULT  = 1.5
MAX_SL_PIPS_HARD = 300.0
SR_BREAK_MIN_ATR = 0.10
TREND_CONT_BARS  = 3
TREND_CONT_MIN_NET = 0.5

DIR_EMA_BUFFER_ATR = 0.10
CHASE_MAX_ATR = 0.70
STRUCT_LOOKBACK = 8
STRUCT_BUFFER_ATR = 0.50
STRUCT_MIN_ATR = 0.50
STRUCT_MAX_ATR = 2.50

BE_TRIGGER_PIPS      = 50.0
ENABLE_PRE_TP1_BE    = os.environ.get("ENABLE_PRE_TP1_BE", "0") == "1"
TRAIL_LOOKBACK       = 5
TRAIL_BUFFER_ATR     = 0.20
TRAIL_BUFFER_MAX_PIPS = 20.0
TRAIL_BUFFER_MIN_PIPS = 10.0

COMPRESSION_BARS = 20
COMPRESSION_MAX_ATR = 1.50
COMPRESSION_BREAK_MIN = 0.10
BASE_BARS = 15
BASE_MAX_ATR = 2.00
BASE_MAX_BODY_ATR = 0.50
BASE_BREAK_MIN = 0.10
TRENDLINE_LOOKBACK = 30
TRENDLINE_TOL_ATR = 0.30
TRENDLINE_MIN_TOUCHES = 3

M5_REGIME_LOOKBACK = 50
M5_PIVOT_LB = 3
M5_BREAK_AGE_MAX = 15
M5_MOM_MULT = 1.0
M5_PTS_THRESHOLD = 3

STRATEGY_V = "13.0.0"

_DERIV_GRAN = {"5m": 300, "15m": 900, "30m": 1800,
               "1h": 3600, "4h": 14400, "1d": 86400}
_DERIV_SYMBOL = "frxXAUUSD"
_DERIV_CACHE = {}
_DERIV_FAILED = False
_DERIV_ATTEMPT = 0
_DERIV_MAX_ATTEMPT = 2

_NEAR_MISSES = []

CFG = {
    "scalp":    {"sl_mult": 1.2, "min_pips": 30, "max_pips": 80,
                 "tp1_r": 1.0, "tp2_r": 2.0, "hold": "30m-4h"},
    "intraday": {"sl_mult": 0.6, "min_pips": 50, "max_pips": 120,
                 "tp1_r": 1.0, "tp2_r": 2.0, "hold": "4-24h"},
    "reversal": {"sl_mult": 0.5, "min_pips": 50, "max_pips": 130,
                 "tp1_r": 1.0, "tp2_r": 2.0, "hold": "1-6h"},
}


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


def vol_zone(v):
    if v is None: return "unknown"
    try: v = float(v)
    except (TypeError, ValueError): return "unknown"
    if v < VOLUME_DEAD: return "dead, no follow-through"
    if v < VOLUME_VERY_WEAK: return "very weak"
    if v < VOLUME_WEAK_RATIO: return "weak"
    if v < 1.3: return "normal"
    if v < 2.0: return "strong"
    return "explosive"


# ==================== NEAR-MISS ====================
def _miss(side, finder, stage, reason, price=None):
    key = (side, finder, stage, str(reason)[:80])
    for nm in _NEAR_MISSES:
        if (nm["side"], nm["finder"], nm["stage"], nm["reason"][:80]) == key:
            nm["count"] = nm.get("count", 1) + 1
            if price is not None and nm.get("price") is None:
                nm["price"] = price
            return
    _NEAR_MISSES.append({
        "side": side, "finder": finder,
        "stage": stage, "reason": str(reason)[:200], "count": 1,
        "price": price,
    })


def near_miss_is_relevant():
    if not _NEAR_MISSES: return False
    stages = set(nm["stage"] for nm in _NEAR_MISSES)
    return not stages.issubset({"scan_blocked"})


def _fmt_miss_reason(it):
    c = it.get("count", 1)
    r = it["reason"][:90]
    return f"{r} (×{c})" if c > 1 else r


def print_near_miss_summary():
    if not _NEAR_MISSES:
        print("📋 NEAR-MISS: none — clean pass")
        return
    print(f"\n📋 NEAR-MISS SUMMARY ({len(_NEAR_MISSES)} unique)")
    by_stage = defaultdict(list)
    for nm in _NEAR_MISSES:
        by_stage[nm["stage"]].append(nm)
    order = ["H4 gate", "rsi_cap", "atr", "structure_sl", "min_risk",
             "scan_blocked", "grade_C", "grade_D", "fade_continuation",
             "weak_vol", "sl_cap", "open_cap", "duplicate", "same_side_open",
             "side_locked", "picked_higher"]
    seen = set(order)
    for stage in order:
        if stage not in by_stage: continue
        items = by_stage[stage]
        print(f"  🚫 {stage} ({len(items)}):")
        for it in items[:3]:
            print(f"     · {it['side']:5s} {it['finder']}: {_fmt_miss_reason(it)}")
        if len(items) > 3:
            print(f"     · ... +{len(items)-3} more")
    for stage in by_stage:
        if stage in seen: continue
        items = by_stage[stage]
        print(f"  🚫 {stage} ({len(items)}):")
        for it in items[:3]:
            print(f"     · {it['side']:5s} {it['finder']}: {_fmt_miss_reason(it)}")
    print()


def format_near_miss_summary(max_per_stage=2, max_stages=5):
    if not _NEAR_MISSES:
        return ""
    by_stage = defaultdict(list)
    for nm in _NEAR_MISSES:
        by_stage[nm["stage"]].append(nm)
    order = ["H4 gate", "rsi_cap", "atr", "structure_sl", "min_risk",
             "scan_blocked", "grade_C", "grade_D", "fade_continuation",
             "weak_vol", "sl_cap", "open_cap", "duplicate", "same_side_open",
             "side_locked", "picked_higher"]
    lines = [f"📋 Near-Miss ({len(_NEAR_MISSES)} unique blocked)"]
    shown = 0
    for stage in order:
        if stage not in by_stage: continue
        if shown >= max_stages: break
        items = by_stage[stage]
        lines.append(f" 🚫 {stage} ({len(items)})")
        for it in items[:max_per_stage]:
            lines.append(f"   · {it['side']} {it['finder']}: {_fmt_miss_reason(it)[:80]}")
        if len(items) > max_per_stage:
            lines.append(f"   · ... +{len(items)-max_per_stage} more")
        shown += 1
    return "\n".join(lines)


# ==================== LABELS ====================
def dxy_label(v):
    if v is None: return "N/A"
    if v > 0.5: return f"{v:+.2f}% (USD STRONG → Gold bearish)"
    if v > 0.1: return f"{v:+.2f}% (USD firm → Gold mild bearish)"
    if v < -0.5: return f"{v:+.2f}% (USD WEAK → Gold bullish)"
    if v < -0.1: return f"{v:+.2f}% (USD soft → Gold mild bullish)"
    return f"{v:+.2f}% (USD flat)"


def volume_label(v):
    if v is None: return "N/A"
    if v < VOLUME_DEAD: return f"{v:.2f}x (DEAD → grade penalty)"
    if v < VOLUME_VERY_WEAK: return f"{v:.2f}x (VERY WEAK)"
    if v < VOLUME_WEAK_RATIO: return f"{v:.2f}x (WEAK)"
    if v < 1.3: return f"{v:.2f}x (NORMAL)"
    if v < 2.0: return f"{v:.2f}x (STRONG)"
    return f"{v:.2f}x (VERY STRONG)"


def format_news(news_ok, news_event, news_events, now):
    if not news_ok:
        ne = news_event or {}
        mins = ne.get("in_min", 0)
        title = ne.get("title", "?")
        if mins >= 0: return f"🚫 BLACKOUT — {title} in {mins}min"
        return f"🚫 BLACKOUT — {title} {abs(mins)}min ago"
    up = [e for e in news_events if (e["dt"] - now).total_seconds() > 0]
    if up:
        ne = min(up, key=lambda e: e["dt"])
        mins = int((ne["dt"] - now).total_seconds() / 60)
        if mins < 120:
            return f"✅ clear (next: {ne['title']} in {mins}min)"
    return "✅ clear (no high-impact USD)" if not news_events else f"✅ clear ({len(up)} upcoming)"


# ==================== MARKET HOURS ====================
def is_market_open(dt=None):
    dt = dt or datetime.datetime.now(UTC)
    wd = dt.weekday(); hour = dt.hour + dt.minute / 60.0
    if wd == 5: return False
    if wd == 6: return hour >= SUN_OPEN_UTC
    if wd == 4: return hour < FRI_CLOSE_UTC
    return True


# ==================== DERIV ====================
def fetch_deriv(interval_name, count=500):
    global _DERIV_FAILED, _DERIV_ATTEMPT
    if not HAS_WS: return []
    if _DERIV_ATTEMPT >= _DERIV_MAX_ATTEMPT: return []
    ck = (interval_name, count)
    if ck in _DERIV_CACHE: return _DERIV_CACHE[ck]
    gran = _DERIV_GRAN.get(interval_name)
    if not gran: return []
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    _DERIV_ATTEMPT += 1
    try:
        ws = ws_client.create_connection(url, timeout=8)
        ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                           "adjust_start_time": 1,
                           "count": min(count, 5000),
                           "end": end,
                           "granularity": gran,
                           "style": "candles"}))
        rows = []
        for _ in range(10):
            data = json.loads(ws.recv())
            if "candles" in data:
                rows = [{"t": int(c["epoch"]), "o": float(c["open"]),
                         "h": float(c["high"]), "l": float(c["low"]),
                         "c": float(c["close"])} for c in data["candles"]]
                _DERIV_FAILED = False
                break
            if "error" in data:
                print(f"[deriv:{interval_name}] {data['error'].get('message','?')}")
                break
        ws.close()
        _DERIV_CACHE[ck] = rows
        if rows:
            print(f"[deriv] {interval_name} · {len(rows)} bars")
        return rows
    except Exception as e:
        print(f"[deriv] attempt {_DERIV_ATTEMPT}/{_DERIV_MAX_ATTEMPT} "
              f"{type(e).__name__} — using fallback")
        _DERIV_FAILED = True
        return []


def fetch_deriv_tick():
    global _DERIV_FAILED, _DERIV_ATTEMPT
    if not HAS_WS: return None
    if _DERIV_ATTEMPT >= _DERIV_MAX_ATTEMPT: return None
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    _DERIV_ATTEMPT += 1
    try:
        ws = ws_client.create_connection(url, timeout=8)
        ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                           "style": "ticks", "count": 1, "end": end}))
        for _ in range(5):
            data = json.loads(ws.recv())
            prices = (data.get("history") or {}).get("prices") or []
            if prices:
                ws.close()
                _DERIV_FAILED = False
                return float(prices[-1])
            if "error" in data: break
        ws.close()
    except Exception:
        _DERIV_FAILED = True
    return None


# ==================== DATA FETCH ====================
def fetch(interval, rng, symbol="GC=F", use_periods=False, server="query1"):
    url = f"https://{server}.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"interval": interval}
    if use_periods:
        end = int(datetime.datetime.now(UTC).timestamp())
        secs = {"1d":86400,"5d":432000,"10d":864000,"30d":2592000,
                "60d":5184000,"3mo":7776000,"6mo":15552000,"1y":31536000,
                "2y":63072000,"5y":157680000,"730d":63072000}
        params["period1"] = end - secs.get(rng, 2592000); params["period2"] = end
    else:
        params["range"] = rng
    try:
        r = requests.get(url, params=params, headers=UA, timeout=20)
        r.raise_for_status(); return r.json()
    except Exception:
        return {}


def fetch_ohlc(interval, rng, symbol="GC=F", server="query1"):
    j = fetch(interval, rng, symbol, use_periods=True, server=server)
    res = (j.get("chart") or {}).get("result")
    if not res: return []
    res = res[0]; ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    o = q.get("open") or []; h = q.get("high") or []
    l = q.get("low") or [];  c = q.get("close") or []
    out = []
    for i in range(len(ts)):
        if i >= len(c): break
        if None in (o[i], h[i], l[i], c[i]): continue
        out.append({"t": int(ts[i]), "o": float(o[i]), "h": float(h[i]),
                    "l": float(l[i]), "c": float(c[i])})
    return out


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


# ==================== FILTERS ====================
def fetch_news_events():
    try:
        r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                         headers=UA, timeout=10)
        if r.status_code != 200: return []
        events = r.json()
    except Exception:
        return []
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
    for e in events:
        if abs((now - e["dt"]).total_seconds()) < buffer_min * 60:
            mins = int((e["dt"] - now).total_seconds() / 60)
            return False, {"title": e["title"], "in_min": mins}
    return True, None


def fetch_dxy_4h_change():
    try:
        j = fetch("1h", "5d", "DX-Y.NYB")
        res = (j.get("chart") or {}).get("result") or [{}]
        q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        c = [x for x in (q.get("close") or []) if x is not None and x > 0]
        if len(c) < 5: return None
        return round((c[-1] - c[-5]) / c[-5] * 100, 2)
    except Exception:
        return None


def fetch_gc_volume_ratio():
    try:
        j = fetch("1h", "5d", "GC=F")
        res = (j.get("chart") or {}).get("result") or [{}]
        q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
        raw = q.get("volume") or []
        v = [0 if x is None else x for x in raw]
        if len(v) < 22: return None
        closed = v[:-1]; last = closed[-1]
        avg = sum(closed[-21:-1]) / 20
        if avg <= 0: return None
        ratio = last / avg
        if ratio < VOL_RATIO_MIN or ratio > VOL_RATIO_MAX:
            print(f"[volume] ratio {ratio:.2f} out of range — None")
            return None
        return round(ratio, 2)
    except Exception:
        return None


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


# ==================== M5 REGIME ====================
def find_pivots(bars, lb_left=2, lb_right=2):
    pivots = []
    for i in range(lb_left, len(bars) - lb_right):
        h, l = bars[i]["h"], bars[i]["l"]
        if (all(bars[i-j]["h"] < h for j in range(1, lb_left+1)) and
            all(bars[i+j]["h"] < h for j in range(1, lb_right+1))):
            pivots.append((i, h, "H"))
        if (all(bars[i-j]["l"] > l for j in range(1, lb_left+1)) and
            all(bars[i+j]["l"] > l for j in range(1, lb_right+1))):
            pivots.append((i, l, "L"))
    return pivots


def detect_m5_regime(m5_bars, lookback=M5_REGIME_LOOKBACK):
    empty = {"state": "FLAT", "choch": None,
             "reason": "insufficient M5", "bull_pts": 0, "bear_pts": 0,
             "ema20": None, "ema50": None, "price": None}
    if not m5_bars or len(m5_bars) < 60:
        return empty
    closes = [b["c"] for b in m5_bars]
    highs  = [b["h"] for b in m5_bars]
    lows   = [b["l"] for b in m5_bars]
    price = closes[-1]
    e20 = ema(closes, 20)[-1]
    e50 = ema(closes, 50)[-1]
    atr5 = atr_last(highs, lows, closes, 14)
    bull_pts = 0; bear_pts = 0
    signals = []
    if price > e20: bull_pts += 1
    elif price < e20: bear_pts += 1
    if e20 > e50: bull_pts += 1
    elif e20 < e50: bear_pts += 1
    recent = m5_bars[-lookback:]
    pivots = find_pivots(recent, M5_PIVOT_LB, M5_PIVOT_LB)
    n = len(recent)
    if pivots:
        last_h = max((p for p in pivots if p[2] == "H"),
                     key=lambda p: p[0], default=None)
        last_l = max((p for p in pivots if p[2] == "L"),
                     key=lambda p: p[0], default=None)
        if last_h:
            h_idx, h_price, _ = last_h
            breach = next((j for j in range(h_idx + M5_PIVOT_LB + 1, n)
                           if recent[j]["c"] > h_price), None)
            if breach is not None:
                age = (n - 1) - breach
                if age <= M5_BREAK_AGE_MAX:
                    bull_pts += 2
                    signals.append(f"broke H {h_price:.2f} ({age}b)")
        if last_l:
            l_idx, l_price, _ = last_l
            breach = next((j for j in range(l_idx + M5_PIVOT_LB + 1, n)
                           if recent[j]["c"] < l_price), None)
            if breach is not None:
                age = (n - 1) - breach
                if age <= M5_BREAK_AGE_MAX:
                    bear_pts += 2
                    signals.append(f"broke L {l_price:.2f} ({age}b)")
    if len(closes) >= 6 and atr5 > 0:
        mv = closes[-1] - closes[-6]
        if mv < -M5_MOM_MULT * atr5:
            bear_pts += 1
            signals.append(f"5b -${abs(mv):.1f}")
        elif mv > M5_MOM_MULT * atr5:
            bull_pts += 1
            signals.append(f"5b +${mv:.1f}")
    if bear_pts >= M5_PTS_THRESHOLD and bear_pts > bull_pts:
        state, choch = "DOWN", "BEARISH"
    elif bull_pts >= M5_PTS_THRESHOLD and bull_pts > bear_pts:
        state, choch = "UP", "BULLISH"
    else:
        state, choch = "FLAT", None
    return {
        "state": state, "choch": choch,
        "reason": " · ".join(signals) if signals else "mixed",
        "bull_pts": bull_pts, "bear_pts": bear_pts,
        "ema20": e20, "ema50": e50, "price": price,
    }


def apply_m5_override(long_ok, short_ok, m5_regime):
    m5 = m5_regime["state"]
    choch = m5_regime.get("choch")
    bull = m5_regime.get("bull_pts", 0)
    bear = m5_regime.get("bear_pts", 0)
    new_long, new_short = long_ok, short_ok
    fade_long, fade_short = False, False
    block_reason = None
    if m5 == "DOWN" and bear >= M5_PTS_THRESHOLD:
        if long_ok:
            new_long = False
            tag = "CHoCH" if choch else "M5 DOWN"
            block_reason = f"M5 {tag} → LONG blocked (score {bear})"
        if not short_ok:
            new_short = True
            fade_short = True
    elif m5 == "UP" and bull >= M5_PTS_THRESHOLD:
        if short_ok:
            new_short = False
            tag = "CHoCH" if choch else "M5 UP"
            block_reason = f"M5 {tag} → SHORT blocked (score {bull})"
        if not long_ok:
            new_long = True
            fade_long = True
    return {"long_ok": new_long, "short_ok": new_short,
            "fade_long": fade_long, "fade_short": fade_short,
            "block_reason": block_reason}


def filter_fade_mode(cands, fade_side):
    if not fade_side:
        return cands
    out = []
    for name, emoji, sig in cands:
        if sig["side"] != fade_side:
            out.append((name, emoji, sig)); continue
        w = sig.get("why", "").lower()
        if any(k in w for k in ("reject", "pullback")):
            out.append((name, emoji, sig))
        else:
            _miss(sig["side"], name, "fade_continuation",
                  f"fade mode requires pullback/reject · got: {w[:40]}",
                  price=sig.get("entry"))
    return out


def filter_weak_breakout(cands, vol_ratio):
    if vol_ratio is None or vol_ratio >= VOLUME_VERY_WEAK:
        return cands
    out = []
    for name, emoji, sig in cands:
        w = (sig.get("why") or "").lower()
        is_breakout = any(k in w for k in
                         ("break", "compression", "base", "trendline"))
        if is_breakout:
            _miss(sig["side"], name, "weak_vol",
                  f"breakout with vol {vol_ratio}x (< {VOLUME_VERY_WEAK})",
                  price=sig.get("entry"))
            continue
        out.append((name, emoji, sig))
    return out


def trail_buffer(atr_ref):
    raw = TRAIL_BUFFER_ATR * atr_ref
    lo = TRAIL_BUFFER_MIN_PIPS * PIP
    hi = TRAIL_BUFFER_MAX_PIPS * PIP
    return max(lo, min(hi, raw))


# ==================== STRUCTURE ====================
def structure_sl(bars, side, entry, atr_val,
                 lookback=STRUCT_LOOKBACK, buffer=STRUCT_BUFFER_ATR,
                 min_atr=STRUCT_MIN_ATR, max_atr=STRUCT_MAX_ATR):
    if atr_val <= 0: return None
    cap = min(MAX_SL_ATR_MULT * atr_val, MAX_SL_PIPS_HARD * PIP)
    if not bars or len(bars) < lookback:
        return entry - cap if side == "LONG" else entry + cap
    recent = bars[-lookback:]
    if side == "LONG":
        swing = min(b["l"] for b in recent)
        sl = swing - buffer * atr_val
        dist = entry - sl
        if dist < min_atr * atr_val:
            sl = entry - 1.0 * atr_val
        elif dist > max_atr * atr_val:
            sl = entry - cap
    else:
        swing = max(b["h"] for b in recent)
        sl = swing + buffer * atr_val
        dist = sl - entry
        if dist < min_atr * atr_val:
            sl = entry + 1.0 * atr_val
        elif dist > max_atr * atr_val:
            sl = entry + cap
    return sl


def get_direction(h4s):
    if not h4s or h4s.get("e50") is None or h4s.get("atr", 0) <= 0:
        return True, True
    price = h4s["price"]; e50 = h4s["e50"]; atr_val = h4s["atr"]
    thresh = DIR_EMA_BUFFER_ATR * atr_val
    long_ok = price > e50 + thresh
    short_ok = price < e50 - thresh
    return long_ok, short_ok


def not_chasing(side, entry, level, atr_val):
    if atr_val <= 0 or level is None: return False
    if side == "LONG":
        dist = entry - level
    else:
        dist = level - entry
    return 0 <= dist <= CHASE_MAX_ATR * atr_val


# ==================== COMPRESSION ====================
def detect_compression(bars, lookback=COMPRESSION_BARS, max_atr=COMPRESSION_MAX_ATR):
    if not bars or len(bars) < lookback + 10: return None
    recent = bars[-lookback:]
    high = max(b["h"] for b in recent)
    low = min(b["l"] for b in recent)
    atr_val = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr_val <= 0: return None
    range_atr = (high - low) / atr_val
    if range_atr > max_atr: return None
    pre_end = len(bars) - lookback
    deeper = bars[max(0, pre_end - lookback):pre_end]
    if deeper:
        start_high = max(b["h"] for b in deeper)
        start_low = min(b["l"] for b in deeper)
    else:
        start_high, start_low = high, low
    return {
        "upper": high, "lower": low, "range_atr": range_atr,
        "start_high": start_high, "start_low": start_low,
        "atr": atr_val, "latest_close": bars[-1]["c"],
    }


def find_compression_breakout(m5_bars, h4s, long_ok, short_ok):
    if not m5_bars or len(m5_bars) < 30: return []
    comp = detect_compression(m5_bars)
    if not comp: return []
    atr_val = comp["atr"]; price = comp["latest_close"]
    upper, lower = comp["upper"], comp["lower"]
    start_high, start_low = comp["start_high"], comp["start_low"]
    out = []
    if long_ok and price > upper + COMPRESSION_BREAK_MIN * atr_val:
        if not_chasing("LONG", price, upper, atr_val):
            target = max(start_high, upper + (start_high - start_low) * 0.5)
            out.append(("LONG", f"M5 compression break > {upper:.2f} → target {target:.2f}", target))
    if short_ok and price < lower - COMPRESSION_BREAK_MIN * atr_val:
        if not_chasing("SHORT", price, lower, atr_val):
            target = min(start_low, lower - (start_high - start_low) * 0.5)
            out.append(("SHORT", f"M5 compression break < {lower:.2f} → target {target:.2f}", target))
    return out


# ==================== M30 BASE ====================
def detect_base(bars, lookback=BASE_BARS, max_atr=BASE_MAX_ATR,
                max_body_atr=BASE_MAX_BODY_ATR):
    if not bars or len(bars) < lookback + 10: return None
    recent = bars[-lookback:]
    high = max(b["h"] for b in recent)
    low = min(b["l"] for b in recent)
    atr_val = atr_last([b["h"] for b in bars], [b["l"] for b in bars], [b["c"] for b in bars], 14)
    if atr_val <= 0: return None
    range_atr = (high - low) / atr_val
    if range_atr > max_atr: return None
    bodies = [abs(b["c"] - b["o"]) / atr_val for b in recent]
    avg_body = sum(bodies) / len(bodies)
    if avg_body > max_body_atr: return None
    return {
        "upper": high, "lower": low, "height": high - low,
        "range_atr": range_atr, "avg_body_atr": avg_body,
        "atr": atr_val, "latest_close": bars[-1]["c"],
    }


def find_base_breakout(m30_bars, h4s, long_ok, short_ok):
    if not m30_bars or len(m30_bars) < 25: return []
    base = detect_base(m30_bars)
    if not base: return []
    atr_val = base["atr"]; price = base["latest_close"]
    upper, lower, height = base["upper"], base["lower"], base["height"]
    out = []
    if long_ok and price > upper + BASE_BREAK_MIN * atr_val:
        if not_chasing("LONG", price, upper, atr_val):
            target = upper + height
            out.append(("LONG", f"M30 base buy > {upper:.2f} → target {target:.2f}", target))
    if short_ok and price < lower - BASE_BREAK_MIN * atr_val:
        if not_chasing("SHORT", price, lower, atr_val):
            target = lower - height
            out.append(("SHORT", f"M30 base drop < {lower:.2f} → target {target:.2f}", target))
    return out


# ==================== TRENDLINE ====================
def detect_trendline(bars, lookback=TRENDLINE_LOOKBACK,
                     tol_atr=TRENDLINE_TOL_ATR, min_touches=TRENDLINE_MIN_TOUCHES):
    if not bars or len(bars) < lookback: return None
    recent = bars[-lookback:]
    atr_val = atr_last([b["h"] for b in recent], [b["l"] for b in recent], [b["c"] for b in recent], 14)
    if atr_val <= 0: return None
    tol = tol_atr * atr_val
    piv_h, piv_l = [], []
    for i in range(2, len(recent) - 2):
        h, l = recent[i]["h"], recent[i]["l"]
        if all(recent[i-j]["h"] < h for j in (1, 2)) and all(recent[i+j]["h"] < h for j in (1, 2)):
            piv_h.append((i, h))
        if all(recent[i-j]["l"] > l for j in (1, 2)) and all(recent[i+j]["l"] > l for j in (1, 2)):
            piv_l.append((i, l))
    price = recent[-1]["c"]; n = len(recent)
    if len(piv_h) >= 2:
        best = None
        for a in range(len(piv_h)):
            for b in range(a + 1, len(piv_h)):
                x1, y1 = piv_h[a]; x2, y2 = piv_h[b]
                if x2 - x1 < 3: continue
                slope = (y2 - y1) / (x2 - x1)
                touches = sum(1 for x, y in piv_h
                              if abs(y - (y1 + slope * (x - x1))) <= tol)
                if touches >= min_touches:
                    lvl = y1 + slope * (n - 1 - x1)
                    if lvl >= price - tol:
                        broke = price > lvl + tol * 0.3
                        cand = {"type": "resistance", "slope": slope,
                                "level": lvl, "touches": touches, "broke": broke}
                        if best is None or touches > best["touches"]:
                            best = cand
        if best: return best
    if len(piv_l) >= 2:
        best = None
        for a in range(len(piv_l)):
            for b in range(a + 1, len(piv_l)):
                x1, y1 = piv_l[a]; x2, y2 = piv_l[b]
                if x2 - x1 < 3: continue
                slope = (y2 - y1) / (x2 - x1)
                touches = sum(1 for x, y in piv_l
                              if abs(y - (y1 + slope * (x - x1))) <= tol)
                if touches >= min_touches:
                    lvl = y1 + slope * (n - 1 - x1)
                    if lvl <= price + tol:
                        broke = price < lvl - tol * 0.3
                        cand = {"type": "support", "slope": slope,
                                "level": lvl, "touches": touches, "broke": broke}
                        if best is None or touches > best["touches"]:
                            best = cand
        if best: return best
    return None


def find_trendline_break(m15_bars, h4s, long_ok, short_ok):
    if not m15_bars or len(m15_bars) < 30: return []
    tl = detect_trendline(m15_bars)
    if not tl or not tl["broke"]: return []
    atr_val = atr_last([b["h"] for b in m15_bars], [b["l"] for b in m15_bars],
                       [b["c"] for b in m15_bars], 14)
    if atr_val <= 0: return []
    price = m15_bars[-1]["c"]; lvl = tl["level"]
    out = []
    if tl["type"] == "resistance" and long_ok:
        if not_chasing("LONG", price, lvl, atr_val):
            highs = [b["h"] for b in m15_bars[-30:]]
            target = max(highs) if highs else price + 2 * atr_val
            if target <= price: target = price + 2 * atr_val
            out.append(("LONG", f"M15 trendline break > {lvl:.2f} ({tl['touches']}t) → target {target:.2f}", target))
    elif tl["type"] == "support" and short_ok:
        if not_chasing("SHORT", price, lvl, atr_val):
            lows = [b["l"] for b in m15_bars[-30:]]
            target = min(lows) if lows else price - 2 * atr_val
            if target >= price: target = price - 2 * atr_val
            out.append(("SHORT", f"M15 trendline break < {lvl:.2f} ({tl['touches']}t) → target {target:.2f}", target))
    return out


# ==================== TREND CONT ====================
def find_trend_continuation(m15, dd, long_ok, short_ok):
    if not m15 or len(m15["_bars"]) < 15: return []
    bars = m15["_bars"]; p = m15["price"]; a = m15["atr"]; rsi = m15["rsi"]
    if a <= 0: return []
    n = TREND_CONT_BARS
    last_n = bars[-(n + 1):-1]
    if len(last_n) < n: return []
    bulls = sum(1 for b in last_n if b["c"] > b["o"])
    bears = n - bulls
    net = last_n[-1]["c"] - last_n[0]["o"]
    long_ok  = long_ok  and dd["bias"] >= -D1_VETO_THRESHOLD
    short_ok = short_ok and dd["bias"] <=  D1_VETO_THRESHOLD
    out = []
    if long_ok and bulls >= n - 1 and net > TREND_CONT_MIN_NET * a \
            and rsi < RSI_ENTRY_MAX_LONG and p > m15["e20"]:
        out.append(("LONG", f"M15 {n}-bar cont ({bulls}/{n}b, +${net:.1f}, RSI {rsi:.0f})"))
    if short_ok and bears >= n - 1 and net < -TREND_CONT_MIN_NET * a \
            and rsi > RSI_ENTRY_MIN_SHORT and p < m15["e20"]:
        out.append(("SHORT", f"M15 {n}-bar cont ({bears}/{n}b, -${abs(net):.1f}, RSI {rsi:.0f})"))
    return out


# ==================== S/R BREAK ====================
def find_sr_break(m15, dd, long_ok, short_ok):
    if not m15 or len(m15["_bars"]) < 25: return []
    bars = m15["_bars"]; p = m15["price"]; a = m15["atr"]; rsi = m15["rsi"]
    if a <= 0: return []
    hi20 = max(b["h"] for b in bars[-21:-1])
    lo20 = min(b["l"] for b in bars[-21:-1])
    long_ok  = long_ok  and dd["bias"] >= -D1_VETO_THRESHOLD
    short_ok = short_ok and dd["bias"] <=  D1_VETO_THRESHOLD
    out = []
    if long_ok and p > hi20 + SR_BREAK_MIN_ATR * a and rsi < RSI_ENTRY_MAX_LONG:
        if not_chasing("LONG", p, hi20, a):
            out.append(("LONG", f"M15 S/R break > {hi20:.2f} (RSI {rsi:.0f})"))
    if short_ok and p < lo20 - SR_BREAK_MIN_ATR * a and rsi > RSI_ENTRY_MIN_SHORT:
        if not_chasing("SHORT", p, lo20, a):
            out.append(("SHORT", f"M15 S/R break < {lo20:.2f} (RSI {rsi:.0f})"))
    return out


# ==================== DIAGNOSTICS ====================
def diag_finders(m5, m30, m, hh, spot, long_ok, short_ok, dd):
    print("───── DIAGNOSTIC ─────")
    m15_bars = m["_bars"] if m else None
    if m5 and len(m5) >= 30:
        comp = detect_compression(m5)
        if comp:
            print(f"[diag-comp]   ✓ range_atr={comp['range_atr']:.2f} "
                  f"(≤{COMPRESSION_MAX_ATR}) upper={comp['upper']:.2f} lower={comp['lower']:.2f}")
        else:
            print(f"[diag-comp]   ✗ no 20-bar tight range on M5")
    else:
        print(f"[diag-comp]   ✗ insufficient M5 bars")
    if m30 and len(m30) >= 25:
        base = detect_base(m30)
        if base:
            print(f"[diag-base]   ✓ range_atr={base['range_atr']:.2f} "
                  f"body_atr={base['avg_body_atr']:.2f} upper={base['upper']:.2f}")
        else:
            print(f"[diag-base]   ✗ no tight base on M30")
    else:
        print(f"[diag-base]   ✗ insufficient M30 bars")
    if m15_bars:
        tl = detect_trendline(m15_bars)
        if tl:
            broke_str = "BROKE ✓" if tl["broke"] else "no break"
            print(f"[diag-tl]     ✓ {tl['type']} touches={tl['touches']} "
                  f"level={tl['level']:.2f} {broke_str}")
        else:
            print(f"[diag-tl]     ✗ no trendline with ≥{TRENDLINE_MIN_TOUCHES} touches")
    if m and len(m["_bars"]) >= 15:
        n = TREND_CONT_BARS
        last_n = m["_bars"][-(n+1):-1]
        bulls = sum(1 for b in last_n if b["c"] > b["o"])
        bears = n - bulls
        net = last_n[-1]["c"] - last_n[0]["o"]
        need = TREND_CONT_MIN_NET * m["atr"]
        print(f"[diag-cont]   bulls={bulls}/{n} bears={bears}/{n} "
              f"net=${net:+.2f} (need ±${need:.2f}) RSI={m['rsi']:.0f}")
    if m15_bars and len(m15_bars) >= 25:
        hi20 = max(b["h"] for b in m15_bars[-21:-1])
        lo20 = min(b["l"] for b in m15_bars[-21:-1])
        gap_up = spot - hi20
        gap_dn = lo20 - spot
        need_a = SR_BREAK_MIN_ATR * m["atr"] if m else 0
        print(f"[diag-sr]     hi20={hi20:.2f} lo20={lo20:.2f} "
              f"price={spot:.2f} | breakout need >{need_a:.2f} "
              f"(gap_up=${gap_up:+.2f} gap_dn=${gap_dn:+.2f})")
    if hh:
        print(f"[diag-rev]    H1 RSI={hh['rsi']:.0f} "
              f"(need ≥{RSI_EXTREME_HIGH:.0f} for SHORT or ≤{RSI_EXTREME_LOW:.0f} for LONG)")
    print(f"[diag-dir]    long_ok={long_ok} short_ok={short_ok} "
          f"D1_bias={dd['bias']:+.2f} (veto ±{D1_VETO_THRESHOLD})")
    print("──────────────────────")


# ==================== BUILD ====================
def build(kind, tf, side, why, ref_atr=None, struct_bars=None,
          target_hint=None, bypass_rsi_cap=False, finder=None):
    finder = finder or kind
    cfg = CFG[kind]; p = tf["price"]
    a = ref_atr if ref_atr else tf["atr"]
    if not (ATR_MIN <= a <= ATR_MAX):
        _miss(side, finder, "atr", f"ATR ${a:.2f} outside [{ATR_MIN},{ATR_MAX}]",
              price=tf.get("price"))
        return None
    if not bypass_rsi_cap:
        rsi = tf.get("rsi", 50)
        if side == "LONG" and rsi >= RSI_ENTRY_MAX_LONG:
            _miss(side, finder, "rsi_cap", f"RSI {rsi:.0f} ≥ {RSI_ENTRY_MAX_LONG}",
                  price=tf.get("price"))
            return None
        if side == "SHORT" and rsi <= RSI_ENTRY_MIN_SHORT:
            _miss(side, finder, "rsi_cap", f"RSI {rsi:.0f} ≤ {RSI_ENTRY_MIN_SHORT}",
                  price=tf.get("price"))
            return None
    sl_raw = structure_sl(struct_bars or tf.get("_bars"), side, p, a)
    if sl_raw is None:
        _miss(side, finder, "structure_sl", "SL invalid", price=tf.get("price"))
        return None
    risk_raw = abs(p - sl_raw)
    min_p = cfg["min_pips"] * PIP
    max_p = cfg["max_pips"] * PIP
    clamped_from = None
    if risk_raw < min_p:
        sl = p - min_p if side == "LONG" else p + min_p
        risk = min_p
        print(f"[sl-clamp] {finder} {side}: {risk_raw/PIP:.0f}p → {min_p/PIP:.0f}p (min expand)")
    elif risk_raw > max_p:
        sl = p - max_p if side == "LONG" else p + max_p
        risk = max_p
        clamped_from = risk_raw / PIP
        print(f"[sl-clamp] {finder} {side}: {risk_raw/PIP:.0f}p → {max_p/PIP:.0f}p (max clamp)")
    else:
        sl = sl_raw
        risk = risk_raw
    if risk < PIP * 20:
        _miss(side, finder, "min_risk", f"risk {risk/PIP:.0f}p < 20p",
              price=tf.get("price"))
        return None
    # v13 PATCH C: shadow SL (ATR-relative) — logging only
    shadow_risk = max(risk, SHADOW_SL_ATR_MULT * a)
    shadow_sl = p - shadow_risk if side == "LONG" else p + shadow_risk
    shadow_sl_pips = round(shadow_risk / PIP, 1)
    if target_hint is not None:
        if side == "LONG":
            tp2 = target_hint
            tp1 = p + (tp2 - p) * 0.5
        else:
            tp2 = target_hint
            tp1 = p - (p - tp2) * 0.5
        tp1_r = abs(tp1 - p) / risk
        tp2_r = abs(tp2 - p) / risk
    else:
        tp1 = p + risk * cfg["tp1_r"] if side == "LONG" else p - risk * cfg["tp1_r"]
        tp2 = p + risk * cfg["tp2_r"] if side == "LONG" else p - risk * cfg["tp2_r"]
        tp1_r, tp2_r = cfg["tp1_r"], cfg["tp2_r"]
    return {
        "kind": kind, "side": side, "entry": p, "sl": sl, "sl_initial": sl,
        "tp1": tp1, "tp2": tp2, "risk": risk, "why": why,
        "hold": cfg["hold"], "tf": tf["label"],
        "sl_pips": round(risk / PIP, 1), "atr_used": a,
        "tp1_r": tp1_r, "tp2_r": tp2_r, "target_hint": target_hint,
        "strategy_v": STRATEGY_V,
        "sl_clamped_from": clamped_from,
        "shadow_sl": shadow_sl,
        "shadow_sl_pips": shadow_sl_pips,
        "sl_struct_pips": round(risk_raw / PIP, 1),
        "atr_pips": round(a / PIP, 1),
    }


def probe(name, finder, args, kwargs, long_ok, short_ok, build_fn, cands):
    hits = finder(*args, long_ok=long_ok, short_ok=short_ok, **kwargs)
    sides = set(h[0] for h in hits)
    for h in hits:
        side = h[0]; why = h[1]
        tgt = h[2] if len(h) > 2 else None
        b = build_fn(side, why, tgt)
        if b: cands.append((name, "·", b))
    if not long_ok or not short_ok:
        hypo = finder(*args, long_ok=True, short_ok=True, **kwargs)
        for h in hypo:
            if h[0] not in sides:
                _miss(h[0], name, "H4 gate", h[1])
    return cands


# ==================== LEGACY FINDERS ====================
def find_scalp(m, hh, h4s, dd, long_ok, short_ok):
    if not m or len(m["_bars"]) < 25: return []
    if dd is None: return []
    long_ok = long_ok and dd["bias"] >= -D1_VETO_THRESHOLD
    short_ok = short_ok and dd["bias"] <= D1_VETO_THRESHOLD
    a = m["atr"]; p = m["price"]; rsi = m["rsi"]
    bars = m["_bars"]; last = bars[-1]; prev = bars[-2]
    lb = last["c"] > last["o"]; lbe = last["c"] < last["o"]; pb = prev["c"] > prev["o"]
    body = abs(last["c"] - last["o"])
    near = abs(p - m["e20"]) <= 1.0 * a
    out = []
    if long_ok:
        if lb and body > 0.5 * a and rsi < 78:
            out.append(("LONG", f"M15 momentum (RSI {rsi:.0f})"))
        if near and lb and rsi < 78:
            out.append(("LONG", "M15 pullback EMA20"))
        if p >= m["hi_prev"] and rsi < RSI_ENTRY_MAX_LONG:
            out.append(("LONG", f"M15 breakout > {m['hi_prev']:.2f}"))
        if lb and pb and body > 0.3 * a and rsi < RSI_ENTRY_MAX_LONG:
            out.append(("LONG", "M15 2-bar bull"))
    if short_ok:
        if lbe and body > 0.5 * a and rsi > 22:
            out.append(("SHORT", f"M15 momentum (RSI {rsi:.0f})"))
        if near and lbe and rsi > 20:
            out.append(("SHORT", "M15 reject EMA20"))
        if p <= m["lo_prev"] and rsi > RSI_ENTRY_MIN_SHORT:
            out.append(("SHORT", f"M15 breakdown < {m['lo_prev']:.2f}"))
        if lbe and not pb and body > 0.3 * a and rsi > RSI_ENTRY_MIN_SHORT:
            out.append(("SHORT", "M15 2-bar bear"))
    return out


def find_intraday(hh, h4s, dd, long_ok, short_ok):
    if not hh or len(hh["_bars"]) < 21: return []
    a = hh["atr"]; p = hh["price"]; rsi = hh["rsi"]
    bars = hh["_bars"]; last = bars[-1]; prev = bars[-2]
    lb = last["c"] > last["o"]; lbe = last["c"] < last["o"]; pb = prev["c"] > prev["o"]
    body = abs(last["c"] - last["o"])
    near = abs(p - hh["e20"]) <= 1.0 * a
    long_ok = long_ok and dd["bias"] >= -D1_VETO_THRESHOLD
    short_ok = short_ok and dd["bias"] <= D1_VETO_THRESHOLD
    out = []
    if long_ok:
        if lb and body > 0.5 * a and rsi < 78:
            out.append(("LONG", f"H1 momentum (RSI {rsi:.0f})"))
        if near and lb and rsi < 78:
            out.append(("LONG", "H1 pullback EMA20"))
        if p >= hh["hi_prev"] and rsi < RSI_ENTRY_MAX_LONG:
            out.append(("LONG", f"H1 breakout > {hh['hi_prev']:.2f}"))
    if short_ok:
        if lbe and body > 0.5 * a and rsi > 22:
            out.append(("SHORT", f"H1 momentum (RSI {rsi:.0f})"))
        if near and lbe and rsi > 20:
            out.append(("SHORT", "H1 reject EMA20"))
        if p <= hh["lo_prev"] and rsi > RSI_ENTRY_MIN_SHORT:
            out.append(("SHORT", f"H1 breakdown < {hh['lo_prev']:.2f}"))
    return out


def find_reversal(m, hh, h4s, dd):
    if not m or len(m["_bars"]) < 6: return []
    out = []
    if hh["rsi"] >= RSI_EXTREME_HIGH:
        out.append(("SHORT",
            f"H1 RSI {hh['rsi']:.0f} EXTREME overbought · counter-bias fade "
            f"(H4 {h4s['bias']:+.2f})"))
    if hh["rsi"] <= RSI_EXTREME_LOW:
        out.append(("LONG",
            f"H1 RSI {hh['rsi']:.0f} EXTREME oversold · counter-bias fade "
            f"(H4 {h4s['bias']:+.2f})"))
    return out


# ==================== TF DERIVE ====================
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
    raw = fetch_ohlc("1h", "60d")
    if raw and len(raw) >= 400:
        raw = closed_only(raw, 1.0)
        return raw[-500:], bucketed(raw, 4), bucketed(raw, 24), "Yahoo 1h"
    return [], [], [], None


def derive_m15():
    raw = fetch_deriv("15m", 500)
    if raw and len(raw) >= 60: return closed_only(raw, 0.25), "Deriv 15m"
    raw = fetch_twelvedata("15min", 500)
    if raw and len(raw) >= 60: return closed_only(raw, 0.25), "TwelveData 15min"
    raw = fetch_ohlc("15m", "30d")
    if raw and len(raw) >= 60: return closed_only(raw, 0.25), "Yahoo 15m"
    return [], None


def derive_m30():
    raw = fetch_deriv("30m", 500)
    if raw and len(raw) >= 40: return closed_only(raw, 0.5), "Deriv 30m"
    raw = fetch_twelvedata("30min", 500)
    if raw and len(raw) >= 40: return closed_only(raw, 0.5), "TwelveData 30min"
    raw = fetch_ohlc("30m", "30d")
    if raw and len(raw) >= 40: return closed_only(raw, 0.5), "Yahoo 30m"
    return [], None


def derive_m5():
    raw = fetch_deriv("5m", 500)
    if raw and len(raw) >= 80: return closed_only(raw, 5/60), "Deriv 5m"
    raw = fetch_twelvedata("5min", 500)
    if raw and len(raw) >= 80: return closed_only(raw, 5/60), "TwelveData 5min"
    raw = fetch_ohlc("5m", "5d")
    if raw and len(raw) >= 80: return closed_only(raw, 5/60), "Yahoo 5m"
    return [], None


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
            "rsi": rv, "atr": a, "bias": score / 3.0,
            "hi_prev": max(highs[-21:-1]) if len(highs) > 21 else max(highs),
            "lo_prev": min(lows[-21:-1]) if len(lows) > 21 else min(lows),
            "_bars": rows}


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


# ==================== FEED DRIFT (v13) ====================
def _check_feed_drift(primary_price):
    """Compare primary spot vs alternate feeds (paper-mode slippage proxy)."""
    if not primary_price: return {}
    drift = {}
    if os.environ.get("TWELVEDATA_KEY"):
        try:
            r = requests.get("https://api.twelvedata.com/price",
                params={"symbol": "XAU/USD",
                        "apikey": os.environ["TWELVEDATA_KEY"]}, timeout=10)
            p = float(r.json().get("price", 0))
            if p > 0: drift["twelvedata"] = round((p - primary_price) / PIP, 1)
        except Exception:
            pass
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD=X?interval=1m&range=1d",
            headers=UA, timeout=10)
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        p = (res.get("meta") or {}).get("regularMarketPrice")
        if p: drift["yahoo"] = round((float(p) - primary_price) / PIP, 1)
    except Exception:
        pass
    return drift


# ==================== GAP / STALENESS ====================
def _h1_atr_bars(bars, period=14):
    if not bars or len(bars) < period + 1: return 10.0
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-period:]) / period


def check_gap(live_p, h1_close, ref_atr):
    gap = abs(live_p - h1_close)
    thr = max(GAP_MAX_USD, GAP_ATR_MULT * ref_atr)
    if gap <= thr: return True, gap, thr, None
    return False, gap, thr, f"gap ${gap:.2f} > ${thr:.2f}"


def check_h1_staleness(h1, now_utc):
    if not h1: return False, "no H1"
    last_close_ts = h1[-1]["t"] + 3600
    age_min = (now_utc.timestamp() - last_close_ts) / 60.0
    if age_min > H1_STALE_MIN:
        bar_dt = datetime.datetime.fromtimestamp(h1[-1]["t"], UTC)
        return False, f"H1 stale — last {bar_dt.strftime('%H:%M')} UTC, {age_min:.0f}min ago"
    return True, f"H1 fresh ({age_min:.0f}min)"


# ==================== GRADE ====================
def grade_signal(sig, ctx, h1_close=None, ref_atr=None):
    score = 100; notes = []
    score_cap = None  # v13
    w = sig.get("why", "").lower()
    fade_side = ctx.get("fade_side")
    m5_state = ctx.get("m5_state", "FLAT")
    if fade_side and sig["side"] == fade_side:
        score = min(score, 82)
        notes.append(f"⚖️ Fade vs H4 trend (M5 {m5_state})")
    if m5_state == "DOWN" and sig["side"] == "LONG" and not fade_side:
        if any(k in w for k in ("momentum", "cont", "break", "3-bar")):
            score -= 30
            notes.append("🚫 LONG continuation vs M5 DOWN")
    if m5_state == "UP" and sig["side"] == "SHORT" and not fade_side:
        if any(k in w for k in ("momentum", "cont", "break", "3-bar")):
            score -= 30
            notes.append("🚫 SHORT continuation vs M5 UP")
    if "counter-bias" in w:
        score = min(score, 79)
        notes.append("⚖️ Counter-bias fade — reduce size")
    if h1_close is not None and ref_atr and ref_atr > 0:
        moved = h1_close - sig["entry"] if sig["side"] == "SHORT" else sig["entry"] - h1_close
        moved_atr = moved / ref_atr
        if moved_atr > 1.5:
            score -= 50; notes.append(f"🚫 Late {moved_atr:+.1f}×ATR")
        elif moved_atr > 1.0:
            score -= 30; notes.append(f"⚠️ Late {moved_atr:+.1f}×ATR")
        elif moved_atr > 0.5:
            score -= 15; notes.append(f"⚠️ Into move {moved_atr:+.1f}×ATR")
        elif moved_atr < -0.3:
            notes.append(f"✅ Pullback ({moved_atr:+.1f}×ATR)")
    if not ctx["news_ok"]:
        score -= 50; notes.append("🚫 News blackout")
    dxy = ctx.get("dxy_change_4h")
    if dxy is not None:
        if sig["side"] == "LONG" and dxy > DXY_CONFLICT_PCT:
            score -= 25; notes.append(f"⚠️ DXY +{dxy:.2f}%")
        elif sig["side"] == "SHORT" and dxy < -DXY_CONFLICT_PCT:
            score -= 25; notes.append(f"⚠️ DXY {dxy:.2f}%")
        elif abs(dxy) >= DXY_CONFLICT_PCT:
            notes.append(f"✅ DXY {dxy:+.2f}%")
    d1_bias = ctx.get("d1_bias")
    if d1_bias is not None:
        if sig["side"] == "LONG" and d1_bias <= -0.25:
            score -= 15
            notes.append(f"⚠️ D1 bias {d1_bias:+.2f} vs LONG")
        elif sig["side"] == "SHORT" and d1_bias >= 0.25:
            score -= 15
            notes.append(f"⚠️ D1 bias {d1_bias:+.2f} vs SHORT")
    bears = ctx.get("m15_bears", 0)
    bulls = ctx.get("m15_bulls", 0)
    if sig["kind"] in ("scalp", "intraday") and "momentum" in w:
        if sig["side"] == "LONG" and bears >= 2:
            score -= 10
            notes.append(f"⚠️ 'Momentum' but {bears}/3 bars bearish")
        elif sig["side"] == "SHORT" and bulls >= 2:
            score -= 10
            notes.append(f"⚠️ 'Momentum' but {bulls}/3 bars bullish")
    vr = ctx.get("volume_ratio")
    if vr is None and any(k in w for k in
            ("break", "momentum", "cont", "compression", "base", "trendline")):
        score -= 5
        notes.append("⚠️ Vol N/A (data gap)")
        # v13 PATCH A: missing data must not be best-case for breakouts
        if any(k in w for k in ("break", "compression", "base", "trendline")):
            score_cap = VOL_NA_BREAKOUT_MAX_SCORE
            notes.append(f"🚫 Data gap on breakout → cap {VOL_NA_BREAKOUT_MAX_SCORE}")
            sig["data_gap"] = True
    if vr is not None:
        is_breakout = any(k in w for k in
                         ("break", "compression", "base", "trendline"))
        if is_breakout:
            if vr < VOLUME_DEAD:
                score -= 60; notes.append(f"🚫 DEAD vol {vr}x for breakout")
            elif vr < VOLUME_VERY_WEAK:
                score -= 50; notes.append(f"🚫 VERY WEAK vol {vr}x for breakout")
            elif vr < VOLUME_WEAK_RATIO:
                score -= 45; notes.append(f"🚫 WEAK vol {vr}x for breakout")
            else:
                notes.append(f"✅ Vol {vr}x")
        elif "momentum" in w or "cont" in w:
            if vr < VOLUME_VERY_WEAK:
                score -= VOLUME_VERY_WEAK_PENALTY; notes.append(f"🚫 Very weak vol {vr}x")
            elif vr < VOLUME_WEAK_RATIO:
                score -= 30; notes.append(f"⚠️ Weak vol {vr}x")
    if score_cap is not None:
        score = min(score, score_cap)
    grade = "A" if score >= 80 else "B" if score >= 60 else "C" if score >= 40 else "D"
    return grade, score, notes


def shadow_log(sig, notes, now):
    try:
        os.makedirs("signals", exist_ok=True)
        fn = f"signals/shadow_{now.strftime('%Y%m%d')}.log"
        line = (f"\n=== {now.isoformat()} ===\n"
                f"  {sig['side']} @ {sig['entry']:.2f} [{sig.get('grade','?')} "
                f"score={sig.get('score','?')}]\n"
                f"  SL {sig['sl']:.2f} · TP1 {sig['tp1']:.2f} · TP2 {sig['tp2']:.2f}\n"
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
          "last_heartbeat": None, "last_c_warning": None, "last_abort": None,
          "last_near_miss": None}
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
    st["last_heartbeat"] = loaded.get("last_heartbeat")
    st["last_c_warning"] = loaded.get("last_c_warning")
    st["last_abort"] = loaded.get("last_abort")
    st["last_near_miss"] = loaded.get("last_near_miss")
    return st


def save_state(st):
    try: json.dump(st, open(STATE_FILE, "w"), indent=2, default=str)
    except Exception as e: print(f"[state] {e}")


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


def should_send_near_miss(st, now):
    if not _NEAR_MISSES: return False
    last = st.get("last_near_miss")
    if not last: return True
    try:
        lt = datetime.datetime.fromisoformat(last)
        if lt.tzinfo is None: lt = lt.replace(tzinfo=UTC)
        return (now - lt).total_seconds() >= NEAR_MISS_HOURS * 3600
    except Exception:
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


def recent_loss_cooldown(st, now, fade_side=None, long_ok=False, short_ok=False):
    if not st.get("history"): return None
    for h in reversed(st["history"]):
        if h.get("result") == "LOSS":
            try:
                ct = datetime.datetime.fromisoformat(h["closed_at"])
                if ct.tzinfo is None: ct = ct.replace(tzinfo=UTC)
                mins = (now - ct).total_seconds() / 60.0
                if mins < POST_LOSS_COOLDOWN_MIN:
                    lost_side = h.get("side", "?")
                    if fade_side and fade_side != lost_side:
                        print(f"[cooldown] ✅ bypass — M5 CHoCH {fade_side} "
                              f"opposite to loss {lost_side} ({mins:.0f}min ago)")
                        return None
                    if lost_side == "LONG" and short_ok and not long_ok:
                        print(f"[cooldown] ✅ bypass — H4 now SHORT-only "
                              f"(lost LONG {mins:.0f}min ago, regime flip)")
                        return None
                    if lost_side == "SHORT" and long_ok and not short_ok:
                        print(f"[cooldown] ✅ bypass — H4 now LONG-only "
                              f"(lost SHORT {mins:.0f}min ago, regime flip)")
                        return None
                    return f"post-loss cooldown {mins:.0f}min ({lost_side} side)"
            except Exception:
                pass
            return None
    return None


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


# ==================== TP POLICY ====================
def apply_tp_policy(sig, ctx):
    vol = ctx.get("volume_ratio")
    kind = sig["kind"]
    w = (sig.get("why") or "").lower()
    mr = any(k in w for k in ("oversold", "overbought", "exhausted", "reversal",
                              "counter-bias", "extreme"))
    weak_vol = (vol is None) or (vol < VOLUME_WEAK_RATIO)
    strong_vol = (vol is not None) and (vol >= STRONG_VOL_RATIO)
    be_suffix = (f"BE@+{BE_TRIGGER_PIPS:.0f}p" if ENABLE_PRE_TP1_BE
                 else "SL→BE@TP1")
    if kind == "reversal" or mr or weak_vol:
        sig["tp1_full_close"] = True
        tag = "reversal" if (kind == "reversal" or mr) else f"weak vol {vol}x"
        sig["tp_policy"] = f"{tag} → full close TP1 · {be_suffix}"
    elif kind == "scalp":
        risk = sig["risk"]
        if sig["side"] == "LONG":
            sig["tp2"] = round(sig["entry"] + risk * STRONG_SCALP_TP2_R, 2)
        else:
            sig["tp2"] = round(sig["entry"] - risk * STRONG_SCALP_TP2_R, 2)
        sig["tp2_r"] = STRONG_SCALP_TP2_R
        sig["tp1_full_close"] = False
        sig["tp_policy"] = f"scalp strong-vol → 50%+trail · {be_suffix}"
    else:
        sig["tp2_r"] = 2.0
        sig["tp1_full_close"] = False
        sig["tp_policy"] = f"intraday strong-vol → 50%+trail · {be_suffix}"
    sig["be_trigger_pips"] = BE_TRIGGER_PIPS
    sig["be_trigger_enabled"] = ENABLE_PRE_TP1_BE
    sig["trail_lookback"] = TRAIL_LOOKBACK
    return sig


# ==================== OPEN TRADE MANAGER ====================
def _simulate_shadow(entry, side, shadow_sl, tp1, tp2, bars, from_ts):
    """v13 PATCH C: simple walk — did wider SL allow TP1 first?"""
    if not bars or shadow_sl is None: return "no_data", None
    for b in bars:
        if b["t"] < from_ts: continue
        if side == "LONG":
            if b["l"] <= shadow_sl: return "shadow_sl", shadow_sl
            if b["h"] >= tp1:      return "shadow_tp1", tp1
        else:
            if b["h"] >= shadow_sl: return "shadow_sl", shadow_sl
            if b["l"] <= tp1:       return "shadow_tp1", tp1
    return "shadow_open", None


def _resolve_sig(sig, hit, exit_p, tp2, entry, sl, risk, now, age, tp1_done):
    if hit == "SL":
        if tp1_done:
            sig.update({"result": "BREAKEVEN", "pips": round(0.5 * risk / PIP, 1),
                        "exit_price": entry})
        else:
            sig.update({"result": "LOSS", "pips": round(-risk / PIP, 1),
                        "exit_price": sl})
    elif hit == "TP2":
        tp2_r = sig.get("tp2_r", 2.0); pips_r = 0.5 + 0.5 * tp2_r
        sig.update({"result": "WIN", "pips": round(pips_r * risk / PIP, 1),
                    "exit_price": tp2})
    elif hit == "TP1_FULL":
        sig.update({"result": "WIN", "pips": round(1.0 * risk / PIP, 1),
                    "exit_price": exit_p})
    elif hit == "TRAIL_STOP":
        rr = (exit_p - entry)/risk if sig["side"] == "LONG" else (entry - exit_p)/risk
        if tp1_done:
            pips_r = 0.5 + 0.5 * rr
        else:
            pips_r = rr
        result = "WIN" if pips_r > 0.05 else ("BREAKEVEN" if pips_r > -0.05 else "LOSS")
        sig.update({"result": result, "pips": round(pips_r * risk / PIP, 1),
                    "exit_price": exit_p})
    sig.update({"closed_at": now.isoformat(), "age_hours": round(age, 1)})


def check_open_signals(st, price, now, bars=None):
    resolved, still, tp1_events = [], [], []
    for sig in st["open_signals"]:
        try:
            cr = datetime.datetime.fromisoformat(sig["created_at"])
            if cr.tzinfo is None: cr = cr.replace(tzinfo=UTC)
            created_ts = cr.timestamp()
        except Exception:
            still.append(sig); continue
        age = (now - cr).total_seconds() / 3600.0
        side = sig["side"]; entry = sig["entry"]; sl = sig["sl"]
        tp1 = sig["tp1"]; tp2 = sig["tp2"]; risk = sig["risk"]
        tp1_done = sig.get("tp1_hit", False)
        full_close = sig.get("tp1_full_close", False)
        is_v12 = sig.get("strategy_v", "").startswith("12.")
        atr_ref = sig.get("atr_used", 10.0)
        be_pips = sig.get("be_trigger_pips", BE_TRIGGER_PIPS)
        if ENABLE_PRE_TP1_BE:
            be_trigger = be_pips * PIP
        else:
            be_trigger = float("inf")
        if not sig.get("sl_initial"):
            sig["sl_initial"] = sl
        if tp1_done and not sig.get("sl_moved_to_be"):
            sig["sl"] = entry; sig["sl_moved_to_be"] = True; sig["be_moved"] = True
            sl = entry
        max_h = sig.get("max_hours", MAX_HOURS_OPEN)
        expiry_ts = created_ts + max_h * 3600
        expired_now = now.timestamp() >= expiry_ts
        hit = None; hit_exit = None
        recent_lows, recent_highs = [], []
        checked_ts = sig.get("checked_until_ts", int(created_ts))
        if bars:
            pre = [b for b in bars if b["t"] + M15_BAR_SECONDS <= checked_ts]
            recent_lows = [b["l"] for b in pre[-TRAIL_LOOKBACK:]]
            recent_highs = [b["h"] for b in pre[-TRAIL_LOOKBACK:]]
        if bars:
            now_ts = now.timestamp()
            new_bars = [b for b in bars
                        if b["t"] > checked_ts
                        and (b["t"] + M15_BAR_SECONDS) < now_ts
                        and (b["t"] + M15_BAR_SECONDS) <= expiry_ts]
            for bar in new_bars:
                if is_v12 and not sig.get("be_moved"):
                    if side == "LONG" and bar["h"] >= entry + be_trigger:
                        sig["sl"] = entry; sig["be_moved"] = True
                        sig["sl_moved_to_be"] = True; sl = entry
                        print(f"[BE] {sig.get('id','?')} LONG bar-hit +{be_pips:.0f}p")
                    elif side == "SHORT" and bar["l"] <= entry - be_trigger:
                        sig["sl"] = entry; sig["be_moved"] = True
                        sig["sl_moved_to_be"] = True; sl = entry
                        print(f"[BE] {sig.get('id','?')} SHORT bar-hit +{be_pips:.0f}p")
                recent_lows.append(bar["l"])
                if len(recent_lows) > TRAIL_LOOKBACK: recent_lows.pop(0)
                recent_highs.append(bar["h"])
                if len(recent_highs) > TRAIL_LOOKBACK: recent_highs.pop(0)
                if is_v12 and sig.get("be_moved") and len(recent_lows) >= TRAIL_LOOKBACK:
                    buf = trail_buffer(atr_ref)
                    if side == "LONG":
                        t = min(recent_lows) - buf
                        if t > sl: sig["sl"] = t; sl = t; sig["trail_active"] = True
                    else:
                        t = max(recent_highs) + buf
                        if t < sl: sig["sl"] = t; sl = t; sig["trail_active"] = True
                bar_up = bar["c"] >= bar["o"]
                if side == "LONG":
                    if bar_up:
                        if not tp1_done and bar["h"] >= tp1:
                            if full_close:
                                hit = "TP1_FULL"; hit_exit = tp1; break
                            sig["tp1_hit"] = True; sig["tp1_hit_at"] = now.isoformat()
                            sig["sl"] = max(sig["sl"], entry)
                            sig["sl_moved_to_be"] = True; sig["be_moved"] = True
                            sl = sig["sl"]; tp1_done = True
                            tp1_events.append(dict(sig))
                        if tp1_done and bar["h"] >= tp2:
                            hit = "TP2"; hit_exit = tp2; break
                        if bar["l"] <= sl:
                            hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                            hit_exit = sl; break
                    else:
                        if bar["l"] <= sl:
                            hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                            hit_exit = sl; break
                        if not tp1_done and bar["h"] >= tp1:
                            if full_close:
                                hit = "TP1_FULL"; hit_exit = tp1; break
                            sig["tp1_hit"] = True; sig["tp1_hit_at"] = now.isoformat()
                            sig["sl"] = max(sig["sl"], entry)
                            sig["sl_moved_to_be"] = True; sig["be_moved"] = True
                            sl = sig["sl"]; tp1_done = True
                            tp1_events.append(dict(sig))
                        if tp1_done and bar["h"] >= tp2:
                            hit = "TP2"; hit_exit = tp2; break
                else:
                    if not bar_up:
                        if not tp1_done and bar["l"] <= tp1:
                            if full_close:
                                hit = "TP1_FULL"; hit_exit = tp1; break
                            sig["tp1_hit"] = True; sig["tp1_hit_at"] = now.isoformat()
                            sig["sl"] = min(sig["sl"], entry)
                            sig["sl_moved_to_be"] = True; sig["be_moved"] = True
                            sl = sig["sl"]; tp1_done = True
                            tp1_events.append(dict(sig))
                        if tp1_done and bar["l"] <= tp2:
                            hit = "TP2"; hit_exit = tp2; break
                        if bar["h"] >= sl:
                            hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                            hit_exit = sl; break
                    else:
                        if bar["h"] >= sl:
                            hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                            hit_exit = sl; break
                        if not tp1_done and bar["l"] <= tp1:
                            if full_close:
                                hit = "TP1_FULL"; hit_exit = tp1; break
                            sig["tp1_hit"] = True; sig["tp1_hit_at"] = now.isoformat()
                            sig["sl"] = min(sig["sl"], entry)
                            sig["sl_moved_to_be"] = True; sig["be_moved"] = True
                            sl = sig["sl"]; tp1_done = True
                            tp1_events.append(dict(sig))
                        if tp1_done and bar["l"] <= tp2:
                            hit = "TP2"; hit_exit = tp2; break
                sig["checked_until_ts"] = bar["t"] + M15_BAR_SECONDS
        if is_v12 and hit is None:
            if not sig.get("be_moved"):
                if side == "LONG" and price >= entry + be_trigger:
                    sig["sl"] = entry; sig["be_moved"] = True
                    sig["sl_moved_to_be"] = True; sl = entry
                elif side == "SHORT" and price <= entry - be_trigger:
                    sig["sl"] = entry; sig["be_moved"] = True
                    sig["sl_moved_to_be"] = True; sl = entry
            if sig.get("be_moved") and len(recent_lows) >= TRAIL_LOOKBACK:
                buf = trail_buffer(atr_ref)
                if side == "LONG":
                    t = min(recent_lows) - buf
                    if t > sl: sig["sl"] = t; sl = t; sig["trail_active"] = True
                else:
                    t = max(recent_highs) + buf
                    if t < sl: sig["sl"] = t; sl = t; sig["trail_active"] = True
        if hit is None:
            if side == "LONG":
                if price <= sl:
                    hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                    hit_exit = sl
                elif price >= tp2 and not full_close: hit = "TP2"; hit_exit = tp2
                elif price >= tp1 and not tp1_done:
                    if full_close: hit = "TP1_FULL"; hit_exit = tp1
                    else: hit = "TP1"
            else:
                if price >= sl:
                    hit = "SL" if not sig.get("be_moved") else "TRAIL_STOP"
                    hit_exit = sl
                elif price <= tp2 and not full_close: hit = "TP2"; hit_exit = tp2
                elif price <= tp1 and not tp1_done:
                    if full_close: hit = "TP1_FULL"; hit_exit = tp1
                    else: hit = "TP1"
        if hit in ("SL", "TP2", "TP1_FULL", "TRAIL_STOP"):
            _resolve_sig(sig, hit, hit_exit, tp2, entry, sl, risk, now, age, tp1_done)
            # v13 PATCH C: shadow outcome
            if sig.get("shadow_sl") is not None and bars:
                sh_out, sh_exit = _simulate_shadow(
                    entry, side, sig["shadow_sl"], tp1, tp2, bars, created_ts)
                sig["shadow_exit"] = sh_exit
                res = sig.get("result")
                if res in ("WIN", "BREAKEVEN"):
                    sig["shadow_outcome"] = "irrelevant"
                elif res == "LOSS":
                    if sh_out == "shadow_tp1":
                        sig["shadow_outcome"] = "clamp_cost"
                    elif sh_out == "shadow_sl":
                        sig["shadow_outcome"] = "clamp_saved"
                    else:
                        sig["shadow_outcome"] = sh_out
                else:
                    sig["shadow_outcome"] = sh_out
            resolved.append(sig)
        elif expired_now:
            if tp1_done:
                rr = (price - entry)/risk if side == "LONG" else (entry - price)/risk
                pips = round((0.5 + 0.5 * rr) * risk / PIP, 1)
            else:
                pips = 0.0
            sig.update({"result": "EXPIRED", "exit_price": price, "pips": pips,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        elif hit == "TP1":
            sig["tp1_hit"] = True; sig["tp1_hit_at"] = now.isoformat()
            sig["sl"] = max(sig["sl"], entry) if side == "LONG" else min(sig["sl"], entry)
            sig["sl_moved_to_be"] = True; sig["be_moved"] = True
            tp1_events.append(dict(sig))
            print(f"[spot] {sig.get('id','?')} TP1 @ {tp1:.2f}")
            still.append(sig)
        else:
            still.append(sig)
    for sig in resolved:
        st["history"].append(sig)
        r = sig["result"]
        if r in ("WIN", "LOSS", "EXPIRED", "BREAKEVEN"):
            key = {"WIN":"wins","LOSS":"losses","EXPIRED":"expired","BREAKEVEN":"breakeven"}[r]
            st["stats"][key] += 1
        st["stats"]["total"] += 1
        st["stats"]["total_pips"] = round(st["stats"]["total_pips"] + sig.get("pips", 0), 1)
    st["history"] = st["history"][-100:]
    return resolved, still, tp1_events


def filter_cooldown(cands, st):
    if len(st["open_signals"]) >= MAX_OPEN_SIGNALS:
        if cands:
            for name, emoji, sig in cands:
                _miss(sig["side"], name, "open_cap",
                      f"already {len(st['open_signals'])} open (max {MAX_OPEN_SIGNALS})",
                      price=sig.get("entry"))
        else:
            _miss("—", "FILTER", "open_cap",
                  f"already {len(st['open_signals'])} open (max {MAX_OPEN_SIGNALS})")
        return []
    out = []; seen = set()
    open_sides = set(s["side"] for s in st["open_signals"])
    for name, emoji, sig in cands:
        k = (sig["side"], round(sig["entry"], 1))
        if k in seen:
            _miss(sig["side"], name, "duplicate",
                  f"same entry {sig['entry']:.1f}", price=sig["entry"]); continue
        if sig["side"] in open_sides:
            _miss(sig["side"], name, "same_side_open",
                  "already have this side open", price=sig["entry"]); continue
        if open_sides and sig["side"] not in open_sides:
            _miss(sig["side"], name, "side_locked",
                  f"opposite side ({list(open_sides)[0]}) open",
                  price=sig["entry"]); continue
        seen.add(k); out.append((name, emoji, sig))
    def _max_sl(s):
        a = s.get("atr_used", 10.0)
        return max(MAX_SL_PIPS, min(MAX_SL_PIPS_HARD,
                                    MAX_SL_ATR_MULT * a / PIP))
    kept = []
    for c in out:
        cap = _max_sl(c[2])
        if c[2]["risk"] / PIP <= cap:
            kept.append(c)
        else:
            _miss(c[2]["side"], c[0], "sl_cap",
                  f"SL {c[2]['risk']/PIP:.0f}p > {cap:.0f}p cap",
                  price=c[2].get("entry"))
    out = kept
    if not out: return []
    sides = set(c[2]["side"] for c in out)
    def sc(c):
        s = 200 - c[2]["risk"] / PIP
        w = c[2]["why"].lower()
        if "compression" in w: s += 15
        if "base" in w: s += 15
        if "trendline" in w: s += 10
        if "confluence" in w: s += 20
        if "trend cont" in w or "3-bar cont" in w: s += 12
        if "s/r" in w or "break" in w: s += 10
        if "extreme" in w or "counter-bias" in w: s += 20
        return s
    if len(sides) > 1:
        return [max(out, key=sc)]
    out.sort(key=sc, reverse=True)
    if len(out) > 1:
        for c in out[1:]:
            _miss(c[2]["side"], c[0], "picked_higher",
                  f"lost to {out[0][0]} (score {int(sc(out[0]))} vs {int(sc(c))})",
                  price=c[2].get("entry"))
    return out[:1]


# ==================== FORMAT ====================
def fmt_signal(sig, notes=None):
    pips = sig["risk"] / PIP
    arrow = "🟢 BUY" if sig["side"] == "LONG" else "🔴 SELL"
    grade = sig.get("grade", "?")
    badge = {"A": "🏆 A", "B": "⚠️ B", "C": "🟡 C", "D": "⚪ D"}.get(grade, grade)
    if sig.get("sl_clamped_from"):
        sl_desc = f"clamped {sig['sl_clamped_from']:.0f}p→{pips:.0f}p"
    else:
        sl_desc = "structure"
    if sig.get("tp1_full_close"):
        tp_lines = f" TP1: {sig['tp1']:.2f} ({sig.get('tp1_r',1.0):.1f}R · 100%) — full close\n"
    else:
        tp_lines = (f" TP1: {sig['tp1']:.2f} ({sig.get('tp1_r',1.0):.1f}R · 50%) + SL→BE\n"
                    f" TP2: {sig['tp2']:.2f} ({sig.get('tp2_r',2.0):.1f}R · trail)\n")
    if ENABLE_PRE_TP1_BE:
        be_pips = sig.get("be_trigger_pips", BE_TRIGGER_PIPS)
        manage = f"BE@+{be_pips:.0f}p → 5-bar trail"
    else:
        manage = "SL→BE after TP1 · 5-bar trail after TP1"
    bias_line = ""
    bs = sig.get("bias_snapshot")
    if bs:
        parts = []
        for k in ("m15", "h1", "h4", "d1"):
            v = bs.get(k)
            if v is not None:
                tf = {"m15": "M15", "h1": "H1", "h4": "H4", "d1": "D1"}[k]
                parts.append(f"{tf} {bias_word(v)} {v:+.2f}")
        extras = []
        m5 = bs.get("m5")
        if m5: extras.append(f"M5 {m5}")
        adx = bs.get("adx")
        if adx is not None: extras.append(f"ADX {adx:.0f} ({adx_zone(adx)})")
        if parts:
            bias_line = "\n Bias: " + " · ".join(parts)
            if extras: bias_line += " · " + " · ".join(extras)
    return (f"{arrow} @ {sig['entry']:.2f} [{badge} · {sig.get('score','?')}]\n"
            f" SL: {sig['sl']:.2f} ({pips:.0f}p / ${sig['risk']:.2f}) · {sl_desc}\n"
            f"{tp_lines}"
            f" Why: {sig['why']}\n"
            f" Manage: {manage}\n"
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


def fmt_tp1_event(t):
    arr = "🟢 BUY" if t["side"] == "LONG" else "🔴 SELL"
    half = t["risk"] / PIP / 2
    return (f"🟡 TP1 — 50% Closed · SL→BE\n"
            f" ✅ {arr} @ {t['entry']:.2f} → {t['tp1']:.2f}\n"
            f" Banked +{half:.0f} pips · TP2 {t['tp2']:.2f} (trailing)")


def send_tg(text):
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
    try:
        requests.post(f"https://api.telegram.org/bot{os.environ[tk]}/sendMessage",
                      data={"chat_id": os.environ[ck], "text": text}, timeout=15)
    except Exception as e:
        print(f"[tg] {e}")


# ==================== HEARTBEAT ====================
def build_heartbeat(st, spot, m, hh, h4s, dd, news_ok, news_event, news_events,
                    dxy, vol, now, now_pkt, regime_val, long_ok, short_ok,
                    live_src=None, m5_regime=None):
    has_open = len(st["open_signals"]) > 0
    spot_stale = "(last close)" if (live_src and "close" in str(live_src).lower()) else ""
    lines = [f"{'🔓' if has_open else '⏸'} GOLD — {'Active' if has_open else 'No position'}",
             f"⏰ {now_pkt}",
             f"💰 Spot: {spot:.2f} {spot_stale}".strip(), "",
             "📊 Market:",
             f" H1 RSI {hh['rsi']:.0f} ({rsi_zone(hh['rsi'])}) "
             f"· ATR ${hh['atr']:.2f} "
             f"· ADX {regime_val:.0f} ({adx_zone(regime_val)})"]
    if m5_regime:
        arrow = {"UP": "⬆️", "DOWN": "⬇️"}.get(m5_regime["state"], "➖")
        tag = f" {m5_regime['choch']}" if m5_regime.get("choch") else ""
        lines.append(f" M5: {arrow} {m5_regime['state']}{tag} · {m5_regime['reason'][:60]}")
    bp = []
    if m: bp.append(f"M15 {bias_word(m['bias'])} {m['bias']:+.2f}")
    bp.append(f"H1 {bias_word(hh['bias'])} {hh['bias']:+.2f}")
    bp.append(f"H4 {bias_word(h4s['bias'])} {h4s['bias']:+.2f}")
    bp.append(f"D1 {bias_word(dd['bias'])} {dd['bias']:+.2f}")
    lines.append(" Bias: " + " · ".join(bp))
    gate_parts = []
    if long_ok: gate_parts.append("🟢LONG")
    if short_ok: gate_parts.append("🔴SHORT")
    if not gate_parts: gate_parts.append("⏸neutral")
    lines.append(f" Dir gate: {' · '.join(gate_parts)}")
    lines.append("")
    lines.append("🔍 Filters:")
    lines.append(f" News: {format_news(news_ok, news_event, news_events, now)}")
    lines.append(f" DXY 4h: {dxy_label(dxy)}")
    lines.append(f" Volume: {volume_label(vol)}")
    if live_src:
        deg = "" if str(live_src).startswith("Deriv") else " ⚠️ DEGRADED"
        lines.append(f" Source: {live_src}{deg}")
    lines.append("")
    if st["open_signals"]:
        lines.append(f"🔓 OPEN ({len(st['open_signals'])})")
        for s in st["open_signals"]:
            arr = "🟢" if s["side"] == "LONG" else "🔴"
            pnl = (spot - s["entry"])/PIP if s["side"] == "LONG" else (s["entry"] - spot)/PIP
            tag = ""
            if s.get("trail_active"): tag = " · 📈 trailing"
            elif s.get("be_moved"): tag = " · BE✓"
            be_pips = s.get("be_trigger_pips", BE_TRIGGER_PIPS)
            if ENABLE_PRE_TP1_BE:
                be_info = f" · BE@+{be_pips:.0f}p"
            else:
                be_info = " · SL→BE@TP1"
            clamp_tag = f" (clamp {s['sl_clamped_from']:.0f}p)" if s.get("sl_clamped_from") else ""
            risk_pips = s.get("risk", 0) / PIP
            lines.append(f" · {arr} {s['side']} @ {s['entry']:.2f} "
                         f"[{s.get('grade','?')}] · {risk_pips:.0f}p risk"
                         f"{be_info}{clamp_tag}{tag}")
            sl_note = " (BE)" if s.get("be_moved") else ""
            lines.append(f"   SL {s['sl']:.2f}{sl_note} · TP1 {s['tp1']:.2f} · TP2 {s['tp2']:.2f}")
            lines.append(f"   Now {spot:.2f} → {pnl:+.0f} pips")
    else:
        lines.append("🔓 OPEN: 0")
    stats = fmt_stats(st)
    if stats: lines.append(""); lines.append(stats)
    return "\n".join(lines)


# ==================== MAIN ====================
def main():
    _NEAR_MISSES.clear()
    print(f"=== agent.py v{STRATEGY_V} · Journal + Data-Gap Fix + Shadow SL ===")
    if not HAS_JOURNAL:
        print("[journal] DISABLED — journal.py not in folder")
    now = datetime.datetime.now(UTC)
    now_pkt = now.astimezone(PKT).strftime("%Y-%m-%d %H:%M PKT")
    if not is_market_open(now):
        print(f"[skip] market closed"); return
    st = load_state()
    h1, h4, d1r, core_src = derive_core_tfs()
    if not h1 or not h4 or not d1r or len(h1) < 100 or len(d1r) < 10:
        if should_notify_abort(st, "core_fail", now):
            send_tg("🚨 GOLD ABORT\nCore TFs failed.")
        save_state(st); return
    fresh, stale = check_h1_staleness(h1, now)
    if not fresh:
        print(f"[stale] {stale}")
        if should_notify_abort(st, "h1_stale", now):
            send_tg(f"⏸ GOLD stale\n{stale}")
        save_state(st); return
    live_p, live_src = get_live_quote()
    if live_p is None:
        live_p = h1[-1]["c"]; live_src = f"{core_src}(close)"
    print(f"[live] {live_p:.2f} from {live_src}")
    # v13 PATCH B: data source health
    data_degraded = not (str(core_src or "").startswith("Deriv")
                         and str(live_src or "").startswith("Deriv"))
    if data_degraded:
        print(f"[data] ⚠️ DEGRADED core={core_src} live={live_src}")
    h1_close = h1[-1]["c"]
    ref_atr = _h1_atr_bars(h1, 14)
    ok, gap, thr, reason = check_gap(live_p, h1_close, ref_atr)
    if not ok:
        if should_notify_abort(st, "gap", now):
            send_tg(f"⚠️ ABORT — {reason}")
        save_state(st); return
    print(f"[data] gap ${gap:.2f} (thr ${thr:.2f}) · core_src={core_src}")
    m15, _ = derive_m15()
    m30, _ = derive_m30()
    m5, _ = derive_m5()
    print(f"[tfs] M5={len(m5) if m5 else 0} M15={len(m15) if m15 else 0} "
          f"M30={len(m30) if m30 else 0} H1={len(h1)}")
    S = {"m15": state(m15, "M15") if m15 and len(m15) >= 60 else None,
         "m30": state(m30, "M30") if m30 and len(m30) >= 60 else None,
         "h1": state(h1, "H1"),
         "h4": state(h4, "H4"),
         "d1": state(d1r, "D1")}
    if not (S["h1"] and S["h4"] and S["d1"]):
        if should_notify_abort(st, "state_fail", now):
            send_tg("🚨 GOLD ABORT\nState failed.")
        save_state(st); return
    m = S["m15"]; hh = S["h1"]; h4s = S["h4"]; dd = S["d1"]
    for tf in (m, hh, h4s, dd):
        if tf is not None: tf["price"] = live_p
    spot = live_p
    regime_val = compute_adx(h1, 14)
    regime_ok = regime_val >= ADX_CHOP
    print(f"[regime] H1 ADX {regime_val:.0f} ({adx_zone(regime_val)}) → "
          f"{'TREND' if regime_ok else 'CHOP → alts active'}")

    long_ok_h4, short_ok_h4 = get_direction(h4s)
    m5_regime = detect_m5_regime(m5)
    m5_override = apply_m5_override(long_ok_h4, short_ok_h4, m5_regime)
    long_ok  = m5_override["long_ok"]
    short_ok = m5_override["short_ok"]
    fade_side = None
    if m5_override["fade_short"]: fade_side = "SHORT"
    if m5_override["fade_long"]:  fade_side = "LONG"
    print(f"[dir] H4 gate · LONG={long_ok_h4} SHORT={short_ok_h4} "
          f"→ final LONG={long_ok} SHORT={short_ok}")
    print(f"[m5] state={m5_regime['state']} choch={m5_regime['choch']} "
          f"score bull={m5_regime['bull_pts']}/bear={m5_regime['bear_pts']} "
          f"· {m5_regime['reason']}")
    if m5_override["block_reason"]:
        print(f"[m5] 🚫 BLOCK — {m5_override['block_reason']}")
    if fade_side and not m5_override.get("block_reason"):
        flip = "SHORT" if fade_side == "SHORT" else "LONG"
        was = short_ok_h4 if flip == "SHORT" else long_ok_h4
        if not was:
            print(f"[m5] ✅ {flip} UNLOCKED via M5 {m5_regime['state']} "
                  f"(H4 was closed)")
        print(f"[m5] 🎯 FADE MODE — {fade_side} pullbacks/rejects only")

    news_events = fetch_news_events()
    news_ok, news_event = check_news_blackout(now, news_events)
    dxy_change = fetch_dxy_4h_change()
    volume_ratio = fetch_gc_volume_ratio()
    m15_bears = m15_bulls = 0
    if m and m.get("_bars") and len(m["_bars"]) >= 4:
        last3 = m["_bars"][-4:-1]
        m15_bulls = sum(1 for b in last3 if b["c"] >= b["o"])
        m15_bears = 3 - m15_bulls
    ctx = {"news_ok": news_ok, "news_event": news_event,
           "dxy_change_4h": dxy_change, "volume_ratio": volume_ratio,
           "d1_bias": dd["bias"],
           "m15_bears": m15_bears, "m15_bulls": m15_bulls,
           "m5_state": m5_regime["state"],
           "m5_choch": m5_regime["choch"],
           "fade_side": fade_side}
    print(f"[filters] news={format_news(news_ok, news_event, news_events, now)} "
          f"vol={volume_label(volume_ratio)} dxy={dxy_label(dxy_change)}")

    diag_finders(m5, m30, m, hh, spot, long_ok, short_ok, dd)

    m15_bars = m["_bars"] if m else None
    resolved, still, tp1_events = check_open_signals(st, spot, now, bars=m15_bars)
    st["open_signals"] = still
    for r in resolved:
        print(f"[result] {r['result']} {r['side']} @ {r['entry']:.2f} → "
              f"{r['exit_price']:.2f} ({r['pips']:+.0f} pips)")
        # v13: journal log
        if HAS_JOURNAL and JOURNAL_ENABLED:
            try:
                bs = r.get("bias_snapshot") or {}
                notes_parts = list(str(n) for n in (r.get("filter_notes") or [])[:3])
                if r.get("feed_drift"):
                    notes_parts.append(f"drift={r['feed_drift']}")
                if r.get("data_gap"):
                    notes_parts.append("data_gap")
                _j_log_trade({
                    "trade_id": r.get("id", ""),
                    "ts_open": r.get("created_at", ""),
                    "ts_close": r.get("closed_at", ""),
                    "symbol": "GOLD",
                    "setup": r.get("kind", ""),
                    "grade": r.get("grade", ""),
                    "score": r.get("score", ""),
                    "direction": r.get("side", ""),
                    "entry_expected": round(r.get("entry", 0) or 0, 2),
                    "entry_actual": round(r.get("entry", 0) or 0, 2),
                    "slippage_pips": 0,
                    "sl": round(r.get("sl_initial", r.get("sl", 0)) or 0, 2),
                    "tp1": round(r.get("tp1", 0) or 0, 2),
                    "tp2": round(r.get("tp2", 0) or 0, 2),
                    "sl_struct_pips": r.get("sl_struct_pips", ""),
                    "sl_final_pips": r.get("sl_pips", ""),
                    "atr_pips": r.get("atr_pips", ""),
                    "shadow_sl_pips": r.get("shadow_sl_pips", ""),
                    "shadow_outcome": r.get("shadow_outcome", ""),
                    "shadow_exit": r.get("shadow_exit", ""),
                    "vol_x": r.get("volume_at_entry", ""),
                    "adx_h1": bs.get("adx", ""),
                    "d1_bias": bs.get("d1", ""),
                    "h4_bias": bs.get("h4", ""),
                    "m15_bias": bs.get("m15", ""),
                    "data_source": live_src,
                    "data_degraded": data_degraded,
                    "exit_reason": r.get("result", ""),
                    "pips": r.get("pips", 0),
                    "risk_usd": round(r.get("risk", 0) or 0, 2),
                    "hold_min": round((r.get("age_hours", 0) or 0) * 60),
                    "notes": " | ".join(notes_parts)[:200],
                })
            except Exception as e:
                print(f"[journal] trade log err: {e}")

    # v13: resolve matured blocked entries
    if HAS_JOURNAL and JOURNAL_ENABLED and m15:
        try:
            n = _j_resolve_pending(m15, now)
            if n: print(f"[journal] resolved {n} blocked")
        except Exception as e:
            print(f"[journal] resolve err: {e}")

    gate = (circuit_breaker(st, now)
            or recent_loss_cooldown(st, now, fade_side=fade_side,
                                    long_ok=long_ok, short_ok=short_ok))

    cands = []
    if gate:
        print(f"[scan] blocked — {gate}")
        _miss("—", "ALL", "scan_blocked", gate)
    else:
        if m5 and m:
            probe("💥 COMPRESSION", find_compression_breakout,
                  (m5, h4s), {}, long_ok, short_ok,
                  lambda s, w, t: build("scalp", m, s, w,
                                       ref_atr=m["atr"],
                                       struct_bars=m15_bars, target_hint=t,
                                       finder="💥 COMPRESSION"),
                  cands)
        if m30 and S["m30"]:
            probe("🏛 BASE", find_base_breakout,
                  (m30, h4s), {}, long_ok, short_ok,
                  lambda s, w, t: build("intraday", S["m30"], s, w,
                                       ref_atr=S["m30"]["atr"],
                                       struct_bars=m30, target_hint=t,
                                       finder="🏛 BASE"),
                  cands)
        if m15 and m:
            probe("📏 TRENDLINE", find_trendline_break,
                  (m15, h4s), {}, long_ok, short_ok,
                  lambda s, w, t: build("intraday", m, s, w,
                                       struct_bars=m15_bars, target_hint=t,
                                       finder="📏 TRENDLINE"),
                  cands)
            probe("📈 TREND CONT", find_trend_continuation,
                  (m, dd), {}, long_ok, short_ok,
                  lambda s, w, t: build("scalp", m, s, w,
                                       struct_bars=m15_bars,
                                       finder="📈 TREND CONT"),
                  cands)
            probe("🧱 S/R BREAK", find_sr_break,
                  (m, dd), {}, long_ok, short_ok,
                  lambda s, w, t: build("scalp", m, s, w,
                                       struct_bars=m15_bars,
                                       finder="🧱 S/R BREAK"),
                  cands)
        if m:
            probe("⚡ SCALP", find_scalp,
                  (m, hh, h4s, dd), {}, long_ok, short_ok,
                  lambda s, w, t: build("scalp", m, s, w,
                                       struct_bars=m15_bars,
                                       finder="⚡ SCALP"),
                  cands)
        probe("🎯 INTRADAY", find_intraday,
              (hh, h4s, dd), {}, long_ok, short_ok,
              lambda s, w, t: build("intraday", hh, s, w,
                                   struct_bars=h1,
                                   finder="🎯 INTRADAY"),
              cands)
        if m:
            for side, why in find_reversal(m, hh, h4s, dd):
                b = build("reversal", m, side, why, ref_atr=hh["atr"],
                          struct_bars=m15_bars, bypass_rsi_cap=True,
                          finder="🔄 REVERSAL")
                if b: cands.append(("🔄 REVERSAL", "·", b))
        print(f"[scan] candidates={len(cands)}")

    found = filter_cooldown(cands, st) if cands else []
    found = filter_fade_mode(found, fade_side)
    found = filter_weak_breakout(found, volume_ratio)
    if fade_side:
        print(f"[filter] after fade+weak-vol filter={len(found)}")
    else:
        print(f"[filter] after filter={len(found)}")

    graded = []
    for name, emoji, sig in found:
        g, sc, notes = grade_signal(sig, ctx, h1_close=h1_close, ref_atr=hh["atr"])
        sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
        print(f"[grade] {name}: {g} ({sc}) {notes}")
        graded.append((name, emoji, sig, g))
        if g in ("C", "D"):
            _miss(sig["side"], name, f"grade_{g}",
                  f"score {sc} — {' | '.join(notes) if notes else 'no notes'}",
                  price=sig.get("entry"))

    to_fire = [(n, e, s) for n, e, s, g in graded if g in ("A", "B")]
    c_blocked = [(n, e, s, g) for n, e, s, g in graded if g in ("C", "D")]
    for name, emoji, sig, g in c_blocked:
        shadow_log(sig, sig.get("filter_notes"), now)
    fired_ids = []
    if to_fire:
        for name, emoji, sig in to_fire:
            apply_tp_policy(sig, ctx)
            sig["bias_snapshot"] = {
                "m15": m["bias"] if m else None,
                "h1": hh["bias"], "h4": h4s["bias"], "d1": dd["bias"],
                "adx": round(regime_val, 1),
                "m5": m5_regime["state"],
            }
            sid = f"{sig['side'][0]}{now.strftime('%Y%m%d%H%M%S')}"
            st["open_signals"].append({
                **sig, "id": sid, "created_at": now.isoformat(),
                "max_hours": KIND_HOLD_HOURS.get(sig["kind"], MAX_HOURS_OPEN),
                "checked_until_ts": int(now.timestamp()),
                "volume_at_entry": volume_ratio,
            })
            fired_ids.append(sid)
            print(f"[fire] {name} {sig['side']} @ {sig['entry']:.2f} SL {sig['sl']:.2f}")
        # v13 PATCH D: feed drift (slippage proxy)
        if JOURNAL_ENABLED:
            try:
                drift = _check_feed_drift(spot)
                if drift:
                    print(f"[feed] drift pips {drift} (slippage proxy)")
                    for s in st["open_signals"]:
                        if s.get("id") in fired_ids:
                            s["feed_drift"] = drift
            except Exception as e:
                print(f"[feed] drift err: {e}")
    save_state(st)

    sections = []
    if to_fire:
        head = f"🥇 GOLD — {now_pkt}\nSpot: {spot:.2f}\nADX {regime_val:.0f} ({adx_zone(regime_val)})"
        bodies = [f"{n} [{s.get('grade','?')}]\n{fmt_signal(s, s.get('filter_notes'))}"
                  for n, e, s in to_fire]
        sections.append(f"{head}\n\n" + "\n\n".join(bodies))
    if tp1_events:
        sections.append("\n\n".join(fmt_tp1_event(t) for t in tp1_events))
    if resolved:
        sections.append(fmt_prev(resolved))

    print_near_miss_summary()

    # v13: register near-misses for outcome tracking
    if HAS_JOURNAL and JOURNAL_ENABLED:
        skip_stages = {"duplicate", "same_side_open", "side_locked",
                       "picked_higher", "open_cap"}
        registered = 0
        for nm in _NEAR_MISSES:
            if nm.get("price") is None: continue
            if nm["stage"] in skip_stages: continue
            try:
                _j_register_blocked(
                    setup=nm["finder"], direction=nm["side"],
                    entry_level=nm["price"], block_reason=nm["stage"],
                    vol_x=volume_ratio,
                    adx_h1=round(regime_val, 1),
                    rsi_h1=round(hh["rsi"], 1),
                    d1_bias=round(dd["bias"], 2),
                    data_source=live_src,
                    notes=nm["reason"][:150],
                )
                registered += 1
            except Exception as e:
                print(f"[journal] blocked err: {e}")
        if registered: print(f"[journal] registered {registered} blocked")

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
    nm_relevant = near_miss_is_relevant()
    parts_to_send = []
    sent_tag = []
    if sections:
        parts_to_send.extend(sections)
        if to_fire: sent_tag.append(f"signal×{len(to_fire)}")
        if tp1_events: sent_tag.append(f"TP1×{len(tp1_events)}")
        if resolved: sent_tag.append(f"result×{len(resolved)}")
        if should_hb:
            if nm_text and nm_relevant:
                parts_to_send.append(nm_text)
                st["last_near_miss"] = now.isoformat()
            parts_to_send.append(build_heartbeat(
                st, spot, m, hh, h4s, dd,
                news_ok, news_event, news_events,
                dxy_change, volume_ratio, now, now_pkt,
                regime_val, long_ok, short_ok,
                live_src=live_src, m5_regime=m5_regime))
            st["last_heartbeat"] = now.isoformat()
            sent_tag.append("heartbeat")
    elif should_hb:
        if nm_text and nm_relevant:
            parts_to_send.append(nm_text)
            st["last_near_miss"] = now.isoformat()
        parts_to_send.append(build_heartbeat(
            st, spot, m, hh, h4s, dd,
            news_ok, news_event, news_events,
            dxy_change, volume_ratio, now, now_pkt,
            regime_val, long_ok, short_ok,
            live_src=live_src, m5_regime=m5_regime))
        st["last_heartbeat"] = now.isoformat()
        sent_tag.append("heartbeat")
    elif nm_text and nm_relevant and should_send_near_miss(st, now):
        parts_to_send.append(nm_text)
        st["last_near_miss"] = now.isoformat()
        sent_tag.append("near-miss only")
    if not parts_to_send:
        wait_min = 0
        if last_hb:
            try:
                lt = datetime.datetime.fromisoformat(last_hb)
                if lt.tzinfo is None: lt = lt.replace(tzinfo=UTC)
                wait_min = max(0, int(HEARTBEAT_HOURS * 60 - (now - lt).total_seconds() / 60))
            except Exception:
                pass
        nm_wait = "n/a"
        lnn = st.get("last_near_miss")
        if lnn:
            try:
                lt2 = datetime.datetime.fromisoformat(lnn)
                if lt2.tzinfo is None: lt2 = lt2.replace(tzinfo=UTC)
                nm_wait = f"{max(0, int(NEAR_MISS_HOURS * 60 - (now - lt2).total_seconds() / 60))}min"
            except Exception:
                pass
        print(f"[quiet] no event · heartbeat in {wait_min}min · near-miss in {nm_wait}")
        save_state(st)
        return
    send_tg("\n\n".join(parts_to_send))
    save_state(st)
    print(f"→ sent ({' + '.join(sent_tag)})")


if __name__ == "__main__":
    main()
