#!/usr/bin/env python3
"""
agent.py v16.0.0 — Dual Engine (SMC + Quad Envelope)

WHAT'S NEW (v15.2 -> v16.0):
  - QE Engine: Quad Envelope (SMMA50 + Dev 0.423/0.763/0.783/0.823) on M15
  - 3 QE signals: Pullback (Dev2 touch + close), Fade (Dev4 rejection wick),
    Continuation (2 closes beyond Dev3+$4 buffer, body <1.8ATR, wick <30%,
    news-filtered)
  - HTF bias via H1 QE (close vs Dev2)
  - Confluence merge: same-side SMC+QE -> one `BOTH` signal (+15 score)
  - Per-system stats: SMC, QE, BOTH, Overall — tracked independently
  - Alert body shows SL/TP, system, type, news status
  - Heartbeat shows QE HTF bias, M15 ATR, last signal

PHILOSOPHY:
  SMC = structure (HTF POI + LTF MSS). QE = envelope pullbacks/fades/breakouts.
  Aligned signals (BOTH) weighted higher. Non-repainting, closed bars only.
"""

import os, json, datetime, requests
from collections import defaultdict

try:
    import websocket as ws_client
    HAS_WS = True
except ImportError:
    HAS_WS = False
    print("[deriv] websocket-client not installed — pip install websocket-client")
def _deriv_connect(url, timeout=15):
    """Deriv WS connect. USE_TOR=1 -> socks5 via 127.0.0.1:9050."""
    kw = {"timeout": timeout, "origin": "https://app.deriv.com"}
    if os.environ.get("USE_TOR", "0") == "1":
        kw.update({"http_proxy_host": "127.0.0.1",
                   "http_proxy_port": 9050,
                   "proxy_type": "socks5"})
    return ws_client.create_connection(url, **kw)
  
  def _deriv_connect(url, timeout=15):
    """Deriv WS connect. USE_TOR=1 -> socks5 via 127.0.0.1:9050."""
    kw = {"timeout": timeout, "origin": "https://app.deriv.com"}
    if os.environ.get("USE_TOR", "0") == "1":
        kw.update({"http_proxy_host": "127.0.0.1",
                   "http_proxy_port": 9050,
                   "proxy_type": "socks5"})
    return ws_client.create_connection(url, **kw)
    
UTC = datetime.timezone.utc
PKT = datetime.timezone(datetime.timedelta(hours=5))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
PIP = 0.10
STATE_FILE = "signal_state.json"
HEARTBEAT_HOURS = 1
NEWS_BUFFER_MIN = 30
DXY_CONFLICT_PCT = 0.4
M15_BAR_SECONDS = 900
M5_BAR_SECONDS = 300
H1_STALE_MIN = 90
FRI_CLOSE_UTC = 21.0
SUN_OPEN_UTC = 22.0
MAX_OPEN_SIGNALS = 1
MAX_CONSEC_LOSSES = 3
CIRCUIT_BREAKER_HOURS = 2
ABORT_DEDUP_MIN = 60
KIND_HOLD_HOURS = {"smc": 24, "breakout": 6, "smc_range": 12,
                   "pullback": 8, "fade": 6, "continuation": 8}
MAX_HOURS_OPEN = 24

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
MAX_POI_WIDTH_ATR = 2.0
POI_WIDTH_FLOOR_USD = 5.0
TRAIL_TRIGGER_PIPS = 100
TRAIL_M5_BARS = 10
TRAIL_BE_CUSHION = 0.30

# ===== QE constants =====
QE_MA_PERIOD = 50
QE_DEV1 = 0.423
QE_DEV2 = 0.763
QE_DEV3 = 0.783
QE_DEV4 = 0.823
QE_BREAKOUT_BUFFER = 4.0
QE_MAX_BODY_ATR = 1.8
QE_ATR_PERIOD = 14
QE_USE_NEWS_FILTER = True
QE_WICK_MAX_PCT = 30.0
QE_FADE_WICK_MULT = 1.5
QE_PB_SL_BUFFER_ATR = 0.30
QE_FADE_SL_BUFFER_ATR = 0.30
QE_CONT_SL_BUFFER_ATR = 0.40
QE_NEWS_HARD_BLOCK_MIN = 45
QE_ENABLE_PULLBACK = True
QE_ENABLE_FADE = True
QE_ENABLE_CONTINUATION = True
QE_MIN_SL_ATR = 0.30

STRATEGY_V = "16.0.0"
ADX_CHOP = 17.0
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
    if v > 0.5: return f"{v:+.2f}% (USD STRONG -> Gold bearish)"
    if v > 0.1: return f"{v:+.2f}% (USD firm -> Gold mild bearish)"
    if v < -0.5: return f"{v:+.2f}% (USD WEAK -> Gold bullish)"
    if v < -0.1: return f"{v:+.2f}% (USD soft -> Gold mild bullish)"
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
    _NEAR_MISSES.append({"side": side, "finder": finder, "stage": stage,
                         "reason": str(reason)[:200], "count": 1})

def print_near_miss_summary():
    if not _NEAR_MISSES:
        print("📋 NEAR-MISS: none — clean pass")
        return
    print(f"\n📋 NEAR-MISS SUMMARY ({len(_NEAR_MISSES)} unique)")
    by = defaultdict(list)
    for nm in _NEAR_MISSES: by[nm["stage"]].append(nm)
    for stage, items in by.items():
        print(f"  🚫 {stage} ({len(items)}):")
        for it in items[:3]:
            c = it.get("count", 1)
            s = f" (x{c})" if c > 1 else ""
            print(f"     · {it['side']:5s} {it['finder']}: {it['reason'][:90]}{s}")
    print()

def format_near_miss_summary(max_per=2, max_stages=5):
    if not _NEAR_MISSES: return ""
    by = defaultdict(list)
    for nm in _NEAR_MISSES: by[nm["stage"]].append(nm)
    lines = [f"📋 Near-Miss ({len(_NEAR_MISSES)} unique)"]
    for stage, items in list(by.items())[:max_stages]:
        lines.append(f" 🚫 {stage} ({len(items)})")
        for it in items[:max_per]:
            lines.append(f"   · {it['side']} {it['finder']}: {it['reason'][:70]}")
    return "\n".join(lines)


# ==================== DERIV / DATA ====================
def is_market_open(dt=None):
    dt = dt or datetime.datetime.now(UTC)
    wd = dt.weekday(); h = dt.hour + dt.minute / 60.0
    if wd == 5: return False
    if wd == 6: return h >= SUN_OPEN_UTC
    if wd == 4: return h < FRI_CLOSE_UTC
    return True


def fetch_deriv(interval_name, count=500, retries=4):
    if not HAS_WS: return []
        if not HAS_WS: return []
    ck = (interval_name, count)
    if ck in _DERIV_CACHE: return _DERIV_CACHE[ck]
    gran = _DERIV_GRAN.get(interval_name)
    if not gran: return []
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    for attempt in range(retries):
        try:
            ws = _deriv_connect(url)
            ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                               "adjust_start_time": 1, "count": min(count, 5000),
                               "end": end, "granularity": gran, "style": "candles"}))
            rows = []
            for _ in range(10):
                data = json.loads(ws.recv())
                if "candles" in data:
                    rows = [{"t": int(c["epoch"]), "o": float(c["open"]),
                             "h": float(c["high"]), "l": float(c["low"]),
                             "c": float(c["close"])} for c in data["candles"]]
                    break
                if "error" in data:
                    print(f"[deriv:{interval_name}] {data['error'].get('message','?')}")
                    break
            ws.close()
            if rows:
                _DERIV_CACHE[ck] = rows
                print(f"[deriv] {interval_name} · {len(rows)} bars")
                return rows
        except Exception as e:
            print(f"[deriv] {interval_name} #{attempt+1}/{retries} {type(e).__name__}")
    return []
  

def fetch_deriv_tick():
    if not HAS_WS: return None
    app_id = os.environ.get("DERIV_APP_ID", "1089")
    url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
    end = int(datetime.datetime.now(UTC).timestamp())
    try:
        ws = _deriv_connect(url)
        ws.send(json.dumps({"ticks_history": _DERIV_SYMBOL,
                           "style": "ticks", "count": 1, "end": end}))
        for _ in range(5):
            data = json.loads(ws.recv())
            prices = (data.get("history") or {}).get("prices") or []
            if prices:
                ws.close(); return float(prices[-1])
            if "error" in data: break
        ws.close()
    except Exception: pass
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
    except Exception: return []
    if j.get("status") == "error" or "values" not in j: return []
    rows = []
    for v in j["values"]:
        try:
            ds = v["datetime"]
            fmt = "%Y-%m-%d %H:%M:%S" if " " in ds else "%Y-%m-%d"
            dt = datetime.datetime.strptime(ds, fmt).replace(tzinfo=UTC)
            rows.append({"t": int(dt.timestamp()), "o": float(v["open"]),
                         "h": float(v["high"]), "l": float(v["low"]),
                         "c": float(v["close"])})
        except Exception: continue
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
        if k not in b: b[k] = dict(r)
        else:
            b[k]["h"] = max(b[k]["h"], r["h"])
            b[k]["l"] = min(b[k]["l"], r["l"])
            b[k]["c"] = r["c"]
    return [b[k] for k in sorted(b)]


