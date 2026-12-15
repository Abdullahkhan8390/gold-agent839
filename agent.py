#!/usr/bin/env python3
"""
agent.py  v17.1 — SMC ONLY. QE = bias / regime / zone SOURCE only. Never a signal.
Multi-symbol: XAUUSD · BTCUSD · EURUSD · GBPUSD · USDJPY
Cron-safe: disk cache, deterministic msg hash, credit budget persisted in state.
"""
import os, json, math, time, hashlib, datetime, argparse
import requests

# ─────────────────────────────── ENV LOADER ───────────────────────────────
def _load_env_file(path=".env"):
    """Cron-friendly: load env from file if not already set in env."""
    if not os.path.exists(path):
        return
    try:
        for line in open(path):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and not os.environ.get(k):
                os.environ[k] = v
    except Exception as e:
        print(f"[env] load fail: {e}")

_load_env_file()

# ─────────────────────────────── CONSTANTS ───────────────────────────────
UTC = datetime.timezone.utc
PKT = datetime.timezone(datetime.timedelta(hours=5))
UA  = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}

STATE_FILE   = os.environ.get("STATE_FILE", "signal_state_v17.json")
CACHE_DIR    = os.environ.get("TD_CACHE_DIR", ".cache_td")
STRATEGY_V   = "17.1"

HEARTBEAT_HOURS  = 1
NEWS_BUFFER_MIN  = 30
DXY_CONFLICT_PCT = 0.40
DXY_HARD_BLOCK   = 0.60
FRI_CLOSE_UTC    = 21.0
SUN_OPEN_UTC     = 22.0

# SMC
SWING_LB          = 2
OB_LOOKBACK       = 80
OB_MIN_DISP_ATR   = 0.5
FVG_LOOKBACK      = 80
POI_TOL_ATR       = 0.25
MSS_LOOKBACK      = 20
LIQ_LOOKBACK      = 80
POI_MIN_AGE_BARS  = 3
MAX_POI_WIDTH_ATR = 2.0
MIN_RR            = 2.0
MAX_RR_CAP        = 3.0

# Hard gates
MIN_ADX          = 20.0
VOL_MIN_RATIO    = 0.50
MIN_STOP_ATR_M15 = 0.50
MAX_STOP_ATR_H1  = 2.50

# QE (bias source only)
QE_MA_PERIOD = 50
QE_DEV2      = 0.763
QE_DEV4      = 0.823

SYMBOLS = {
    "XAUUSD": dict(td="XAU/USD", pip=0.10,   cluster="USDW", usd_sign=-1,
                   vol_na_blocks=True,  sessions=["24x7"]),
    "BTCUSD": dict(td="BTC/USD", pip=1.0,    cluster="USDW", usd_sign=-1,
                   vol_na_blocks=False, sessions=["24x7"]),
    "EURUSD": dict(td="EUR/USD", pip=0.0001, cluster="USDW", usd_sign=-1,
                   vol_na_blocks=False, sessions=["24x7"]),
    "GBPUSD": dict(td="GBP/USD", pip=0.0001, cluster="USDW", usd_sign=-1,
                   vol_na_blocks=False, sessions=["24x7"]),
    "USDJPY": dict(td="USD/JPY", pip=0.01,   cluster="USDS", usd_sign=+1,
                   vol_na_blocks=False, sessions=["24x7"]),
}

MAX_OPEN_TOTAL   = 2
MAX_OPEN_CLUSTER = 1

COOLDOWN_LOSS_MIN     = 90
MAX_CONSEC_LOSSES     = 2
CIRCUIT_BREAKER_HOURS = 4

CREDIT_DAILY_CAP   = 700
RATE_LIMIT_PER_MIN = 6      # TwelveData free = 8/min → 6 is safe
KIND_HOLD_HOURS    = {"smc": 24, "breakout": 6, "smc_range": 12}
MAX_HOURS_OPEN     = 24


# ─────────────────────────────── UTILITY ───────────────────────────────
def is_open_now(now):
    wd = now.weekday()
    h  = now.hour + now.minute / 60.0
    if wd == 5:
        return False
    if wd == 6 and h < SUN_OPEN_UTC:
        return False
    if wd == 4 and h >= FRI_CLOSE_UTC:
        return False
    return True


def hash_msg(text):
    """Deterministic — safe across cron processes."""
    return hashlib.md5(text.encode()).hexdigest()[:12]