def derive_core_tfs():
    raw = fetch_deriv("1h", 5000)
    if raw and len(raw) >= 2000:
        rc = closed_only(raw, 1.0)
        return rc[-500:], bucketed(rc, 4), bucketed(rc, 24), f"Deriv 1h ({len(rc)})"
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
    td = {"5m": "5min", "15m": "15min", "30m": "30min"}
    hours = {"5m": 5/60, "15m": 0.25, "30m": 0.5}[name]
    raw = fetch_deriv(name, 500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"Deriv {name}"
    raw = fetch_twelvedata(td[name], 500)
    if raw and len(raw) >= min_bars:
        return closed_only(raw, hours)[-500:], f"TwelveData {td[name]}"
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
        except Exception: pass
    for n, url in [
        ("XAUUSD=X", "https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD=X?interval=1m&range=1d"),
        ("GC=F", "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1m&range=1d"),
    ]:
        try:
            r = requests.get(url, headers=UA, timeout=15)
            res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
            p = (res.get("meta") or {}).get("regularMarketPrice")
            if p: return float(p), n
        except Exception: continue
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
    seg = vals[-(n + 1):]; g = l = 0.0
    for i in range(1, len(seg)):
        d = seg[i] - seg[i - 1]
        if d > 0: g += d
        else: l -= d
    if l == 0: return 100.0
    return 100 - 100 / (1 + g / l)

def atr_last(hs, ls, cs, n=14):
    if len(cs) < n + 1: return 0.0
    trs = []
    for i in range(len(cs) - n, len(cs)):
        trs.append(max(hs[i] - ls[i], abs(hs[i] - cs[i-1]), abs(ls[i] - cs[i-1])))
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


def smma_series(vals, period):
    """Wilder's SMMA (MT5 MODE_SMMA). Seed = SMA of first `period`, then smoothing."""
    if len(vals) < period: return []
    out = []
    smma = sum(vals[:period]) / period
    out.append(smma)
    for v in vals[period:]:
        smma = (smma * (period - 1) + v) / period
        out.append(smma)
    return out


# ==================== QUAD ENVELOPE ENGINE ====================
def envelope_bars(bars, ma_period=QE_MA_PERIOD,
                  d1=QE_DEV1, d2=QE_DEV2, d3=QE_DEV3, d4=QE_DEV4):
    """
    Optimized for XAUUSD M15. Tight deviations (0.42%-0.82%) create a ~$15-30 zone.
    Non-repainting: returns one entry per CLOSED bar; caller uses env[-1] for Close[1].
    """
    if not bars or len(bars) < ma_period + 1: return []
    closes = [b["c"] for b in bars]
    smmas = smma_series(closes, ma_period)
    out = []
    for i, base in enumerate(smmas):
        bi = ma_period - 1 + i
        b = bars[bi]
        out.append({
            "t": b["t"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"],
            "base": base,
            "u1": base * (1 + d1/100), "l1": base * (1 - d1/100),
            "u2": base * (1 + d2/100), "l2": base * (1 - d2/100),
            "u3": base * (1 + d3/100), "l3": base * (1 - d3/100),
            "u4": base * (1 + d4/100), "l4": base * (1 - d4/100),
        })
    return out


def qe_htf_bias(h1_bars, ma_period=QE_MA_PERIOD, dev2=QE_DEV2):
    """HTF bias from H1 envelope — UPTREND if close > UpperDev2, DOWNTREND if close < LowerDev2."""
    env = envelope_bars(h1_bars, ma_period, d2=dev2)
    if not env: return "RANGE", None
    last = env[-1]
    if last["c"] > last["u2"]: return "UPTREND", last
    if last["c"] < last["l2"]: return "DOWNTREND", last
    return "RANGE", last


def qe_pullback_signal(m15_env, htf_bias):
    """Pullback: HTF trend + tag Dev2 + close reclaim."""
    if len(m15_env) < 2 or htf_bias == "RANGE": return None
    b = m15_env[-1]
    band_w = max(b["u2"] - b["l2"], 0.5)
    if htf_bias == "UPTREND":
        if b["l"] <= b["l2"] and b["c"] > b["l2"]:
            sl = b["l"] - QE_PB_SL_BUFFER_ATR * band_w
            tp = b["u3"]
            return {"side": "LONG", "qe_type": "pullback",
                    "entry": b["c"], "sl": sl, "tp": tp,
                    "why": (f"QE Pullback BUY: tag Dev2 low {b['l2']:.2f}, "
                            f"close {b['c']:.2f} reclaimed")}
    if htf_bias == "DOWNTREND":
        if b["h"] >= b["u2"] and b["c"] < b["u2"]:
            sl = b["h"] + QE_PB_SL_BUFFER_ATR * band_w
            tp = b["l3"]
            return {"side": "SHORT", "qe_type": "pullback",
                    "entry": b["c"], "sl": sl, "tp": tp,
                    "why": (f"QE Pullback SELL: tag Dev2 high {b['u2']:.2f}, "
                            f"close {b['c']:.2f} rejected")}
    return None


def qe_fade_signal(m15_env):
    """Fade at Dev4 outer band with wick >1.5x body."""
    if len(m15_env) < 2: return None
    b = m15_env[-1]
    body = abs(b["c"] - b["o"])
    if body <= 0: return None
    uw = b["h"] - max(b["c"], b["o"])
    lw = min(b["c"], b["o"]) - b["l"]
    band_w = max(b["u4"] - b["u3"], 0.5)
    if b["h"] >= b["u4"] and b["c"] < b["o"] and uw > body * QE_FADE_WICK_MULT:
        sl = b["h"] + QE_FADE_SL_BUFFER_ATR * band_w
        tp = b["l2"]
        return {"side": "SHORT", "qe_type": "fade",
                "entry": b["c"], "sl": sl, "tp": tp,
                "why": (f"QE Fade SELL: rejected Dev4 upper {b['u4']:.2f}, "
                        f"wick {uw/body:.1f}x body")}
    if b["l"] <= b["l4"] and b["c"] > b["o"] and lw > body * QE_FADE_WICK_MULT:
        sl = b["l"] - QE_FADE_SL_BUFFER_ATR * band_w
        tp = b["u2"]
        return {"side": "LONG", "qe_type": "fade",
                "entry": b["c"], "sl": sl, "tp": tp,
                "why": (f"QE Fade BUY: rejected Dev4 lower {b['l4']:.2f}, "
                        f"wick {lw/body:.1f}x body")}
    return None


def qe_news_gate(now, news_events, use_filter=True):
    """
    News Filter prevents false breakouts.
    Primary: hard-block if any high-impact event within ±45 min (calendar-based).
    Fallback: spec minute blocks 0-15 and 30-45 (only if calendar unreachable —
    NOTE: with */15 cron this fallback would over-block, hence calendar-first).
    """
    if not use_filter: return True, "filter off"
    if news_events is not None:
        for e in news_events:
            secs = (e["dt"] - now).total_seconds()
            if -QE_NEWS_HARD_BLOCK_MIN * 60 <= secs <= QE_NEWS_HARD_BLOCK_MIN * 60:
                m = int(secs / 60)
                return False, f"event '{e['title'][:18]}' T{m:+d}m"
        return True, "calendar clear (no event ±45m)"
    m = now.minute
    if (0 <= m <= 15) or (30 <= m <= 45):
        return False, f"minute {m} in [0,15]∪[30,45]"
    return True, "minute ok"


def qe_continuation_signal(m15_env, htf_bias, m15_atr, now, news_events,
                           breakout_buffer=QE_BREAKOUT_BUFFER,
                           max_body_atr=QE_MAX_BODY_ATR,
                           wick_max_pct=QE_WICK_MAX_PCT,
                           use_news=True):
    """
    News Filter prevents false breakouts: requires 2 closes beyond band + buffer,
    normal ATR body, and low wick. Do not use continuation signals during
    high-impact news. Fades are safer then.
    """
    if len(m15_env) < 3: return None, "need 3 bars"
    if m15_atr <= 0: return None, "ATR=0"

    b1 = m15_env[-1]
    b2 = m15_env[-2]
    body1 = abs(b1["c"] - b1["o"])
    rng1 = b1["h"] - b1["l"]
    if rng1 <= 0: return None, "zero range"
    uw1 = b1["h"] - max(b1["c"], b1["o"])
    lw1 = min(b1["c"], b1["o"]) - b1["l"]
    uw_pct = uw1 / rng1 * 100
    lw_pct = lw1 / rng1 * 100

    if use_news and QE_USE_NEWS_FILTER:
        ok, reason = qe_news_gate(now, news_events, True)
        if not ok: return None, f"NEWS BLOCK ({reason})"

    if htf_bias == "DOWNTREND":
        a = (b1["c"] < b1["l3"] - breakout_buffer and
             b2["c"] < b2["l3"] - breakout_buffer)
        bb = body1 < max_body_atr * m15_atr
        c = lw_pct < wick_max_pct
        f = b1["h"] < b1["l3"] - breakout_buffer / 2
        if a and bb and c and f:
            return {"side": "SHORT", "qe_type": "continuation",
                    "entry": b1["c"],
                    "sl": b1["h"] + QE_CONT_SL_BUFFER_ATR * m15_atr,
                    "tp": b1["c"] - 2.5 * m15_atr,
                    "why": (f"QE Cont SELL: 2 closes < Dev3-{breakout_buffer}$, "
                            f"body {body1/m15_atr:.2f}ATR, lwick {lw_pct:.0f}%")}, "ok"
        return None, f"SELL fail a={a} b={bb} c={c} f={f}"

    if htf_bias == "UPTREND":
        a = (b1["c"] > b1["u3"] + breakout_buffer and
             b2["c"] > b2["u3"] + breakout_buffer)
        bb = body1 < max_body_atr * m15_atr
        c = uw_pct < wick_max_pct
        f = b1["l"] > b1["u3"] + breakout_buffer / 2
        if a and bb and c and f:
            return {"side": "LONG", "qe_type": "continuation",
                    "entry": b1["c"],
                    "sl": b1["l"] - QE_CONT_SL_BUFFER_ATR * m15_atr,
                    "tp": b1["c"] + 2.5 * m15_atr,
                    "why": (f"QE Cont BUY: 2 closes > Dev3+{breakout_buffer}$, "
                            f"body {body1/m15_atr:.2f}ATR, uwick {uw_pct:.0f}%")}, "ok"
        return None, f"BUY fail a={a} b={bb} c={c} f={f}"

    return None, f"bias {htf_bias} blocks continuation"


def build_qe_sig(qe_setup, spot, atr_val):
    side = qe_setup["side"]
    entry = spot
    sl = qe_setup["sl"]; tp = qe_setup["tp"]
    risk = abs(entry - sl)
    if risk <= 0: return None
    if risk > MAX_SL_PIPS * PIP: return None
    if risk < QE_MIN_SL_ATR * atr_val: return None
    target = abs(tp - entry)
    if target <= 0: return None
    rr = target / risk
    if rr < MIN_RR: return None
    if rr > MAX_RR_CAP:
        tp = entry + MAX_RR_CAP * risk * (1 if side == "LONG" else -1)
        rr = MAX_RR_CAP
    return {
        "kind": qe_setup["qe_type"], "side": side,
        "entry": entry, "sl": sl, "sl_initial": sl,
        "tp1": tp, "tp2": tp, "risk": risk,
        "why": qe_setup["why"], "tp_display": tp,
        "atr_used": atr_val, "tf": "M15",
        "hold": KIND_HOLD_HOURS.get(qe_setup["qe_type"], 8),
        "sl_pips": round(risk/PIP, 1), "rr": round(rr, 2),
        "strategy_v": STRATEGY_V,
        "system": "QE", "qe_type": qe_setup["qe_type"],
        "poi_count": 0, "pois_summary": "—",
        "mss_level": None, "zone": None,
    }


# ==================== FILTERS ====================
def fetch_news_events():
    try:
        r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                         headers=UA, timeout=10)
        if r.status_code != 200:
            print(f"[news] feed {r.status_code}"); return None
        events = r.json()
    except Exception as e:
        print(f"[news] fail {type(e).__name__}"); return None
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
        except Exception: continue
    return out


def check_news_blackout(now, events, buffer_min=NEWS_BUFFER_MIN):
    if events is None: return False, {"title": "feed down"}
    for e in events:
        if abs((now - e["dt"]).total_seconds()) < buffer_min * 60:
            mins = int((e["dt"] - now).total_seconds() / 60)
            return False, {"title": e["title"], "in_min": mins}
    return True, None


def format_news(news_ok, news_event, news_events, now):
    if not news_ok:
        ne = news_event or {}
        t = ne.get("title", "?")
        if "in_min" not in ne: return f"🚫 FAIL-CLOSED — {t}"
        m = ne.get("in_min", 0)
        if m >= 0: return f"🚫 BLACKOUT — {t} in {m}min"
        return f"🚫 BLACKOUT — {t} {abs(m)}min ago"
    if not news_events: return "✅ clear (no high-impact USD)"
    up = [e for e in news_events if (e["dt"] - now).total_seconds() > 0]
    if up:
        ne = min(up, key=lambda e: e["dt"])
        m = int((ne["dt"] - now).total_seconds() / 60)
        if m < 120:
            return f"✅ clear (next: {ne['title']} in {m}min)"
    return f"✅ clear ({len(up)} upcoming)"


def fetch_dxy_4h_change():
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB",
                        headers=UA, timeout=15, params={"interval": "1h", "range": "5d"})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        c = [x for x in (q.get("close") or []) if x is not None and x > 0]
        if len(c) < 5: return None
        return round((c[-1] - c[-5]) / c[-5] * 100, 2)
    except Exception: return None