# ─────────────────────────────── FEED ───────────────────────────────
class Feed:
    """Disk-cached TwelveData with daily credit cap + per-minute rate limit.
    Credit usage is persisted into state so cron restarts don't reset it."""

    def __init__(self, state):
        self.st = state
        os.makedirs(CACHE_DIR, exist_ok=True)
        today = datetime.datetime.now(UTC).date().isoformat()
        if state.get("credit_day") != today:
            state["credit_day"]  = today
            state["credit_used"] = 0
        self._min_ts = []

    def _cache_path(self, sym, interval):
        return os.path.join(CACHE_DIR, f"{sym.replace('/','_')}__{interval}.json")

    def _read_cache(self, sym, interval, ttl):
        p = self._cache_path(sym, interval)
        if not os.path.exists(p):
            return None
        try:
            if time.time() - os.path.getmtime(p) > ttl:
                return None
            return json.load(open(p))
        except Exception:
            return None

    def _write_cache(self, sym, interval, rows):
        p = self._cache_path(sym, interval)
        try:
            tmp = p + ".tmp"
            json.dump(rows, open(tmp, "w"))
            os.replace(tmp, p)
        except Exception:
            pass

    def _rate_wait(self):
        while True:
            now = time.time()
            self._min_ts = [t for t in self._min_ts if now - t < 60]
            if len(self._min_ts) < RATE_LIMIT_PER_MIN:
                return
            wait = 61 - (now - self._min_ts[0])
            if wait <= 0:
                return
            time.sleep(min(wait + 1, 20))

    def _spend(self, n=1):
        if self.st["credit_used"] + n > CREDIT_DAILY_CAP:
            return False
        self._rate_wait()
        self.st["credit_used"] += n
        self._min_ts.append(time.time())
        return True

    def _td_get(self, symbol, interval, count=500):
        key = os.environ.get("TWELVEDATA_KEY")
        if not key:
            return []
        try:
            r = requests.get("https://api.twelvedata.com/time_series", params={
                "symbol": symbol, "interval": interval,
                "outputsize": count, "apikey": key,
                "timezone": "UTC", "order": "ASC"}, timeout=30)
            j = r.json()
        except Exception as e:
            print(f"[td] {symbol} {interval} net: {type(e).__name__}")
            return []
        if j.get("status") == "error" or "values" not in j:
            msg = str(j.get("message") or j.get("code") or "no values")[:80]
            print(f"[td] {symbol} {interval} err: {msg}")
            return []
        out = []
        for v in j["values"]:
            try:
                ds = v["datetime"]
                fmt = "%Y-%m-%d %H:%M:%S" if " " in ds else "%Y-%m-%d"
                dt = datetime.datetime.strptime(ds, fmt).replace(tzinfo=UTC)
                vol = v.get("volume")
                out.append({"t": int(dt.timestamp()),
                            "o": float(v["open"]), "h": float(v["high"]),
                            "l": float(v["low"]),  "c": float(v["close"]),
                            "v": float(vol) if vol not in (None, "", "0") else None})
            except Exception:
                continue
        return out

    def get(self, td_symbol, interval, ttl_sec):
        cached = self._read_cache(td_symbol, interval, ttl_sec)
        if cached:
            return cached
        if not self._spend(1):
            return None
        rows = self._td_get(td_symbol, interval)
        if rows:
            self._write_cache(td_symbol, interval, rows)
            return rows
        return None

    def split(self, rows, tf_hours):
        if not rows:
            return [], []
        now_ts = datetime.datetime.now(UTC).timestamp()
        if rows[-1]["t"] + tf_hours * 3600 > now_ts:
            return rows[:-1], rows
        return rows, rows

    def bars(self, td_symbol, interval, tf_hours, ttl_sec):
        rows = self.get(td_symbol, interval, ttl_sec)
        if not rows:
            return None, None
        return self.split(rows, tf_hours)


# ─────────────────────────────── INDICATORS ───────────────────────────────
def ema(vals, n):
    n = max(2, min(n, len(vals)))
    k = 2 / (n + 1)
    e = vals[0]
    out = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def atr_last(bars, n=14):
    if len(bars) < n + 1:
        return 0.0
    trs = []
    for i in range(len(bars) - n, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def compute_adx(bars, period=14):
    if len(bars) < period * 2:
        return 0.0
    trs, pdm, mdm = [], [], []
    for i in range(1, len(bars)):
        h, l = bars[i]["h"], bars[i]["l"]
        ph, pl, pc = bars[i - 1]["h"], bars[i - 1]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up, dn = h - ph, pl - l
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)
    atr = sum(trs[:period]) / period
    ps  = sum(pdm[:period]) / period
    ms  = sum(mdm[:period]) / period
    dxs = []
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        ps  = (ps  * (period - 1) + pdm[i]) / period
        ms  = (ms  * (period - 1) + mdm[i]) / period
        if atr == 0:
            continue
        pdi = 100 * ps / atr
        mdi = 100 * ms / atr
        tot = pdi + mdi
        if tot == 0:
            continue
        dxs.append(100 * abs(pdi - mdi) / tot)
    if not dxs:
        return 0.0
    if len(dxs) < period:
        return sum(dxs) / len(dxs)
    adx = sum(dxs[:period]) / period
    for i in range(period, len(dxs)):
        adx = (adx * (period - 1) + dxs[i]) / period
    return adx


def smma_series(vals, period):
    if len(vals) < period:
        return []
    out = [sum(vals[:period]) / period]
    smma = out[0]
    for v in vals[period:]:
        smma = (smma * (period - 1) + v) / period
        out.append(smma)
    return out


def vol_ratio_last(bars, n=20):
    vs = [b["v"] for b in bars if b.get("v") is not None]
    if len(vs) < n + 2:
        return None
    avg = sum(vs[-1 - n:-1]) / n
    return vs[-1] / avg if avg > 0 else None


# ─────────────────────────── QE (BIAS ONLY) ───────────────────────────
def envelope_bars(bars, ma=QE_MA_PERIOD, d2=QE_DEV2, d4=QE_DEV4):
    if not bars or len(bars) < ma + 1:
        return []
    closes = [b["c"] for b in bars]
    smmas = smma_series(closes, ma)
    out = []
    for i, base in enumerate(smmas):
        bi = ma - 1 + i
        if bi >= len(bars):
            break
        b = bars[bi]
        out.append({
            "t": b["t"], "c": b["c"], "base": base,
            "u2": base * (1 + d2 / 100), "l2": base * (1 - d2 / 100),
            "u4": base * (1 + d4 / 100), "l4": base * (1 - d4 / 100),
        })
    return out