def fetch_gc_volume_ratio():
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/GC=F",
                        headers=UA, timeout=15, params={"interval": "1h", "range": "5d"})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        v = [0 if x is None else x for x in (q.get("volume") or [])]
        if len(v) < 22: return None
        closed = v[:-1]
        avg = sum(closed[-21:-1]) / 20
        if avg <= 0: return None
        ratio = closed[-1] / avg
        if ratio < 0.10 or ratio > 5.00: return None
        return round(ratio, 2)
    except Exception: return None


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
            "rsi": rv, "atr": a, "bias": score / 3.0}


# ============================================================
# SMC ENGINE
# ============================================================
def find_swings(bars, lb=SWING_LB):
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
    if not bars or len(bars) < 20: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars],
                   [b["c"] for b in bars], 14)
    if atr <= 0: return []
    obs = []
    start = max(2, len(bars) - lookback)
    for i in range(start, len(bars) - 2):
        b = bars[i]
        is_down = b["c"] < b["o"]
        is_up = b["c"] > b["o"]
        fwd = bars[i+1:i+4]
        if not fwd: continue
        mh = max(f["h"] for f in fwd)
        ml = min(f["l"] for f in fwd)
        if is_down:
            disp = (mh - b["h"]) / atr
            if disp >= min_disp_atr and mh > b["h"]:
                obs.append({"type": "bull", "top": b["o"], "bottom": b["l"],
                            "idx": i, "t": b["t"], "touches": 0, "invalidated": False})
        if is_up:
            disp = (b["l"] - ml) / atr
            if disp >= min_disp_atr and ml < b["l"]:
                obs.append({"type": "bear", "top": b["h"], "bottom": b["o"],
                            "idx": i, "t": b["t"], "touches": 0, "invalidated": False})
    for ob in obs:
        for lb in bars[ob["idx"]+1:]:
            if ob["type"] == "bull":
                if lb["l"] <= ob["top"] and lb["h"] >= ob["bottom"]:
                    ob["touches"] += 1
                if lb["c"] < ob["bottom"]:
                    ob["invalidated"] = True; break
            else:
                if lb["h"] >= ob["bottom"] and lb["l"] <= ob["top"]:
                    ob["touches"] += 1
                if lb["c"] > ob["top"]:
                    ob["invalidated"] = True; break
    return obs


def find_fvgs(bars, lookback=FVG_LOOKBACK):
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
    for f in fvgs:
        for lb in bars[f["idx"]+2:]:
            if f["type"] == "bull" and lb["l"] <= f["bottom"]:
                f["filled"] = True; break
            if f["type"] == "bear" and lb["h"] >= f["top"]:
                f["filled"] = True; break
    return fvgs


def find_ifvgs(bars, fvgs):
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
    out = []
    for ob in obs:
        if not ob.get("invalidated"): continue
        if ob["type"] == "bear":
            out.append({"type": "bull", "top": ob["top"], "bottom": ob["bottom"],
                        "idx": ob["idx"], "t": ob["t"], "kind": "BB"})
        else:
            out.append({"type": "bear", "top": ob["top"], "bottom": ob["bottom"],
                        "idx": ob["idx"], "t": ob["t"], "kind": "BB"})
    return out


def find_rejection_blocks(bars, lookback=40):
    if not bars or len(bars) < 5: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars],
                   [b["c"] for b in bars], 14)
    if atr <= 0: return []
    out = []
    start = max(1, len(bars) - lookback)
    for i in range(start, len(bars) - 1):
        b = bars[i]
        body = abs(b["c"] - b["o"])
        uw = b["h"] - max(b["c"], b["o"])
        lw = min(b["c"], b["o"]) - b["l"]
        if body < 0.1 * atr: continue
        if uw > 2 * body:
            out.append({"type": "bear", "top": b["h"], "bottom": max(b["c"], b["o"]),
                        "idx": i, "t": b["t"], "kind": "RB"})
        if lw > 2 * body:
            out.append({"type": "bull", "top": min(b["c"], b["o"]), "bottom": b["l"],
                        "idx": i, "t": b["t"], "kind": "RB"})
    return out


def build_poi_list(bars, tf_label):
    if not bars or len(bars) < 25: return []
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars],
                   [b["c"] for b in bars], 14)
    if atr <= 0: return []
    n = len(bars)
    obs = find_order_blocks(bars, lookback=min(OB_LOOKBACK, n - 3))
    fvgs = find_fvgs(bars, lookback=min(FVG_LOOKBACK, n - 3))
    bbs = find_breakers(bars, obs)
    ifvgs = find_ifvgs(bars, fvgs)
    rbs = find_rejection_blocks(bars, lookback=min(40, n - 2))
    pois = []
    max_w = max(MAX_POI_WIDTH_ATR * atr, POI_WIDTH_FLOOR_USD)

    def _add(kind, typ, top, bottom, idx, t, inv, touches=0):
        w = top - bottom
        if w <= 0 or w > max_w: return
        if (n - idx) < POI_MIN_AGE_BARS: return
        pois.append({"kind": kind, "type": typ, "top": top, "bottom": bottom,
                     "idx": idx, "t": t, "tf": tf_label,
                     "invalidated": inv, "touches": touches, "atr": atr})

    for ob in obs: _add("OB", ob["type"], ob["top"], ob["bottom"],
                       ob["idx"], ob["t"], ob["invalidated"], ob.get("touches", 0))
    for f in fvgs: _add("FVG", f["type"], f["top"], f["bottom"],
                       f["idx"], f["t"], f["filled"])
    for b in bbs: _add(b["kind"], b["type"], b["top"], b["bottom"],
                      b["idx"], b["t"], False)
    for ifg in ifvgs: _add(ifg["kind"], ifg["type"], ifg["top"], ifg["bottom"],
                          ifg["idx"], ifg["t"], False)
    for rb in rbs: _add(rb["kind"], rb["type"], rb["top"], rb["bottom"],
                       rb["idx"], rb["t"], False)
    return pois


def find_liquidity(bars, lb=3, lookback=LIQ_LOOKBACK):
    if not bars: return {"buy_side": [], "sell_side": [], "swings": []}
    swings = find_swings(bars, lb)
    price = bars[-1]["c"]
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    buy = sorted([s for s in recent if s[2] == "H" and s[1] > price],
                 key=lambda s: s[1])[:5]
    sell = sorted([s for s in recent if s[2] == "L" and s[1] < price],
                  key=lambda s: s[1], reverse=True)[:5]
    return {"buy_side": buy, "sell_side": sell, "swings": recent}


def detect_mss(bars, lb=2, lookback=MSS_LOOKBACK):
    if not bars or len(bars) < lookback: return None
    swings = find_swings(bars, lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if len(recent) < 2: return None
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]
    if not highs or not lows: return None
    lh = max(highs, key=lambda s: s[0])
    ll = max(lows, key=lambda s: s[0])
    close = bars[-1]["c"]
    if lh[0] > ll[0]:
        if close > lh[1]:
            return {"type": "bull", "level": lh[1], "idx": lh[0]}
    else:
        if close < ll[1]:
            return {"type": "bear", "level": ll[1], "idx": ll[0]}
    return None


def detect_bos(bars, lb=3, lookback=10):
    if not bars or len(bars) < 10: return None
    swings = find_swings(bars, lb)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if not recent: return None
    highs = [s for s in recent if s[2] == "H"]
    lows = [s for s in recent if s[2] == "L"]
    atr = atr_last([b["h"] for b in bars], [b["l"] for b in bars],
                   [b["c"] for b in bars], 14)
    if atr <= 0: return None
    if highs:
        lh = max(highs, key=lambda s: s[0])
        for i in range(max(0, len(bars) - 4), len(bars)):
            if bars[i]["c"] > lh[1]:
                d = (bars[i]["c"] - lh[1]) / atr
                if 0.05 <= d <= 0.6:
                    return {"type": "bull", "level": lh[1], "idx": lh[0], "dist_atr": d}
    if lows:
        ll = max(lows, key=lambda s: s[0])
        for i in range(max(0, len(bars) - 4), len(bars)):
            if bars[i]["c"] < ll[1]:
                d = (ll[1] - bars[i]["c"]) / atr
                if 0.05 <= d <= 0.6:
                    return {"type": "bear", "level": ll[1], "idx": ll[0], "dist_atr": d}
    return None


def price_taps_poi(price, pois, atr, tol_atr=POI_TOL_ATR):
    tol = atr * tol_atr
    return [p for p in pois if p["bottom"] - tol <= price <= p["top"] + tol]


def premium_discount(price, lo, hi):
    if hi <= lo: return "equilibrium"
    pct = (price - lo) / (hi - lo)
    if pct > 0.6: return "premium"
    if pct < 0.4: return "discount"
    return "equilibrium"


def find_smc_setups(h4_pois, h1_pois, m15_pois, m15_bars, m5_bars, spot,
                    h4_atr, h1_atr, m15_atr, h4_liq, h1_liq, h4_range, h1_range,
                    adx_val):
    out = []
    m5_mss = detect_mss(m5_bars, lb=2, lookback=MSS_LOOKBACK)
    m15_mss = detect_mss(m15_bars, lb=2, lookback=MSS_LOOKBACK)
    tapped_h4 = price_taps_poi(spot, h4_pois, h4_atr)
    tapped_h1 = price_taps_poi(spot, h1_pois, h1_atr)
    tapped = tapped_h4 + tapped_h1
    bull_pois = [p for p in tapped if p["type"] == "bull" and not p.get("invalidated", False)]
    bear_pois = [p for p in tapped if p["type"] == "bear" and not p.get("invalidated", False)]
    bias_h4 = premium_discount(spot, h4_range[0], h4_range[1])
    bias_h1 = premium_discount(spot, h1_range[0], h1_range[1])

    if bull_pois and m5_mss and m5_mss["type"] == "bull":
        if not (bias_h4 == "premium" and bias_h1 == "premium"):
            poi_min = min(p["bottom"] for p in bull_pois)
            sl = poi_min - 0.3 * h4_atr
            tp = None
            for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
                if liq[1] > spot + 1.5 * h4_atr: tp = liq[1]; break
            if tp is None: tp = spot + 3.0 * h4_atr
            out.append({"side": "LONG", "kind": "smc",
                "why": (f"SMC LONG: {len(bull_pois)}x HTF bull POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bull_pois[:3])}) "
                        f"+ M5 bull MSS @ {m5_mss['level']:.2f}"),
                "sl": sl, "tp": tp, "pois": bull_pois, "mss": m5_mss, "zone": bias_h4})
        else:
            _miss("LONG", "SMC", "premium_block", "both HTF premium")

    if bear_pois and m5_mss and m5_mss["type"] == "bear":
        if not (bias_h4 == "discount" and bias_h1 == "discount"):
            poi_max = max(p["top"] for p in bear_pois)
            sl = poi_max + 0.3 * h4_atr
            tp = None
            for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
                if liq[1] < spot - 1.5 * h4_atr: tp = liq[1]; break
            if tp is None: tp = spot - 3.0 * h4_atr
            out.append({"side": "SHORT", "kind": "smc",
                "why": (f"SMC SHORT: {len(bear_pois)}x HTF bear POI "
                        f"({','.join(p['kind']+'/'+p['tf'] for p in bear_pois[:3])}) "
                        f"+ M5 bear MSS @ {m5_mss['level']:.2f}"),
                "sl": sl, "tp": tp, "pois": bear_pois, "mss": m5_mss, "zone": bias_h4})
        else:
            _miss("SHORT", "SMC", "discount_block", "both HTF discount")

    if not out and adx_val < ADX_CHOP and m15_pois and m15_bars:
        m15_sw = find_swings(m15_bars, 3)
        if len(m15_sw) >= 5:
            lo = min(s[1] for s in m15_sw[-20:])
            hi = max(s[1] for s in m15_sw[-20:])
            m15_zone = premium_discount(spot, lo, hi)
        else:
            m15_zone = "equilibrium"
        tapped_m15 = price_taps_poi(spot, m15_pois, m15_atr)
        bull_m = [p for p in tapped_m15
                  if p["type"] == "bull" and not p.get("invalidated", False)]
        bear_m = [p for p in tapped_m15
                  if p["type"] == "bear" and not p.get("invalidated", False)]
        print(f"[range] ADX {adx_val:.0f} M15 taps={len(tapped_m15)} "
              f"(bull={len(bull_m)} bear={len(bear_m)}) MSS={'y' if m15_mss else 'n'} "
              f"zone={m15_zone}")
        if bull_m and m15_mss and m15_mss["type"] == "bull" and m15_zone != "premium":
            sl = min(p["bottom"] for p in bull_m) - 0.3 * m15_atr
            tp = None
            for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
                if liq[1] > spot + 1.0 * h4_atr: tp = liq[1]; break
            if tp is None: tp = spot + 2.0 * h4_atr
            out.append({"side": "LONG", "kind": "smc_range",
                "why": (f"SMC-RANGE LONG: {len(bull_m)}x M15 bull POI "
                        f"+ M15 bull MSS @ {m15_mss['level']:.2f} · ADX {adx_val:.0f}"),
                "sl": sl, "tp": tp, "pois": bull_m, "mss": m15_mss, "zone": m15_zone})
        if bear_m and m15_mss and m15_mss["type"] == "bear" and m15_zone != "discount":
            sl = max(p["top"] for p in bear_m) + 0.3 * m15_atr
            tp = None
            for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
                if liq[1] < spot - 1.0 * h4_atr: tp = liq[1]; break
            if tp is None: tp = spot - 2.0 * h4_atr
            out.append({"side": "SHORT", "kind": "smc_range",
                "why": (f"SMC-RANGE SHORT: {len(bear_m)}x M15 bear POI "
                        f"+ M15 bear MSS @ {m15_mss['level']:.2f} · ADX {adx_val:.0f}"),
                "sl": sl, "tp": tp, "pois": bear_m, "mss": m15_mss, "zone": m15_zone})

    if not out:
        if bull_pois:
            _miss("LONG", "SMC-EARLY", "waiting_mss",
                  f"HTF bull POI tapped ({len(bull_pois)}) — awaiting M5 MSS")
        if bear_pois:
            _miss("SHORT", "SMC-EARLY", "waiting_mss",
                  f"HTF bear POI tapped ({len(bear_pois)}) — awaiting M5 MSS")
    return out


def build_smc_sig(setup, spot, atr_val, tf_label):
    side = setup["side"]; entry = spot
    sl = setup["sl"]; tp = setup["tp"]
    risk = abs(entry - sl)
    if risk <= 0: return None
    if risk > MAX_SL_PIPS * PIP: return None
    kind = setup.get("kind", "smc")
    min_mult = {"smc": 0.5, "breakout": 0.15, "smc_range": 0.5}.get(kind, 0.3)
    if risk < min_mult * atr_val: return None
    target = abs(tp - entry)
    if target <= 0: return None
    rr = target / risk
    if rr < MIN_RR: return None
    if rr > MAX_RR_CAP:
        tp = entry + MAX_RR_CAP * risk * (1 if side == "LONG" else -1)
        rr = MAX_RR_CAP
    return {
        "kind": setup["kind"], "side": side,
        "entry": entry, "sl": sl, "sl_initial": sl,
        "tp1": tp, "tp2": tp, "risk": risk, "why": setup["why"],
        "tp_display": tp, "atr_used": atr_val, "tf": tf_label,
        "hold": KIND_HOLD_HOURS.get(setup["kind"], "2-8h"),
        "sl_pips": round(risk/PIP, 1), "rr": round(rr, 2),
        "strategy_v": STRATEGY_V,
        "zone": setup.get("zone"),
        "pois_summary": ", ".join(f"{p['kind']}/{p['tf']}" for p in setup.get("pois", [])[:3]),
        "poi_count": len(setup.get("pois", [])),
        "mss_level": setup.get("mss", {}).get("level") if setup.get("mss") else None,
        "system": "SMC",
    }