def qe_bias(h1_bars):
    """Returns (dict, None) or (None, reason). NO SIGNALS."""
    env = envelope_bars(h1_bars)
    if not env:
        return None, "qe no bars"
    last = env[-1]
    lo, hi = last["l4"], last["u4"]
    if hi <= lo:
        return None, "qe bad band"
    pct = (last["c"] - lo) / (hi - lo)
    if pct > 0.60:
        zone = "premium"
    elif pct < 0.40:
        zone = "discount"
    else:
        zone = "equilibrium"
    if last["c"] > last["u2"]:
        regime = "UP"
    elif last["c"] < last["l2"]:
        regime = "DOWN"
    else:
        regime = "RANGE"
    return dict(regime=regime, zone=zone, pct=round(pct, 2),
                base=last["base"], u2=last["u2"], l2=last["l2"],
                u4=last["u4"], l4=last["l4"], close=last["c"]), None


# ─────────────────────────────── SMC ───────────────────────────────
def find_swings(bars, lb=SWING_LB):
    out = []
    if not bars or len(bars) < lb * 2 + 1:
        return out
    for i in range(lb, len(bars) - lb):
        h, l = bars[i]["h"], bars[i]["l"]
        if (all(bars[i - k]["h"] <= h for k in range(1, lb + 1)) and
                all(bars[i + k]["h"] <= h for k in range(1, lb + 1))):
            out.append((i, h, "H"))
        if (all(bars[i - k]["l"] >= l for k in range(1, lb + 1)) and
                all(bars[i + k]["l"] >= l for k in range(1, lb + 1))):
            out.append((i, l, "L"))
    return out


def find_order_blocks(bars, lookback=OB_LOOKBACK):
    if not bars or len(bars) < 20:
        return []
    atr = atr_last(bars, 14)
    if atr <= 0:
        return []
    obs = []
    start = max(2, len(bars) - lookback)
    for i in range(start, len(bars) - 2):
        b = bars[i]
        fwd = bars[i + 1:i + 4]
        if not fwd:
            continue
        mh = max(f["h"] for f in fwd)
        ml = min(f["l"] for f in fwd)
        if b["c"] < b["o"] and (mh - b["h"]) / atr >= OB_MIN_DISP_ATR and mh > b["h"]:
            obs.append({"type": "bull", "top": b["o"], "bottom": b["l"],
                        "idx": i, "t": b["t"], "invalidated": False})
        if b["c"] > b["o"] and (b["l"] - ml) / atr >= OB_MIN_DISP_ATR and ml < b["l"]:
            obs.append({"type": "bear", "top": b["h"], "bottom": b["o"],
                        "idx": i, "t": b["t"], "invalidated": False})
    for ob in obs:
        for lb in bars[ob["idx"] + 1:]:
            if ob["type"] == "bull":
                if lb["c"] < ob["bottom"]:
                    ob["invalidated"] = True
                    break
            else:
                if lb["c"] > ob["top"]:
                    ob["invalidated"] = True
                    break
    return obs


def find_fvgs(bars, lookback=FVG_LOOKBACK):
    if not bars or len(bars) < 5:
        return []
    out = []
    start = max(1, len(bars) - lookback)
    for i in range(start, len(bars) - 1):
        c1, c2, c3 = bars[i - 1], bars[i], bars[i + 1]
        if c1["h"] < c3["l"]:
            out.append({"type": "bull", "top": c3["l"], "bottom": c1["h"],
                        "idx": i, "t": c2["t"], "filled": False})
        if c1["l"] > c3["h"]:
            out.append({"type": "bear", "top": c1["l"], "bottom": c3["h"],
                        "idx": i, "t": c2["t"], "filled": False})
    for f in out:
        for lb in bars[f["idx"] + 2:]:
            if f["type"] == "bull" and lb["l"] <= f["bottom"]:
                f["filled"] = True
                break
            if f["type"] == "bear" and lb["h"] >= f["top"]:
                f["filled"] = True
                break
    return out


def build_poi_list(bars, tf_label):
    if not bars or len(bars) < 25:
        return []
    atr = atr_last(bars, 14)
    if atr <= 0:
        return []
    n = len(bars)
    max_w = MAX_POI_WIDTH_ATR * atr
    pois = []

    def _add(kind, typ, top, bottom, idx, t, inv):
        w = top - bottom
        if w <= 0 or w > max_w:
            return
        if (n - idx) < POI_MIN_AGE_BARS:
            return
        pois.append({"kind": kind, "type": typ, "top": top, "bottom": bottom,
                     "idx": idx, "t": t, "tf": tf_label,
                     "invalidated": inv, "atr": atr})

    for ob in find_order_blocks(bars):
        _add("OB", ob["type"], ob["top"], ob["bottom"],
             ob["idx"], ob["t"], ob["invalidated"])
    for f in find_fvgs(bars):
        _add("FVG", f["type"], f["top"], f["bottom"],
             f["idx"], f["t"], f["filled"])
    return pois