def grade_smc(sig, ctx):
    notes = []
    if not ctx.get("news_ok", False):
        return "D", 0, ["❌ news blackout"]
    if sig.get("poi_count", 0) < 1:
        return "D", 0, ["❌ no POI"]
    if sig.get("rr", 0) < MIN_RR:
        return "D", 0, [f"❌ RR {sig.get('rr',0):.1f}"]
    score = 50
    side = sig["side"]; zone = sig.get("zone")
    poi_count = sig.get("poi_count", 0)
    if poi_count >= 3: score += 15; notes.append(f"✅ {poi_count} POI")
    elif poi_count == 2: score += 8; notes.append("✅ 2 POI")
    if side == "LONG" and zone == "discount": score += 10; notes.append("✅ discount")
    elif side == "LONG" and zone == "premium": score -= 20; notes.append("⚠️ LONG premium")
    elif side == "SHORT" and zone == "premium": score += 10; notes.append("✅ premium")
    elif side == "SHORT" and zone == "discount": score -= 20; notes.append("⚠️ SHORT discount")
    if sig.get("rr", 0) >= 3.0: score += 10; notes.append(f"✅ RR {sig['rr']:.1f}")
    dxy = ctx.get("dxy_change_4h")
    if dxy is None: score -= 10; notes.append("⚠️ DXY ?")
    elif side == "LONG" and dxy > DXY_CONFLICT_PCT: score -= 15
    elif side == "SHORT" and dxy < -DXY_CONFLICT_PCT: score -= 15
    vr = ctx.get("volume_ratio")
    if vr is None: notes.append("ℹ️ vol N/A")
    elif vr < 0.5: score -= 25; notes.append(f"⚠️ weak vol {vr}x")
    grade = "A" if score >= 85 else "B" if score >= 65 else "C" if score >= 45 else "D"
    return grade, score, notes


def grade_qe(sig, ctx):
    notes = []
    if not ctx.get("news_ok", False):
        return "D", 0, ["❌ news blackout"]
    if sig.get("rr", 0) < MIN_RR:
        return "D", 0, [f"❌ RR {sig.get('rr',0):.1f}"]
    score = 50
    side = sig["side"]
    qt = sig.get("qe_type", "")
    if qt == "continuation":
        score += 15; notes.append("✅ Continuation confirmed")
    elif qt == "fade":
        score += 12; notes.append("✅ Fade @ outer")
    elif qt == "pullback":
        score += 8; notes.append("✅ Pullback entry")
    if sig.get("rr", 0) >= 3.0: score += 10; notes.append(f"✅ RR {sig['rr']:.1f}")
    dxy = ctx.get("dxy_change_4h")
    if dxy is None: score -= 10; notes.append("⚠️ DXY ?")
    elif side == "LONG" and dxy > DXY_CONFLICT_PCT: score -= 15
    elif side == "SHORT" and dxy < -DXY_CONFLICT_PCT: score -= 15
    vr = ctx.get("volume_ratio")
    if vr is None: notes.append("ℹ️ vol N/A")
    elif vr < 0.5: score -= 25; notes.append(f"⚠️ weak vol {vr}x")
    grade = "A" if score >= 85 else "B" if score >= 65 else "C" if score >= 45 else "D"
    return grade, score, notes


def shadow_log(sig, notes, now):
    try:
        os.makedirs("signals", exist_ok=True)
        fn = f"signals/shadow_{now.strftime('%Y%m%d')}.log"
        sys_tag = sig.get("system", "SMC")
        line = (f"\n=== {now.isoformat()} [{sys_tag}] ===\n"
                f"  {sig['side']} @ {sig['entry']:.2f} "
                f"[{sig.get('grade','?')} score={sig.get('score','?')}]\n"
                f"  SL {sig['sl']:.2f} · TP {sig['tp1']:.2f}\n"
                f"  Why: {sig['why']}\n"
                f"  Notes: {' | '.join(notes) if notes else 'none'}\n")
        with open(fn, "a") as f: f.write(line)
    except Exception as e:
        print(f"[shadow] {e}")


# ==================== STATE ====================
_STAT_KEYS = ["total", "wins", "losses", "expired", "breakeven", "total_pips",
              "smc_total", "smc_wins", "smc_losses", "smc_expired", "smc_breakeven", "smc_pips",
              "qe_total", "qe_wins", "qe_losses", "qe_expired", "qe_breakeven", "qe_pips",
              "both_total", "both_wins", "both_losses", "both_expired", "both_breakeven", "both_pips"]

def load_state():
    st = {"open_signals": [], "history": [],
          "stats": {k: 0 for k in _STAT_KEYS},
          "last_heartbeat": None, "last_abort": None}
    if not os.path.exists(STATE_FILE): return st
    try: loaded = json.load(open(STATE_FILE))
    except Exception: return st
    st["open_signals"] = [s for s in loaded.get("open_signals", [])
                          if not str(s.get("id", "")).startswith("TEST-")]
    st["history"] = [s for s in loaded.get("history", [])
                     if not str(s.get("id", "")).startswith("TEST-")]
    for s in st["open_signals"] + st["history"]:
        if "system" not in s: s["system"] = "SMC"
    old = loaded.get("stats", {}) or {}
    for k in _STAT_KEYS:
        try: st["stats"][k] = old.get(k, 0) or 0
        except Exception: st["stats"][k] = 0
    if old.get("total", 0) > 0 and not old.get("smc_total", 0):
        st["stats"]["smc_total"] = old.get("total", 0)
        st["stats"]["smc_wins"] = old.get("wins", 0)
        st["stats"]["smc_losses"] = old.get("losses", 0)
        st["stats"]["smc_expired"] = old.get("expired", 0)
        st["stats"]["smc_breakeven"] = old.get("breakeven", 0)
        st["stats"]["smc_pips"] = old.get("total_pips", 0)
    for k in ("last_heartbeat", "last_abort"):
        st[k] = loaded.get(k)
    return st


def save_state(st):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=2, default=str)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[state] {e}")


def should_notify_abort(st, cat, now):
    last = st.get("last_abort") or {}
    if last.get("key") == cat:
        try:
            lt = datetime.datetime.fromisoformat(last["ts"])
            if lt.tzinfo is None: lt = lt.replace(tzinfo=UTC)
            if (now - lt).total_seconds() < ABORT_DEDUP_MIN * 60: return False
        except Exception: pass
    st["last_abort"] = {"key": cat, "ts": now.isoformat()}
    return True


def circuit_breaker(st, now):
    hist = st.get("history") or []
    if len(hist) < MAX_CONSEC_LOSSES: return None
    last_n = hist[-MAX_CONSEC_LOSSES:]
    if not all(h.get("result") == "LOSS" for h in last_n): return None
    try:
        ct = datetime.datetime.fromisoformat(last_n[-1]["closed_at"])
        if ct.tzinfo is None: ct = ct.replace(tzinfo=UTC)
        ah = (now - ct).total_seconds() / 3600.0
        if ah < CIRCUIT_BREAKER_HOURS:
            return f"circuit breaker ({ah:.1f}h)"
    except Exception: pass
    return None


def bump_stats(st, sig):
    r = sig["result"]
    key = {"WIN":"wins","LOSS":"losses","EXPIRED":"expired","BREAKEVEN":"breakeven"}.get(r)
    if not key: return
    pips = sig.get("pips", 0) or 0
    st["stats"][key] += 1
    st["stats"]["total"] += 1
    st["stats"]["total_pips"] = round(st["stats"]["total_pips"] + pips, 1)
    sys_tag = str(sig.get("system", "SMC")).lower()
    if sys_tag not in ("smc", "qe", "both"): sys_tag = "smc"
    st["stats"][f"{sys_tag}_{key}"] = st["stats"].get(f"{sys_tag}_{key}", 0) + 1
    st["stats"][f"{sys_tag}_total"] = st["stats"].get(f"{sys_tag}_total", 0) + 1
    st["stats"][f"{sys_tag}_pips"] = round(st["stats"].get(f"{sys_tag}_pips", 0) + pips, 1)


# ==================== OPEN TRADE MANAGER ====================
def check_open_signals(st, price, now, m5_bars=None):
    resolved, still = [], []
    for sig in st["open_signals"]:
        try:
            cr = datetime.datetime.fromisoformat(sig["created_at"])
            if cr.tzinfo is None: cr = cr.replace(tzinfo=UTC)
            cts = cr.timestamp()
        except Exception:
            still.append(sig); continue
        age = (now - cr).total_seconds() / 3600.0
        side = sig["side"]; entry = sig["entry"]; sl = sig["sl"]
        tp = sig["tp2"]; risk = sig["risk"]; sl_init = sig.get("sl_initial", sl)
        max_h = sig.get("max_hours", MAX_HOURS_OPEN)
        expiry_ts = cts + max_h * 3600
        expired_now = now.timestamp() >= expiry_ts

        if m5_bars and len(m5_bars) >= TRAIL_M5_BARS:
            pp = ((price - entry) if side == "LONG" else (entry - price)) / PIP
            if pp >= TRAIL_TRIGGER_PIPS:
                recent = m5_bars[-TRAIL_M5_BARS:]
                ra = abs(entry - sl_init)
                if side == "LONG":
                    floor = entry + TRAIL_BE_CUSHION * ra
                    swing = min(b["l"] for b in recent)
                    newsl = max(swing, floor)
                    if newsl > sl and newsl < price:
                        sig["sl"] = round(newsl, 2); sl = sig["sl"]
                        sig["trail_active"] = True
                else:
                    floor = entry - TRAIL_BE_CUSHION * ra
                    swing = max(b["h"] for b in recent)
                    newsl = min(swing, floor)
                    if newsl < sl and newsl > price:
                        sig["sl"] = round(newsl, 2); sl = sig["sl"]
                        sig["trail_active"] = True

        hit = None; exit_p = None
        if m5_bars:
            now_ts = now.timestamp()
            ck_ts = sig.get("checked_until_ts", int(cts))
            new_bars = [b for b in m5_bars
                        if b["t"] > ck_ts and
                        (b["t"] + M5_BAR_SECONDS) < now_ts and
                        (b["t"] + M5_BAR_SECONDS) <= expiry_ts]
            for bar in new_bars:
                if side == "LONG":
                    if bar["l"] <= sl:
                        hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"
                        exit_p = sl; break
                    if bar["h"] >= tp:
                        hit = "TP"; exit_p = tp; break
                else:
                    if bar["h"] >= sl:
                        hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"
                        exit_p = sl; break
                    if bar["l"] <= tp:
                        hit = "TP"; exit_p = tp; break
                sig["checked_until_ts"] = bar["t"] + M5_BAR_SECONDS

        if hit is None:
            if side == "LONG":
                if price <= sl:
                    hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"; exit_p = sl
                elif price >= tp:
                    hit = "TP"; exit_p = tp
            else:
                if price >= sl:
                    hit = "TRAIL_STOP" if sig.get("trail_active") else "SL"; exit_p = sl
                elif price <= tp:
                    hit = "TP"; exit_p = tp

        if hit == "TP":
            sig.update({"result": "WIN", "pips": round(abs(tp - entry)/PIP, 1),
                        "exit_price": tp, "closed_at": now.isoformat(),
                        "age_hours": round(age, 1)})
            resolved.append(sig)
        elif hit == "TRAIL_STOP":
            rr = ((exit_p - entry) if side == "LONG" else (entry - exit_p)) / PIP
            pips = round(rr, 1)
            res = "WIN" if pips > 5 else ("BREAKEVEN" if pips > -5 else "LOSS")
            sig.update({"result": res, "pips": pips, "exit_price": exit_p,
                        "closed_at": now.isoformat(), "age_hours": round(age, 1)})
            resolved.append(sig)
        elif hit == "SL":
            sig.update({"result": "LOSS", "pips": round(-risk/PIP, 1),
                        "exit_price": sl, "closed_at": now.isoformat(),
                        "age_hours": round(age, 1)})
            resolved.append(sig)
        elif expired_now:
            rr = ((price - entry) if side == "LONG" else (entry - price)) / PIP
            sig.update({"result": "EXPIRED", "pips": round(rr, 1),
                        "exit_price": price, "closed_at": now.isoformat(),
                        "age_hours": round(age, 1)})
            resolved.append(sig)
        else:
            still.append(sig)

    for sig in resolved:
        st["history"].append(sig)
        bump_stats(st, sig)
    st["history"] = st["history"][-100:]
    return resolved, still


def filter_cooldown(cands, st):
    if len(st["open_signals"]) >= MAX_OPEN_SIGNALS:
        _miss("—", "FILTER", "open_cap", f"already {len(st['open_signals'])} open")
        return []
    out = []; seen = set()
    for sig in cands:
        k = (sig["side"], round(sig["entry"], 1))
        if k in seen:
            _miss(sig["side"], "DEDUP", "dup", f"same entry {sig['entry']:.1f}")
            continue
        seen.add(k); out.append(sig)
    if not out: return []
    out.sort(key=lambda s: s.get("score", 0), reverse=True)
    return out[:1]


# ==================== FORMAT ====================
def _wr(w, l):
    d = w + l
    return (w / d * 100) if d > 0 else 0


def fmt_stats(st):
    s = st["stats"]
    if s["total"] == 0: return ""
    lines = [f"📊 STATS (Total {s['total']} trades)"]
    if s.get("smc_total", 0) > 0:
        lines.append(f" 🎯 SMC:  {s['smc_total']} · W:{s['smc_wins']} L:{s['smc_losses']} · "
                     f"WR {_wr(s['smc_wins'], s['smc_losses']):.0f}% · {s['smc_pips']:+.0f}p")
    if s.get("qe_total", 0) > 0:
        lines.append(f" 📐 QE:   {s['qe_total']} · W:{s['qe_wins']} L:{s['qe_losses']} · "
                     f"WR {_wr(s['qe_wins'], s['qe_losses']):.0f}% · {s['qe_pips']:+.0f}p")
    if s.get("both_total", 0) > 0:
        lines.append(f" 🤝 BOTH: {s['both_total']} · W:{s['both_wins']} L:{s['both_losses']} · "
                     f"WR {_wr(s['both_wins'], s['both_losses']):.0f}% · {s['both_pips']:+.0f}p")
    lines.append(f" 🏆 Overall: {s['wins']}W {s['losses']}L · "
                 f"WR {_wr(s['wins'], s['losses']):.0f}% · {s['total_pips']:+.0f}p")
    return "\n".join(lines)


def fmt_signal(sig, notes=None):
    pips = sig["risk"] / PIP
    arrow = "🟢 BUY" if sig["side"] == "LONG" else "🔴 SELL"
    system = sig.get("system", "SMC")
    sys_badge = {"SMC": "🎯 SMC", "QE": "📐 QE", "BOTH": "🤝 SMC+QE"}.get(system, system)
    kind = sig.get("kind", "")
    qe_type = sig.get("qe_type", "")
    type_str = qe_type or (kind if kind != "smc" else "")
    type_part = f" · {type_str.upper()}" if type_str else ""
    grade = sig.get("grade", "?")
    badge = {"A":"🏆 A","B":"⚠️ B","C":"🟡 C","D":"⚪ D"}.get(grade, grade)
    rr = sig.get("rr", 0)
    tp = sig.get("tp_display", sig["tp2"])
    lines = [
        f"{sys_badge}{type_part} · {sig['side']} · [{badge} · {sig.get('score','?')}]",
        f"{arrow} @ {sig['entry']:.2f}",
        f" SL: {sig['sl']:.2f} ({pips:.0f}p) · TP: {tp:.2f} ({rr:.1f}R)",
        f" Trail: +{TRAIL_TRIGGER_PIPS}p → SL to M5 swing (BE +{int(TRAIL_BE_CUSHION*100)}%)",
        f" Hold: {sig.get('hold', '?')}",
        f" Why: {sig['why']}",
    ]
    if system in ("SMC", "BOTH"):
        lines.append(f" POIs: {sig.get('pois_summary', '—')}")
    if system == "BOTH":
        lines.append(f" Systems aligned: SMC [{sig.get('smc_kind','smc')}] + QE [{qe_type}]")
    bs = sig.get("bias_snapshot")
    if bs:
        parts = []
        for k in ("h1","h4","d1"):
            v = bs.get(k)
            if v is not None:
                parts.append(f"{k.upper()} {bias_word(v)} {v:+.2f}")
        if parts: lines.append(" Bias: " + " · ".join(parts))
    if notes:
        lines.append(" " + "\n ".join(notes))
    return "\n".join(lines)


def fmt_prev(res):
    if not res: return ""
    lines = ["📈 RESULT(S)"]
    for s in res:
        ic = {"WIN":"🟢","LOSS":"🔴","BREAKEVEN":"🟡","EXPIRED":"⚪"}.get(s["result"],"⚪")
        arr = "BUY" if s["side"] == "LONG" else "SELL"
        sys_tag = {"SMC":"🎯","QE":"📐","BOTH":"🤝"}.get(s.get("system","SMC"), "🎯")
        lines.append(f" {ic} {sys_tag} {s['result']} · {arr} {s['entry']:.2f} → "
                     f"{s['exit_price']:.2f} ({s['pips']:+.0f}p) · {s['age_hours']}h")
    return "\n".join(lines)