def dedupe_pois(pois, atr):
    if not pois:
        return []
    tol = 0.25 * atr
    out = []
    for p in sorted(pois, key=lambda x: -x["idx"]):
        mid = (p["top"] + p["bottom"]) / 2
        if any(abs(mid - (q["top"] + q["bottom"]) / 2) < tol for q in out):
            continue
        out.append(p)
    return out


def price_taps_poi(price, pois, atr):
    tol = atr * POI_TOL_ATR
    return [p for p in pois if p["bottom"] - tol <= price <= p["top"] + tol]


def detect_mss(bars, lookback=MSS_LOOKBACK):
    if not bars or len(bars) < lookback:
        return None
    swings = find_swings(bars, SWING_LB)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if len(recent) < 2:
        return None
    highs = [s for s in recent if s[2] == "H"]
    lows  = [s for s in recent if s[2] == "L"]
    if not highs or not lows:
        return None
    lh = max(highs, key=lambda s: s[0])
    ll = max(lows,  key=lambda s: s[0])
    closes = [b["c"] for b in bars[-3:]]
    if lh[0] > ll[0]:
        if any(c > lh[1] for c in closes):
            return {"type": "bull", "level": lh[1], "idx": lh[0]}
    else:
        if any(c < ll[1] for c in closes):
            return {"type": "bear", "level": ll[1], "idx": ll[0]}
    return None


def detect_bos(bars, lookback=10):
    if not bars or len(bars) < 10:
        return None
    swings = find_swings(bars, SWING_LB)
    recent = [s for s in swings if s[0] >= len(bars) - lookback]
    if not recent:
        return None
    highs = [s for s in recent if s[2] == "H"]
    lows  = [s for s in recent if s[2] == "L"]
    atr = atr_last(bars, 14)
    if atr <= 0:
        return None
    for cand, kind in ((highs, "bull"), (lows, "bear")):
        if not cand:
            continue
        ref = max(cand, key=lambda s: s[0])
        for i in range(len(bars) - 3, len(bars)):
            if kind == "bull" and bars[i]["c"] > ref[1]:
                d = (bars[i]["c"] - ref[1]) / atr
                if 0.05 <= d <= 0.60:
                    return {"type": "bull", "level": ref[1], "dist_atr": d}
            if kind == "bear" and bars[i]["c"] < ref[1]:
                d = (ref[1] - bars[i]["c"]) / atr
                if 0.05 <= d <= 0.60:
                    return {"type": "bear", "level": ref[1], "dist_atr": d}
    return None


def find_liquidity(bars, lb=3):
    if not bars:
        return {"buy_side": [], "sell_side": []}
    swings = find_swings(bars, lb)
    px = bars[-1]["c"]
    recent = [s for s in swings if s[0] >= len(bars) - LIQ_LOOKBACK]
    buy  = sorted([s for s in recent if s[2] == "H" and s[1] > px],
                  key=lambda s: s[1])[:5]
    sell = sorted([s for s in recent if s[2] == "L" and s[1] < px],
                  key=lambda s: -s[1])[:5]
    return {"buy_side": buy, "sell_side": sell}