def _chunk(text, n=3900):
    while text:
        yield text[:n]
        text = text[n:]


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
    except Exception: pass
    if not tk: return
    url = f"https://api.telegram.org/bot{os.environ[tk]}/sendMessage"
    for part in _chunk(text):
        try:
            r = requests.post(url, data={"chat_id": os.environ[ck], "text": part}, timeout=15)
            if r.status_code != 200:
                print(f"[tg] FAIL {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"[tg] {e}")


def _last_signal_summary(st):
    if st["open_signals"]:
        s = st["open_signals"][0]
        return f"{s.get('system','SMC')} {s['side']} @ {s['entry']:.2f} (open)"
    if st["history"]:
        s = st["history"][-1]
        return (f"{s.get('system','SMC')} {s['side']} → {s['result']} "
                f"({s.get('pips',0):+.0f}p)")
    return "none"


def build_heartbeat(st, spot, hh, h4s, dd, news_ok, news_event, news_events,
                    dxy, vol, now_pkt, adx_val, h4_pois, h1_pois,
                    h4_liq, h1_liq, h4_range, h1_range, live_src,
                    qe_htf_bias, qe_htf_last, m15_atr):
    has_open = len(st["open_signals"]) > 0
    lines = [f"{'🔓' if has_open else '⏸'} GOLD — {'Active' if has_open else 'No position'}",
             f"⏰ {now_pkt}",
             f"💰 Spot: {spot:.2f}", "",
             "📊 Market:",
             f" M15 ATR ${m15_atr:.2f} · H1 ATR ${hh['atr']:.2f} · ADX {adx_val:.0f} ({adx_zone(adx_val)})"]
    bp = [f"H1 {bias_word(hh['bias'])} {hh['bias']:+.2f}",
          f"H4 {bias_word(h4s['bias'])} {h4s['bias']:+.2f}",
          f"D1 {bias_word(dd['bias'])} {dd['bias']:+.2f}"]
    lines.append(" Bias: " + " · ".join(bp))
    if qe_htf_last:
        band = ""
        if qe_htf_bias == "UPTREND":
            band = f" (close > Dev2u {qe_htf_last['u2']:.2f})"
        elif qe_htf_bias == "DOWNTREND":
            band = f" (close < Dev2l {qe_htf_last['l2']:.2f})"
        else:
            band = f" (Dev2 {qe_htf_last['l2']:.2f}-{qe_htf_last['u2']:.2f})"
        emo = {"UPTREND":"🟢","DOWNTREND":"🔴","RANGE":"⚪"}.get(qe_htf_bias,"⚪")
        lines.append(f" 📐 QE HTF (H1): {emo} {qe_htf_bias}{band}")
    zone = premium_discount(spot, h4_range[0], h4_range[1])
    ze = {"premium":"🔴","discount":"🟢","equilibrium":"⚪"}.get(zone,"⚪")
    lines.append(f" Zone: {ze} {zone.upper()} (H4 {h4_range[0]:.2f}-{h4_range[1]:.2f})")
    if adx_val < ADX_CHOP:
        lines.append(f" 🟡 RANGE MODE (ADX {adx_val:.0f} < {ADX_CHOP})")
    near = [p for p in (h4_pois + h1_pois)
            if abs((p["top"]+p["bottom"])/2 - spot) < 2 * hh["atr"]]
    if near:
        lines.append(f" POIs nearby: {len(near)}")
        for p in near[:3]:
            inv = " (inv)" if p.get("invalidated", False) else ""
            lines.append(f"  · {p['tf']} {p['kind']} {p['type'].upper()} "
                         f"{p['bottom']:.2f}-{p['top']:.2f}{inv}")
    if h1_liq["buy_side"]:
        lines.append(f" Liq above: {h1_liq['buy_side'][0][1]:.2f}")
    if h1_liq["sell_side"]:
        lines.append(f" Liq below: {h1_liq['sell_side'][0][1]:.2f}")
    lines.append("")
    lines.append("🔍 Filters:")
    lines.append(f" News: {format_news(news_ok, news_event, news_events, datetime.datetime.now(UTC))}")
    lines.append(f" DXY 4h: {dxy_label(dxy)}")
    lines.append(f" Volume: {volume_label(vol)}")
    if live_src: lines.append(f" Source: {live_src}")
    lines.append("")
    if st["open_signals"]:
        lines.append(f"🔓 OPEN ({len(st['open_signals'])})")
        for s in st["open_signals"]:
            arr = "🟢" if s["side"] == "LONG" else "🔴"
            sys_tag = {"SMC":"🎯","QE":"📐","BOTH":"🤝"}.get(s.get("system","SMC"), "")
            pnl = ((spot - s["entry"]) if s["side"] == "LONG"
                   else (s["entry"] - spot)) / PIP
            tag = " · 📈 trail" if s.get("trail_active") else ""
            rp = s.get("risk", 0) / PIP
            lines.append(f" · {sys_tag} {arr} {s['side']} @ {s['entry']:.2f} "
                         f"[{s.get('grade','?')}] · {rp:.0f}p{tag}")
            lines.append(f"   SL {s['sl']:.2f} · TP {s['tp2']:.2f} · Now {pnl:+.0f}p")
    else:
        lines.append("🔓 OPEN: 0")
    lines.append(f" Last signal: {_last_signal_summary(st)}")
    stats = fmt_stats(st)
    if stats: lines.append(""); lines.append(stats)
    return "\n".join(lines)


# ==================== DIAGNOSTIC ====================
def print_diag(h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range,
               m5_bars, m15_bars, spot, h4_atr, qe_htf, qe_last, m15_env):
    print("───── DIAG ─────")
    print(f"[pois] H4: {len(h4_pois)} · H1: {len(h1_pois)}")
    print(f"[qe]   HTF bias={qe_htf} · M15 env bars={len(m15_env)}")
    if qe_last:
        print(f"[qe]   H1 base={qe_last['base']:.2f} · u2={qe_last['u2']:.2f} "
              f"l2={qe_last['l2']:.2f} · close={qe_last['c']:.2f}")
    if m15_env:
        e = m15_env[-1]
        print(f"[qe]   M15 last close={e['c']:.2f} base={e['base']:.2f} "
              f"u4={e['u4']:.2f} l4={e['l4']:.2f}")
    taps = price_taps_poi(spot, h4_pois + h1_pois, h4_atr)
    if taps: print(f"[tap]  price INSIDE {len(taps)} POI(s)")
    print("─────────────────")


# ==================== MAIN ====================
def main():
    _NEAR_MISSES.clear()
    print(f"=== agent.py v{STRATEGY_V} · SMC + QE (Quad Envelope) ===")
    now = datetime.datetime.now(UTC)
    now_pkt = now.astimezone(PKT).strftime("%Y-%m-%d %H:%M PKT")
    if not is_market_open(now):
        print("[skip] market closed"); return
    st = load_state()

    h1, h4, d1, core_src = derive_core_tfs()
    if not h1 or not h4 or not d1 or len(h1) < 100 or len(d1) < 10:
        if should_notify_abort(st, "core_fail", now):
            send_tg(f"🚨 GOLD ABORT\nCore TFs failed. "
                    f"H1={len(h1)} H4={len(h4)} D1={len(d1)}")
        save_state(st); return
    last_ts = h1[-1]["t"] + 3600
    if (now.timestamp() - last_ts) / 60 > H1_STALE_MIN:
        print("[stale] H1 stale"); save_state(st); return

    live_p, live_src = get_live_quote()
    if live_p is None:
        live_p = h1[-1]["c"]; live_src = f"{core_src}(close)"
    print(f"[live] {live_p:.2f} from {live_src}")

    m5, _ = derive_tf("5m", 80)
    m15, _ = derive_tf("15m", 60)
    print(f"[tfs] M5={len(m5) if m5 else 0} M15={len(m15) if m15 else 0} "
          f"H1={len(h1)} H4={len(h4)} D1={len(d1)}")

    hh = state(h1, "H1"); h4s = state(h4, "H4"); dd = state(d1, "D1")
    if not (hh and h4s and dd):
        miss = []
        if not hh: miss.append(f"H1({len(h1)})")
        if not h4s: miss.append(f"H4({len(h4)})")
        if not dd: miss.append(f"D1({len(d1)})")
        if should_notify_abort(st, "state_fail", now):
            send_tg(f"🚨 GOLD ABORT\nState failed: {', '.join(miss)}")
        save_state(st); return

    spot = live_p
    adx_val = compute_adx(h1, 14)
    m5_atr = atr_last([b["h"] for b in m5], [b["l"] for b in m5],
                      [b["c"] for b in m5], 14) if m5 else hh["atr"]
    h4_atr = atr_last([b["h"] for b in h4], [b["l"] for b in h4],
                      [b["c"] for b in h4], 14)
    h1_atr = hh["atr"]
    m15_atr = atr_last([b["h"] for b in m15], [b["l"] for b in m15],
                       [b["c"] for b in m15], 14) if m15 else h1_atr

    h4_pois = build_poi_list(h4, "H4")
    h1_pois = build_poi_list(h1, "H1")
    m15_pois = build_poi_list(m15, "M15") if m15 and len(m15) > 25 else []
    h4_liq = find_liquidity(h4, lb=3)
    h1_liq = find_liquidity(h1, lb=3)
    m5_liq = find_liquidity(m5, lb=2) if m5 else {"buy_side":[], "sell_side":[]}
    h4_swings = find_swings(h4, lb=3)
    h1_swings = find_swings(h1, lb=3)
    h4_range = ((min(s[1] for s in h4_swings[-20:]), max(s[1] for s in h4_swings[-20:]))
                if len(h4_swings) >= 5 else (spot-50, spot+50))
    h1_range = ((min(s[1] for s in h1_swings[-20:]), max(s[1] for s in h1_swings[-20:]))
                if len(h1_swings) >= 5 else (spot-30, spot+30))

    # ---- QE envelopes ----
    m15_env = envelope_bars(m15) if m15 and len(m15) > QE_MA_PERIOD + 2 else []
    qe_htf, qe_last = qe_htf_bias(h1) if len(h1) > QE_MA_PERIOD + 2 else ("RANGE", None)

    print_diag(h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range,
               m5, m15, spot, h4_atr, qe_htf, qe_last, m15_env)

    news_events = fetch_news_events()
    if news_events is None:
        news_ok = False; news_event = {"title": "feed down"}; news_events = []
    else:
        news_ok, news_event = check_news_blackout(now, news_events)
    dxy_change = fetch_dxy_4h_change()
    volume_ratio = fetch_gc_volume_ratio()
    print(f"[filters] news={format_news(news_ok, news_event, news_events, now)} "
          f"vol={volume_label(volume_ratio)} dxy={dxy_label(dxy_change)}")

    resolved, still = check_open_signals(st, spot, now, m5_bars=m5)
    st["open_signals"] = still
    for r in resolved:
        print(f"[result] {r['result']} {r.get('system','SMC')} {r['side']} "
              f"@ {r['entry']:.2f} → {r['exit_price']:.2f} ({r['pips']:+.0f}p)")

    gate = circuit_breaker(st, now)
    smc_cands, qe_cands = [], []
    ctx = {"news_ok": news_ok, "dxy_change_4h": dxy_change,
           "volume_ratio": volume_ratio}

    if gate:
        print(f"[scan] blocked — {gate}")
        _miss("—", "ALL", "scan_blocked", gate)
    else:
        # ---- SMC ----
        smc_setups = find_smc_setups(
            h4_pois, h1_pois, m15_pois, m15, m5, spot,
            h4_atr, h1_atr, m15_atr, h4_liq, h1_liq, h4_range, h1_range, adx_val)
        print(f"[scan] SMC={len(smc_setups)} QE-running (ADX {adx_val:.0f})")
        for s in smc_setups:
            if s["kind"] == "smc": atr_use, tf_lbl = h4_atr, "H4/M5"
            elif s["kind"] == "smc_range": atr_use, tf_lbl = m15_atr, "M15"
            else: atr_use, tf_lbl = m5_atr, "M5"
            sig = build_smc_sig(s, spot, atr_use, tf_lbl)
            if sig is None:
                rs = abs(spot - s["sl"])
                reason = ("risk<=0" if rs <= 0 else
                          f"risk too wide ${rs:.2f}" if rs > MAX_SL_PIPS*PIP else
                          f"noise SL ${rs:.2f}" if rs < 0.5*atr_use else "RR bounds")
                _miss(s["side"], "SMC", "sig_reject", reason); continue
            g, sc, notes = grade_smc(sig, ctx)
            sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
            print(f"[grade] SMC {s['side']} {sig['kind']}: {g} ({sc})")
            if g in ("A","B"): smc_cands.append(sig)
            else:
                _miss(sig["side"], "SMC", f"grade_{g}", f"score {sc}")
                shadow_log(sig, notes, now)

        if not smc_cands:
            bo_setups = find_breakout_setup_safe(m5, spot, m5_atr, m5_liq)
            for s in bo_setups:
                sig = build_smc_sig(s, spot, m5_atr, "M5")
                if sig is None:
                    _miss(s["side"], "BOS", "sig_reject", "bounds"); continue
                g, sc, notes = grade_smc(sig, ctx)
                sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
                print(f"[grade] BOS {s['side']}: {g} ({sc})")
                if g in ("A","B"): smc_cands.append(sig)
                else: _miss(s["side"], "BOS", f"grade_{g}", f"score {sc}")

        # ---- QE ----
        if m15_env:
            # Pullback
            if QE_ENABLE_PULLBACK:
                pb = qe_pullback_signal(m15_env, qe_htf)
                if pb:
                    sig = build_qe_sig(pb, spot, m15_atr)
                    if sig:
                        g, sc, notes = grade_qe(sig, ctx)
                        sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
                        print(f"[grade] QE-PB {pb['side']}: {g} ({sc})")
                        if g in ("A","B"): qe_cands.append(sig)
                        else: _miss(pb["side"], "QE-PB", f"grade_{g}", f"score {sc}")
                    else:
                        _miss(pb["side"], "QE-PB", "sig_reject", "risk/RR")
            # Fade
            if QE_ENABLE_FADE:
                fd = qe_fade_signal(m15_env)
                if fd:
                    sig = build_qe_sig(fd, spot, m15_atr)
                    if sig:
                        g, sc, notes = grade_qe(sig, ctx)
                        sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
                        print(f"[grade] QE-FD {fd['side']}: {g} ({sc})")
                        if g in ("A","B"): qe_cands.append(sig)
                        else: _miss(fd["side"], "QE-FD", f"grade_{g}", f"score {sc}")
                    else:
                        _miss(fd["side"], "QE-FD", "sig_reject", "risk/RR")
            # Continuation
            if QE_ENABLE_CONTINUATION:
                ct, reason = qe_continuation_signal(
                    m15_env, qe_htf, m15_atr, now, news_events,
                    QE_BREAKOUT_BUFFER, QE_MAX_BODY_ATR, QE_WICK_MAX_PCT, True)
                if ct:
                    sig = build_qe_sig(ct, spot, m15_atr)
                    if sig:
                        g, sc, notes = grade_qe(sig, ctx)
                        sig["grade"] = g; sig["score"] = sc; sig["filter_notes"] = notes
                        print(f"[grade] QE-CT {ct['side']}: {g} ({sc})")
                        if g in ("A","B"): qe_cands.append(sig)
                        else: _miss(ct["side"], "QE-CT", f"grade_{g}", f"score {sc}")
                    else:
                        _miss(ct["side"], "QE-CT", "sig_reject", "risk/RR")
                elif reason and "NEWS BLOCK" not in reason:
                    _miss("—", "QE-CT", "reject", reason)
        else:
            _miss("—", "QE", "no_env", "insufficient M15 bars")

    # ---- Merge SMC + QE ----
    final_cands = []
    smc_by = {s["side"]: s for s in smc_cands}
    qe_by = {s["side"]: s for s in qe_cands}
    for side in list(smc_by.keys()):
        if side in qe_by:
            smc = smc_by[side]; qe = qe_by[side]
            merged = dict(smc)
            merged["system"] = "BOTH"
            merged["smc_kind"] = smc.get("kind")
            merged["qe_type"] = qe.get("qe_type")
            merged["why"] = (f"[SMC] {smc['why']}\n [QE]  {qe['why']}")
            merged["score"] = min(100, max(smc.get("score",0), qe.get("score",0)) + 15)
            merged["grade"] = "A" if merged["score"] >= 85 else "B"
            merged["filter_notes"] = (smc.get("filter_notes", []) +
                                       ["🤝 confluence +15"] +
                                       qe.get("filter_notes", []))
            final_cands.append(merged)
            del smc_by[side]; del qe_by[side]
    for s in smc_by.values(): final_cands.append({**s, "system": "SMC"})
    for s in qe_by.values(): final_cands.append({**s, "system": "QE"})

    to_fire = filter_cooldown(final_cands, st) if final_cands else []
    if to_fire:
        for sig in to_fire:
            sig["bias_snapshot"] = {"h1": hh["bias"], "h4": h4s["bias"], "d1": dd["bias"]}
            sid = f"{sig['side'][0]}{now.strftime('%Y%m%d%H%M%S')}"
            st["open_signals"].append({**sig, "id": sid, "created_at": now.isoformat(),
                "max_hours": KIND_HOLD_HOURS.get(sig.get("qe_type") or sig["kind"], 8),
                "checked_until_ts": int(now.timestamp())})
            print(f"[fire] {sig['system']} {sig['side']} {sig.get('qe_type') or sig['kind']} "
                  f"@ {sig['entry']:.2f} SL {sig['sl']:.2f} TP {sig['tp2']:.2f}")
    save_state(st)

    # ---- Telegram ----
    sections = []
    if to_fire:
        head = f"🥇 GOLD — {now_pkt}\nSpot: {spot:.2f}"
        bodies = [fmt_signal(s, s.get("filter_notes")) for s in to_fire]
        section = f"{head}\n\n" + "\n\n".join(bodies)
        snap = fmt_stats(st)
        if snap: section += f"\n\n{snap}"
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
            if (now - lt).total_seconds() < HEARTBEAT_HOURS * 3600: should_hb = False
        except Exception: pass
    nm_text = format_near_miss_summary()
    parts = []
    if sections: parts.extend(sections)
    if should_hb:
        parts.append(build_heartbeat(
            st, spot, hh, h4s, dd, news_ok, news_event, news_events,
            dxy_change, volume_ratio, now_pkt, adx_val,
            h4_pois, h1_pois, h4_liq, h1_liq, h4_range, h1_range, live_src,
            qe_htf, qe_last, m15_atr))
        st["last_heartbeat"] = now.isoformat()
    elif nm_text:
        parts.append(nm_text)
    if not parts:
        print("[quiet] no events"); save_state(st); return
    send_tg("\n\n".join(parts))
    save_state(st)
    print("→ sent")


def find_breakout_setup_safe(m5_bars, spot, m5_atr, m5_liq):
    """Inline breakout (BOS) finder — 1 variant, guarded."""
    out = []
    if not m5_bars: return out
    bos = detect_bos(m5_bars, lb=3, lookback=10)
    if not bos: return out
    if bos["type"] == "bull":
        sl = bos["level"] - 0.4 * m5_atr
        tp = None
        for liq in m5_liq["buy_side"]:
            if liq[1] > spot + 1.5 * m5_atr: tp = liq[1]; break
        if tp is None: tp = spot + 2.5 * m5_atr
        out.append({"side": "LONG", "kind": "breakout",
            "why": f"BOS M5 broke swing high {bos['level']:.2f} (+{bos['dist_atr']:.2f}ATR)",
            "sl": sl, "tp": tp})
    else:
        sl = bos["level"] + 0.4 * m5_atr
        tp = None
        for liq in m5_liq["sell_side"]:
            if liq[1] < spot - 1.5 * m5_atr: tp = liq[1]; break
        if tp is None: tp = spot - 2.5 * m5_atr
        out.append({"side": "SHORT", "kind": "breakout",
            "why": f"BOS M5 broke swing low {bos['level']:.2f} (-{bos['dist_atr']:.2f}ATR)",
            "sl": sl, "tp": tp})
    return out


if __name__ == "__main__":
    main()
# temp diagnostic — baad me delete karo
if __name__ == "__main__" and os.environ.get("DERIV_DIAG") == "1":
    import websocket as _w
    u = "wss://ws.derivws.com/websockets/v3?app_id=1089"
    for label, kw in [
        ("plain", {}),
        ("origin", {"origin": "https://app.deriv.com"}),
        ("suppress", {"suppress_origin": True}),
    ]:
        try:
            _w.create_connection(u, timeout=8, **kw).close()
            print(f"✅ {label} OK")
        except Exception as e:
            print(f"❌ {label} {type(e).__name__}")
    raise SystemExit(0)
      