# ─────────────────────── FILTERS (data providers) ───────────────────────
def fetch_news_events():
    try:
        r = requests.get(
            "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            headers=UA, timeout=10)
        if r.status_code != 200:
            return None
        ev = r.json()
    except Exception:
        return None
    out = []
    for e in ev:
        try:
            if (e.get("country") or "").upper() not in ("USD", "US"):
                continue
            if (e.get("impact") or "").lower() != "high":
                continue
            ds = (e.get("date") or "").strip()
            if not ds:
                continue
            dt = datetime.datetime.fromisoformat(ds.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            out.append({"title": (e.get("title") or "?")[:40], "dt": dt})
        except Exception:
            continue
    return out


def news_blackout(now, events):
    if not events:
        return False, None
    for e in events:
        if abs((now - e["dt"]).total_seconds()) < NEWS_BUFFER_MIN * 60:
            return True, e
    return False, None


def fetch_dxy_change():
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB",
            headers=UA, timeout=15, params={"interval": "1h", "range": "5d"})
        res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        c = [x for x in (q.get("close") or []) if x and x > 0]
        if len(c) < 5:
            return None
        return round((c[-1] - c[-5]) / c[-5] * 100, 2)
    except Exception:
        return None


# ─────────────────────── GATE HELPERS ───────────────────────
def gate_dxy_block(side, dxy, usd_sign):
    if dxy is None:
        return False
    d = 1 if side == "LONG" else -1
    return d * usd_sign * dxy < -DXY_HARD_BLOCK


def dxy_penalty(side, dxy, usd_sign):
    if dxy is None:
        return False
    d = 1 if side == "LONG" else -1
    return d * usd_sign * dxy < -DXY_CONFLICT_PCT


# ─────────────────────────── SETUP DETECTION ───────────────────────────
def find_smc_setups(h4_pois, h1_pois, m15_pois, m15_bars, spot, m15_atr,
                    h1_atr, h4_atr, h1_liq, h4_liq, bias_dir):
    out = []
    if bias_dir not in (1, -1):
        return out
    htf_pois = dedupe_pois(h4_pois + h1_pois, h1_atr)
    tapped = price_taps_poi(spot, htf_pois, h1_atr)
    mss = detect_mss(m15_bars, MSS_LOOKBACK)

    if bias_dir == 1:
        bull_pois = [p for p in tapped
                     if p["type"] == "bull" and not p["invalidated"]]
        if not bull_pois:
            return out
        if not (mss and mss["type"] == "bull"):
            return out
        sl = min(p["bottom"] for p in bull_pois) - 0.30 * h1_atr
        tp = None
        for liq in (h4_liq["buy_side"] + h1_liq["buy_side"]):
            if liq[1] > spot + 1.5 * h1_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot + 3.0 * h1_atr
        out.append(dict(side="LONG", kind="smc", sl=sl, tp=tp,
                        pois=bull_pois, mss=mss,
                        why=f"SMC LONG: {len(bull_pois)}x HTF bull POI + "
                            f"M15 bull MSS @ {mss['level']:.5f}"))
    else:
        bear_pois = [p for p in tapped
                     if p["type"] == "bear" and not p["invalidated"]]
        if not bear_pois:
            return out
        if not (mss and mss["type"] == "bear"):
            return out
        sl = max(p["top"] for p in bear_pois) + 0.30 * h1_atr
        tp = None
        for liq in (h4_liq["sell_side"] + h1_liq["sell_side"]):
            if liq[1] < spot - 1.5 * h1_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot - 3.0 * h1_atr
        out.append(dict(side="SHORT", kind="smc", sl=sl, tp=tp,
                        pois=bear_pois, mss=mss,
                        why=f"SMC SHORT: {len(bear_pois)}x HTF bear POI + "
                            f"M15 bear MSS @ {mss['level']:.5f}"))
    return out


def find_bos_setup(m15_bars, spot, m15_atr, m15_liq, bias_dir):
    bos = detect_bos(m15_bars, lookback=10)
    if not bos:
        return None
    if bos["type"] != ("bull" if bias_dir == 1 else "bear"):
        return None
    if bos["type"] == "bull":
        sl = bos["level"] - 0.40 * m15_atr
        tp = None
        for liq in m15_liq["buy_side"]:
            if liq[1] > spot + 1.5 * m15_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot + 2.5 * m15_atr
        return dict(side="LONG", kind="breakout", sl=sl, tp=tp, pois=[],
                    why=f"BOS M15 broke swing high {bos['level']:.5f} "
                        f"(+{bos['dist_atr']:.2f}ATR)")
    else:
        sl = bos["level"] + 0.40 * m15_atr
        tp = None
        for liq in m15_liq["sell_side"]:
            if liq[1] < spot - 1.5 * m15_atr:
                tp = liq[1]
                break
        if tp is None:
            tp = spot - 2.5 * m15_atr
        return dict(side="SHORT", kind="breakout", sl=sl, tp=tp, pois=[],
                    why=f"BOS M15 broke swing low {bos['level']:.5f} "
                        f"(-{bos['dist_atr']:.2f}ATR)")


# ─────────────────────────── TRADE BUILD + GRADE ───────────────────────────
def build_from_setup(setup, sym_cfg, spot, m15_atr, h1_atr):
    side = setup["side"]
    entry = spot
    sl = setup["sl"]
    tp = setup["tp"]
    risk = abs(entry - sl)
    if risk <= 0:
        return None, "risk<=0"
    if risk < MIN_STOP_ATR_M15 * m15_atr:
        return None, f"stop {risk:.5f} < {MIN_STOP_ATR_M15}xATR15"
    if risk > MAX_STOP_ATR_H1 * h1_atr:
        return None, f"stop {risk:.5f} > {MAX_STOP_ATR_H1}xATR1h"
    target = abs(tp - entry)
    if target <= 0:
        return None, "target<=0"
    rr = target / risk
    if rr < MIN_RR:
        return None, f"RR {rr:.2f}"
    if rr > MAX_RR_CAP:
        tp = entry + MAX_RR_CAP * risk * (1 if side == "LONG" else -1)
        rr = MAX_RR_CAP
    return dict(side=side, entry=entry, sl=sl, sl_initial=sl, tp=tp,
                risk=risk, rr=round(rr, 2), kind=setup["kind"],
                why=setup["why"], pois=setup.get("pois", [])), None


def grade_trade(t, ctx, sym_cfg):
    score = 50
    notes = []
    poi_n = len(t.get("pois", []))
    if poi_n >= 3:
        score += 15
        notes.append(f"{poi_n} POI")
    elif poi_n == 2:
        score += 8
        notes.append("2 POI")
    elif poi_n == 1:
        score += 3
    if t.get("rr", 0) >= 3.0:
        score += 10
        notes.append(f"RR {t['rr']}")
    if t.get("kind") != "breakout" and poi_n == 0:
        return "D", 0, ["no POI"]
    if dxy_penalty(t["side"], ctx.get("dxy"), sym_cfg["usd_sign"]):
        score -= 15
        notes.append("DXY against")
    vr = ctx.get("vol_ratio")
    if vr is not None and vr < VOL_MIN_RATIO:
        score -= 25
        notes.append(f"weak vol {vr:.2f}x")
    return ("A" if score >= 85 else "B" if score >= 65 else "C"), score, notes


# ─────────────────────────────── STATE ───────────────────────────────
def load_state():
    base = {"open": [], "history": [],
            "stats": {"total": 0, "wins": 0, "losses": 0, "expired": 0,
                      "breakeven": 0, "pips": 0.0, "R": 0.0, "by_sym": {}},
            "last_heartbeat": None, "last_msg_hash": "",
            "cooldown": {}, "breaker_until": 0, "loss_streak": 0,
            "credit_used": 0, "credit_day": ""}
    if not os.path.exists(STATE_FILE):
        return base
    try:
        loaded = json.load(open(STATE_FILE))
    except Exception:
        return base
    for k in base:
        base[k] = loaded.get(k, base[k])
    return base


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    json.dump(st, open(tmp, "w"), indent=2, default=str)
    os.replace(tmp, STATE_FILE)


# ─────────────────────────── OPEN TRADE MANAGER ───────────────────────────
def update_open(st, feed, now):
    resolved = []
    still = []
    for sig in st["open"]:
        sym_cfg = SYMBOLS[sig["symbol"]]
        rows_closed, rows_all = feed.bars(
            sym_cfg["td"], "15min", 0.25, ttl_sec=300)
        if not rows_closed:
            still.append(sig)
            continue
        px = rows_all[-1]["c"]
        side = sig["side"]
        entry = sig["entry"]
        risk = sig["risk"]

        r_now = (px - entry) / risk * (1 if side == "LONG" else -1)
        if r_now >= 1.0 and not sig.get("be"):
            sig["sl"] = round(
                entry + 0.30 * risk * (1 if side == "LONG" else -1), 6)
            sig["be"] = True

        hit = None
        exit_p = None
        ck = sig.get("checked_until_ts", sig["created_ts"])
        for b in rows_closed:
            if b["t"] <= ck:
                continue
            if side == "LONG":
                if b["l"] <= sig["sl"]:
                    hit = "TRAIL" if sig.get("be") else "SL"
                    exit_p = sig["sl"]
                    break
                if b["h"] >= sig["tp"]:
                    hit = "TP"
                    exit_p = sig["tp"]
                    break
            else:
                if b["h"] >= sig["sl"]:
                    hit = "TRAIL" if sig.get("be") else "SL"
                    exit_p = sig["sl"]
                    break
                if b["l"] <= sig["tp"]:
                    hit = "TP"
                    exit_p = sig["tp"]
                    break
            sig["checked_until_ts"] = b["t"] + 900

        age_h = (now.timestamp() - sig["created_ts"]) / 3600.0
        if hit is None and age_h >= sig["max_hours"]:
            hit = "EXPIRED"
            exit_p = px

        if hit:
            r_mult = ((exit_p - entry) if side == "LONG" else (entry - exit_p)) / risk
            pips = ((exit_p - entry) if side == "LONG" else (entry - exit_p)) / sym_cfg["pip"]
            if hit == "TP":
                result = "WIN"
            elif hit == "SL":
                result = "LOSS"
            elif hit == "TRAIL":
                result = ("WIN" if r_mult > 0.1
                          else "BREAKEVEN" if r_mult > -0.1 else "LOSS")
            else:
                result = "EXPIRED"
            sig.update({"result": result, "exit": round(exit_p, 6),
                        "pips": round(pips, 1), "R": round(r_mult, 2),
                        "age_h": round(age_h, 1), "closed_at": now.isoformat()})
            resolved.append(sig)
        else:
            still.append(sig)

    st["open"] = still
    for sig in resolved:
        st["history"].append(sig)
        st["history"] = st["history"][-200:]
        sm = st["stats"]
        sm["total"] += 1
        pips = sig.get("pips", 0.0)
        R = sig.get("R", 0.0)
        sm["pips"] = round(sm["pips"] + pips, 1)
        sm["R"] = round(sm["R"] + R, 2)
        if sig["result"] == "WIN":
            sm["wins"] += 1
        elif sig["result"] == "LOSS":
            sm["losses"] += 1
        elif sig["result"] == "BREAKEVEN":
            sm["breakeven"] += 1
        else:
            sm["expired"] += 1
        bs = sm.setdefault("by_sym", {}).setdefault(sig["symbol"], {
            "total": 0, "wins": 0, "losses": 0, "pips": 0.0, "R": 0.0})
        bs["total"] += 1
        bs["pips"] = round(bs["pips"] + pips, 1)
        bs["R"] = round(bs["R"] + R, 2)
        if sig["result"] == "WIN":
            bs["wins"] += 1
        elif sig["result"] == "LOSS":
            bs["losses"] += 1

        if sig["result"] == "LOSS":
            st["cooldown"][sig["symbol"]] = (
                now.timestamp() + COOLDOWN_LOSS_MIN * 60)
            st["loss_streak"] = st.get("loss_streak", 0) + 1
            if st["loss_streak"] >= MAX_CONSEC_LOSSES:
                st["breaker_until"] = (
                    now.timestamp() + CIRCUIT_BREAKER_HOURS * 3600)
                st["loss_streak"] = 0
        elif sig["result"] in ("WIN", "BREAKEVEN"):
            st["loss_streak"] = 0
    return resolved


# ─────────────────────────────── TELEGRAM ───────────────────────────────
def _chunk(text, n=3900):
    while text:
        yield text[:n]
        text = text[n:]


def send_tg(text, st, key=None):
    h = hash_msg(text)
    if key and st.get("last_msg_hash") == (key + h):
        return
    if key:
        st["last_msg_hash"] = key + h
    try:
        os.makedirs("signals", exist_ok=True)
        fn = f"signals/{datetime.datetime.now(UTC).strftime('%Y%m%d')}.log"
        with open(fn, "a") as f:
            f.write(f"\n\n=== {datetime.datetime.now(UTC).isoformat()} ===\n{text}\n")
    except Exception:
        pass
    tk = os.environ.get("TG_TOKEN")
    ck = os.environ.get("TG_CHAT")
    if not (tk and ck):
        print(text)
        return
    url = f"https://api.telegram.org/bot{tk}/sendMessage"
    for part in _chunk(text):
        try:
            r = requests.post(url,
                              data={"chat_id": ck, "text": part}, timeout=15)
            if r.status_code != 200:
                print(f"[tg] FAIL {r.status_code} {r.text[:200]}")
        except Exception as e:
            print(f"[tg] {e}")


def fmt_signal(sig, notes):
    arrow = "🟢 BUY" if sig["side"] == "LONG" else "🔴 SELL"
    pip = SYMBOLS[sig["symbol"]]["pip"]
    sl_pips = sig["risk"] / pip
    tp_pips = abs(sig["tp"] - sig["entry"]) / pip
    lines = [
        f"<b>{sig['symbol']}</b> · SMC · [{sig.get('grade','?')} · {sig.get('score','?')}]",
        f"{arrow} @ {sig['entry']:.5f}",
        f" SL {sig['sl']:.5f} ({sl_pips:.0f}p) · "
        f"TP {sig['tp']:.5f} ({tp_pips:.0f}p · {sig['rr']}R)",
        f" Why: {sig['why']}",
    ]
    if notes:
        lines.append(" " + " · ".join(notes))
    return "\n".join(lines)


def fmt_result(sig):
    ic = {"WIN": "🟢", "LOSS": "🔴",
          "BREAKEVEN": "🟡", "EXPIRED": "⚪"}.get(sig["result"], "⚪")
    arr = "BUY" if sig["side"] == "LONG" else "SELL"
    return (f"{ic} <b>{sig['symbol']}</b> {sig['result']} · {arr} "
            f"{sig['entry']:.5f} → {sig['exit']:.5f} · "
            f"{sig['pips']:+.0f}p · {sig['R']:+.2f}R · {sig['age_h']}h")


def fmt_stats(st):
    sm = st["stats"]
    if sm["total"] == 0:
        return ""
    wr = (sm["wins"] / max(1, sm["wins"] + sm["losses"])) * 100
    lines = [f"📊 STATS ({sm['total']} trades · WR {wr:.0f}% · R {sm['R']:+.2f})"]
    for sym, bs in sm.get("by_sym", {}).items():
        if bs["total"] == 0:
            continue
        w = bs["wins"]
        l = bs["losses"]
        bwr = (w / max(1, w + l)) * 100
        lines.append(f"  {sym}: {bs['total']} · WR {bwr:.0f}% · {bs['pips']:+.0f}p")
    return "\n".join(lines)


# ─────────────────────────────── CYCLE ───────────────────────────────
def cycle(st, now):
    feed = Feed(st)

    # 1) update open trades FIRST (uses only M15 of open symbols)
    resolved = update_open(st, feed, now)
    for sig in resolved:
        send_tg(fmt_result(sig), st, key="res:")

    if len(st["open"]) >= MAX_OPEN_TOTAL:
        print(f"[cap] open {len(st['open'])}/{MAX_OPEN_TOTAL}")
        return
    if now.timestamp() < st.get("breaker_until", 0):
        left = (st["breaker_until"] - now.timestamp()) / 60
        print(f"[breaker] {left:.0f}m left")
        return
    if not is_open_now(now):
        print("[skip] market closed")
        return

    events = fetch_news_events()
    blackout, ev = news_blackout(now, events)
    if blackout:
        print(f"[skip] news blackout: {ev['title']}")
        return
    dxy = fetch_dxy_change()

    cluster_used = {t["cluster"] for t in st["open"]}

    # 2) NEW setups — lazy fetch (H1 gate first, only then M15/H4)
    for sym, cfg in SYMBOLS.items():
        if now.timestamp() < st.get("cooldown", {}).get(sym, 0):
            print(f"[skip] {sym} cooldown")
            continue
        if any(t["symbol"] == sym for t in st["open"]):
            continue
        if cfg["cluster"] in cluster_used:
            print(f"[skip] {sym} cluster {cfg['cluster']}")
            continue

        # --- cheap gate: H1 only ---
        h1_closed, _ = feed.bars(cfg["td"], "1h", 1.0, ttl_sec=3300)
        if not h1_closed or len(h1_closed) < 100:
            print(f"[skip] {sym} h1")
            continue

        adx = compute_adx(h1_closed, 14)
        if adx < MIN_ADX:
            print(f"[skip] {sym} ADX {adx:.0f}")
            continue

        qe, qerr = qe_bias(h1_closed)
        if not qe:
            print(f"[skip] {sym} qe {qerr}")
            continue
        if qe["regime"] == "RANGE":
            print(f"[skip] {sym} RANGE")
            continue
        bias_dir = 1 if qe["regime"] == "UP" else -1
        if bias_dir == 1 and qe["zone"] == "premium":
            print(f"[skip] {sym} LONG@premium")
            continue
        if bias_dir == -1 and qe["zone"] == "discount":
            print(f"[skip] {sym} SHORT@discount")
            continue

        # --- expensive fetch: only after H1 gates pass ---
        m15_closed, m15_all = feed.bars(cfg["td"], "15min", 0.25, ttl_sec=1500)
        h4_closed, _        = feed.bars(cfg["td"], "4h",    4.0,  ttl_sec=13800)
        if not m15_closed or not h4_closed:
            print(f"[skip] {sym} tf")
            continue

        spot = m15_all[-1]["c"]
        m15_atr = atr_last(m15_closed, 14)
        h1_atr  = atr_last(h1_closed, 14)
        h4_atr  = atr_last(h4_closed, 14)
        if m15_atr <= 0 or h1_atr <= 0:
            continue

        vr = vol_ratio_last(m15_closed)
        if vr is None and cfg["vol_na_blocks"]:
            print(f"[skip] {sym} no volume")
            continue
        if vr is not None and vr < VOL_MIN_RATIO:
            print(f"[skip] {sym} vol {vr:.2f}x")
            continue

        h4_pois  = build_poi_list(h4_closed, "H4")
        h1_pois  = build_poi_list(h1_closed, "H1")
        m15_pois = build_poi_list(m15_closed, "M15")
        h4_liq   = find_liquidity(h4_closed, 3)
        h1_liq   = find_liquidity(h1_closed, 3)
        m15_liq  = find_liquidity(m15_closed, 2)

        setups = find_smc_setups(h4_pois, h1_pois, m15_pois, m15_closed, spot,
                                 m15_atr, h1_atr, h4_atr, h1_liq, h4_liq, bias_dir)
        if not setups:
            bo = find_bos_setup(m15_closed, spot, m15_atr, m15_liq, bias_dir)
            if bo:
                setups = [bo]
        if not setups:
            print(f"[scan] {sym} no setup (ADX {adx:.0f} "
                  f"bias {'UP' if bias_dir == 1 else 'DOWN'})")
            continue

        for setup in setups:
            if gate_dxy_block(setup["side"], dxy, cfg["usd_sign"]):
                print(f"[skip] {sym} DXY block")
                continue
            t, err = build_from_setup(setup, cfg, spot, m15_atr, h1_atr)
            if not t:
                print(f"[skip] {sym} {err}")
                continue
            ctx = {"dxy": dxy, "vol_ratio": vr}
            grade, score, notes = grade_trade(t, ctx, cfg)
            if grade not in ("A", "B"):
                print(f"[skip] {sym} grade {grade} ({score})")
                continue

            sig = {**t, "symbol": sym, "cluster": cfg["cluster"],
                   "grade": grade, "score": score,
                   "created_at": now.isoformat(),
                   "created_ts": now.timestamp(),
                   "checked_until_ts": now.timestamp(),
                   "be": False,
                   "max_hours": KIND_HOLD_HOURS.get(t["kind"], MAX_HOURS_OPEN)}
            st["open"].append(sig)
            cluster_used.add(cfg["cluster"])
            print(f"[fire] {sym} {sig['side']} {sig['kind']} @ {sig['entry']:.5f} "
                  f"SL {sig['sl']:.5f} TP {sig['tp']:.5f} RR {sig['rr']}")
            send_tg(fmt_signal(sig, notes), st, key="sig:")
            if len(st["open"]) >= MAX_OPEN_TOTAL:
                break

    # 3) heartbeat (max 1/hr) — served from cache, cheap
    last_hb = st.get("last_heartbeat")
    show_hb = True
    if last_hb:
        try:
            lt = datetime.datetime.fromisoformat(last_hb)
            if lt.tzinfo is None:
                lt = lt.replace(tzinfo=UTC)
            if (now - lt).total_seconds() < HEARTBEAT_HOURS * 3600:
                show_hb = False
        except Exception:
            pass
    if show_hb:
        lines = [f"⏱ <b>{now.astimezone(PKT).strftime('%H:%M PKT')}</b> · "
                 f"open {len(st['open'])}/{MAX_OPEN_TOTAL} · "
                 f"cred {st['credit_used']}/{CREDIT_DAILY_CAP}"]
        for sym, cfg in SYMBOLS.items():
            h1_closed, _ = feed.bars(cfg["td"], "1h", 1.0, ttl_sec=3300)
            if not h1_closed:
                lines.append(f"  {sym}: data missing")
                continue
            qe, _ = qe_bias(h1_closed)
            if not qe:
                lines.append(f"  {sym}: qe fail")
                continue
            adx = compute_adx(h1_closed, 14)
            lines.append(f"  {sym}: {qe['regime']} · zone {qe['zone']} · "
                         f"adx {adx:.0f} · pct {qe['pct']:+.2f}")
        stats = fmt_stats(st)
        if stats:
            lines.append(stats)
        send_tg("\n".join(lines), st, key="hb:")
        st["last_heartbeat"] = now.isoformat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=1800)
    a = ap.parse_args()

    _load_env_file()   # idempotent guard — already loaded at import
    print(f"[env] TD={'ok' if os.environ.get('TWELVEDATA_KEY') else 'MISSING'} "
          f"TG={'ok' if (os.environ.get('TG_TOKEN') and os.environ.get('TG_CHAT')) else 'MISSING'}")

    st = load_state()
    if a.loop:
        while True:
            try:
                cycle(st, datetime.datetime.now(UTC))
                save_state(st)
            except Exception as e:
                print("[err]", e)
                import traceback
                traceback.print_exc()
            time.sleep(a.interval)
    else:
        cycle(st, datetime.datetime.now(UTC))
        save_state(st)
        print(f"[done] credits {st['credit_used']}/{CREDIT_DAILY_CAP}")


if __name__ == "__main__":
    main()
