#!/usr/bin/env python3
"""
agent.py  v17.0  —  SMC ONLY.
QE (Quad Envelope) = bias / zone / regime SOURCE ONLY. Never a signal.
"""

import os, sys, json, time, math, hashlib, argparse
from datetime import datetime, timezone, timedelta
import requests

# ─────────────────────────────────────────────────────────── CONFIG
CFG = dict(
    td_key      = os.getenv("TWELVEDATA_KEY", ""),
    state_file  = os.getenv("STATE_FILE", "state_v17.json"),
    tg_token    = os.getenv("TG_TOKEN", ""),
    tg_chat     = os.getenv("TG_CHAT", ""),

    credit_daily_cap = 700,
    credit_per_min   = 8,

    max_open_total   = 2,
    max_open_cluster = 1,

    cooldown_loss_min = 120,
    breaker_losses    = 2,
    breaker_minutes   = 240,

    min_rr        = 2.0,
    min_adx       = 25.0,
    min_vol_ratio = 0.70,
    min_stop_atr  = 1.0,    # SL >= this * M15 ATR
    zone_dead     = 0.25,   # |z| < this -> mid range, no trade
    zone_extreme  = 2.0,    # |z| > this -> chasing, no trade

    swing_n       = 3,
    bars          = 300,
    heartbeat_min = 60,
    nearmiss_max  = 3,
)

# pip = price unit for "pips" stat.  spread_pips = your broker's spread, VERIFY IT.
SYMBOLS = {
    "XAUUSD": dict(td="XAU/USD", pip=0.10,   spread_pips=3.0,  max_spread_pips=8.0,
                   cluster="METAL",  sessions=["london", "ny"],   vol_missing="block"),
    "BTCUSD": dict(td="BTC/USD", pip=1.0,    spread_pips=30.0, max_spread_pips=80.0,
                   cluster="CRYPTO", sessions=["24x7"],           vol_missing="warn"),
    "EURUSD": dict(td="EUR/USD", pip=0.0001, spread_pips=1.0,  max_spread_pips=2.5,
                   cluster="FX",     sessions=["london", "ny"],   vol_missing="warn"),
    "GBPUSD": dict(td="GBP/USD", pip=0.0001, spread_pips=1.5,  max_spread_pips=3.0,
                   cluster="FX",     sessions=["london", "ny"],   vol_missing="warn"),
    "USDJPY": dict(td="USD/JPY", pip=0.01,   spread_pips=1.0,  max_spread_pips=2.5,
                   cluster="FX",     sessions=["tokyo", "ny"],    vol_missing="warn"),
}

SESS = dict(tokyo=(0, 8), london=(7, 16), ny=(12, 21))   # UTC hours

# ─────────────────────────────────────────────────────────── STATE
def load_state():
    if os.path.exists(CFG["state_file"]):
        try:
            s = json.load(open(CFG["state_file"]))
            s.setdefault("open", []); s.setdefault("closed", [])
            s.setdefault("cooldown", {}); s.setdefault("credit_used", 0)
            s.setdefault("credit_date", ""); s.setdefault("breaker_until", 0)
            s.setdefault("last_hb", 0); s.setdefault("last_msg", "")
            s.setdefault("nearmiss", [])
            return s
        except Exception:
            pass
    return dict(open=[], closed=[], cooldown={}, credit_used=0, credit_date="",
                breaker_until=0, last_hb=0, last_msg="", nearmiss=[])

def save_state(s):
    tmp = CFG["state_file"] + ".tmp"
    json.dump(s, open(tmp, "w"), indent=1)
    os.replace(tmp, CFG["state_file"])

# ─────────────────────────────────────────────────────────── FEED
class Feed:
    def __init__(self, key, state):
        self.key, self.state = key, state
        self.mem = {}
        self._win = time.time(); self._used = 0

    def _spend(self, n=1):
        today = datetime.now(timezone.utc).date().isoformat()
        if self.state["credit_date"] != today:
            self.state["credit_date"] = today
            self.state["credit_used"] = 0
        if self.state["credit_used"] + n > CFG["credit_daily_cap"]:
            return False
        now = time.time()
        if now - self._win >= 60:
            self._win, self._used = now, 0
        if self._used + n > CFG["credit_per_min"]:
            time.sleep(max(1, 61 - (now - self._win)))
            self._win, self._used = time.time(), 0
        self._used += n
        self.state["credit_used"] += n
        return True

    def candles(self, td_sym, interval, ttl=900):
        k = f"{td_sym}|{interval}"
        if k in self.mem and time.time() - self.mem[k][0] < ttl:
            return self.mem[k][1]
        if not self._spend(1):
            return None
        try:
            r = requests.get("https://api.twelvedata.com/time_series", timeout=20, params=dict(
                symbol=td_sym, interval=interval, outputsize=CFG["bars"],
                apikey=self.key, format="JSON"))
            j = r.json()
            if "values" not in j:
                return None
            rows = list(reversed(j["values"]))
            out = []
            for x in rows:
                out.append(dict(
                    t=x["datetime"],
                    o=float(x["open"]), h=float(x["high"]),
                    l=float(x["low"]),  c=float(x["close"]),
                    v=float(x["volume"]) if x.get("volume") not in (None, "") else None))
            # TwelveData ka last candle = FORMING bar. Drop it.
            if len(out) > 5:
                out = out[:-1]
            self.mem[k] = (time.time(), out)
            return out
        except Exception:
            return None

# ─────────────────────────────────────────────────────────── INDICATORS
def atr(c, n=14):
    if len(c) < n + 1: return 0.0
    tr = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i-1]["c"]),
              abs(c[i]["l"] - c[i-1]["c"])) for i in range(1, len(c))]
    return sum(tr[-n:]) / n

def adx(c, n=14):
    if len(c) < n * 2 + 2: return 0.0
    tr, pdm, ndm = [], [], []
    for i in range(1, len(c)):
        h, l, pc = c[i]["h"], c[i]["l"], c[i-1]["c"]
        ph, pl = c[i-1]["h"], c[i-1]["l"]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
        up, dn = h - ph, pl - l
        pdm.append(up if (up > dn and up > 0) else 0.0)
        ndm.append(dn if (dn > up and dn > 0) else 0.0)
    def wilder(xs):
        s = sum(xs[:n]); out = [s]
        for x in xs[n:]:
            s = s - s / n + x; out.append(s)
        return out
    aw, pw, nw = wilder(tr), wilder(pdm), wilder(ndm)
    dx = []
    for i in range(len(aw)):
        if aw[i] == 0: dx.append(0.0); continue
        pdi, ndi = 100 * pw[i] / aw[i], 100 * nw[i] / aw[i]
        s = pdi + ndi
        dx.append(0.0 if s == 0 else 100 * abs(pdi - ndi) / s)
    if len(dx) < n: return 0.0
    a = sum(dx[:n]) / n
    for d in dx[n:]:
        a = (a * (n - 1) + d) / n
    return a

def vol_ratio(c, n=20):
    vs = [x["v"] for x in c if x.get("v") is not None]
    if len(vs) < n + 2: return None
    cur = vs[-1]; avg = sum(vs[-1-n:-1]) / n
    return cur / avg if avg > 0 else None

# ─────────────────────────────────────────────────────────── QE (BIAS ONLY)
def qe(c, period=20, k=2.0):
    """Quad Envelope — returns bias/zone/regime ONLY. No signals."""
    closes = [x["c"] for x in c]
    if len(closes) < period + 5: return None
    seg = closes[-period:]
    base = sum(seg) / period
    dev = math.sqrt(sum((v - base) ** 2 for v in seg) / period)
    last = closes[-1]
    z = (last - base) / dev if dev > 0 else 0.0
    if   z < -k: regime = "DOWN"
    elif z >  k: regime = "UP"
    else:        regime = "RANGE"
    return dict(base=base, dev=dev, z=z, regime=regime,
                bias=max(-1.0, min(1.0, z / k)),
                up=base + k * dev, lo=base - k * dev)

# ─────────────────────────────────────────────────────────── SMC
def pivots(c, n=3):
    hi, lo = [], []
    for i in range(n, len(c) - n):
        sh = max(c[j]["h"] for j in range(i - n, i + n + 1))
        sl = min(c[j]["l"] for j in range(i - n, i + n + 1))
        if c[i]["h"] == sh: hi.append(i)
        if c[i]["l"] == sl: lo.append(i)
    return hi, lo

def find_obs(c, a, disp_mult=1.2):
    """Order blocks: last opposite candle before a displacement leg."""
    out = []
    for i in range(1, len(c) - 1):
        nxt, cur = c[i + 1], c[i]
        if abs(nxt["c"] - nxt["o"]) < disp_mult * a: continue
        if nxt["c"] > nxt["o"] and cur["c"] < cur["o"]:
            d = 1
        elif nxt["c"] < nxt["o"] and cur["c"] > cur["o"]:
            d = -1
        else:
            continue
        out.append(dict(lo=min(cur["l"], cur["o"]), hi=max(cur["h"], cur["o"]),
                        dir=d, idx=i))
    return out

def dedupe_pois(pois, tol):
    out = []
    for p in pois:
        mid = (p["lo"] + p["hi"]) / 2
        if any(abs(mid - (q["lo"] + q["hi"]) / 2) < tol for q in out):
            continue
        out.append(p)
    return out

def poi_alive(poi, c):
    """Invalidate if price closed through the far edge."""
    for x in c[poi["idx"] + 2:]:
        if poi["dir"] == 1  and x["c"] < poi["lo"]: return False
        if poi["dir"] == -1 and x["c"] > poi["hi"]: return False
    return True

# ─────────────────────────────────────────────────────────── GATES
def session_ok(sym_cfg, dt):
    if dt.weekday() >= 5 and "24x7" not in sym_cfg["sessions"]:
        return False, "weekend"
    if "24x7" in sym_cfg["sessions"]:
        return True, ""
    h = dt.hour
    for s in sym_cfg["sessions"]:
        a, b = SESS[s]
        if a <= h < b:
            return True, ""
    return False, "session"

def cluster_open(state, cluster):
    return sum(1 for t in state["open"] if t["cluster"] == cluster)

# ─────────────────────────────────────────────────────────── SIGNAL
def build_setup(sym, cfg, m15, h1, h4, qe_h1, qe_h4, state, now):
    """Returns (trade, None) or (None, reason)."""

    # --- gate: circuit breaker -------------------------------------
    if now.timestamp() < state["breaker_until"]:
        left = (state["breaker_until"] - now.timestamp()) / 60
        return None, f"breaker ({left:.0f}m left)"

    # --- gate: cooldown --------------------------------------------
    cd = state["cooldown"].get(sym, 0)
    if now.timestamp() < cd:
        return None, "cooldown"

    # --- gate: session ---------------------------------------------
    ok, why = session_ok(cfg, now)
    if not ok: return None, why

    # --- gate: open caps -------------------------------------------
    if len(state["open"]) >= CFG["max_open_total"]:
        return None, "max open"
    if cluster_open(state, cfg["cluster"]) >= CFG["max_open_cluster"]:
        return None, "cluster open"
    if any(t["symbol"] == sym for t in state["open"]):
        return None, "already open"

    # --- gate: QE regime / bias ------------------------------------
    if qe_h1 is None or qe_h4 is None:
        return None, "no qe"
    if qe_h1["regime"] == "RANGE":
        return None, "H1 RANGE blocks continuation"
    if abs(qe_h1["bias"]) < 0.30:
        return None, "H1 bias flat"

    direction = 1 if qe_h1["bias"] > 0 else -1
    if qe_h4["bias"] * direction <= 0:
        return None, "H4 bias disagrees"

    # --- gate: zone (don't sell discount / don't buy extremes) -----
    z = qe_h1["z"]
    if direction * z < CFG["zone_dead"]:
        return None, f"wrong zone z={z:+.2f}"
    if abs(z) > CFG["zone_extreme"]:
        return None, f"extended z={z:+.2f}"

    # --- gate: ADX / volume / spread -------------------------------
    ax = adx(h1)
    if ax < CFG["min_adx"]:
        return None, f"ADX {ax:.0f}"

    vr = vol_ratio(m15)
    if vr is None:
        if cfg["vol_missing"] == "block":
            return None, "vol N/A"
    elif vr < CFG["min_vol_ratio"]:
        return None, f"vol {vr:.2f}x"

    if cfg["spread_pips"] > cfg["max_spread_pips"]:
        return None, "spread too wide"

    # --- POIs from H1 ----------------------------------------------
    a15 = atr(m15, 14); a1 = atr(h1, 14)
    if a15 <= 0 or a1 <= 0:
        return None, "no atr"

    pois = dedupe_pois(find_obs(h1, a1), tol=0.25 * a1)
    pois = [p for p in pois if poi_alive(p, h1) and p["dir"] == direction]
    if not pois:
        return None, "no POI"

    px = m15[-1]["c"]
    tapped = None
    for p in pois:
        if p["lo"] - 0.25 * a1 <= px <= p["hi"] + 0.25 * a1:
            tapped = p; break
    if not tapped:
        return None, "no tap"

    # --- M15 MSS confirmation --------------------------------------
    hi, lo = pivots(m15, CFG["swing_n"])
    if direction == 1:
        if not hi: return None, "no swing"
        lvl = m15[hi[-1]]["h"]
        broke = any(m15[i]["c"] > lvl for i in range(len(m15) - 3, len(m15)))
        if not broke: return None, "waiting MSS"
        swing_idx = hi[-1]
        sw_lo = min(m15[j]["l"] for j in range(max(0, swing_idx - 5), swing_idx + 1))
        sl = min(sw_lo, tapped["lo"]) - 0.25 * a15
        entry = m15[-1]["c"]
        risk = entry - sl
        why = f"BOS M15 above {lvl:.{2}f}"
    else:
        if not lo: return None, "no swing"
        lvl = m15[lo[-1]]["l"]
        broke = any(m15[i]["c"] < lvl for i in range(len(m15) - 3, len(m15)))
        if not broke: return None, "waiting MSS"
        swing_idx = lo[-1]
        sw_hi = max(m15[j]["h"] for j in range(max(0, swing_idx - 5), swing_idx + 1))
        sl = max(sw_hi, tapped["hi"]) + 0.25 * a15
        entry = m15[-1]["c"]
        risk = sl - entry
        why = f"BOS M15 below {lvl:.{2}f}"

    if risk <= 0: return None, "bad risk"

    # --- gate: stop sanity -----------------------------------------
    if risk < CFG["min_stop_atr"] * a15:
        return None, f"stop {risk:.2f} < {CFG['min_stop_atr']}xATR"

    # --- target: nearest H1 opposing swing, else 3R ----------------
    h1_hi, h1_lo = pivots(h1, CFG["swing_n"])
    tp = None
    if direction == 1:
        cands = [h1[i]["h"] for i in h1_hi if h1[i]["h"] > entry + CFG["min_rr"] * risk]
        tp = min(cands) if cands else entry + 3 * risk
        tp = min(tp, entry + 4 * risk)
    else:
        cands = [h1[i]["l"] for i in h1_lo if h1[i]["l"] < entry - CFG["min_rr"] * risk]
        tp = max(cands) if cands else entry - 3 * risk
        tp = max(tp, entry - 4 * risk)

    rr = abs(tp - entry) / risk
    if rr < CFG["min_rr"]:
        return None, f"RR {rr:.1f}"

    grade = "A" if (rr >= 3.0 and ax >= 30 and (vr or 0) >= 1.0) else "B"

    trade = dict(
        symbol=sym, cluster=cfg["cluster"], dir=direction,
        entry=round(entry, 5), sl=round(sl, 5), tp=round(tp, 5),
        risk=round(risk, 5), rr=round(rr, 2), grade=grade, why=why,
        adx=round(ax), vol=(round(vr, 2) if vr else None),
        z=round(z, 2), pip=cfg["pip"],
        ts=now.timestamp(), be=False, trail=False)
    return trade, None

# ─────────────────────────────────────────────────────────── MONITOR
def monitor(state, feed, now):
    closed_now = []
    for t in list(state["open"]):
        m15 = feed.candles(SYMBOLS[t["symbol"]]["td"], "15min", ttl=60)
        if not m15: continue
        cur = m15[-1]
        hit_sl = (cur["l"] <= t["sl"]) if t["dir"] == 1 else (cur["h"] >= t["sl"])
        hit_tp = (cur["h"] >= t["tp"]) if t["dir"] == 1 else (cur["l"] <= t["tp"])

        if hit_sl and hit_tp:
            hit_tp = False   # conservative: SL first
        if not (hit_sl or hit_tp):
            # break-even move at +1R
            px = cur["c"]
            if not t["be"]:
                if (t["dir"] == 1 and px >= t["entry"] + t["risk"]) or \
                   (t["dir"] == -1 and px <= t["entry"] - t["risk"]):
                    t["sl"] = t["entry"]; t["be"] = True
            continue

        exit_px = t["sl"] if hit_sl else t["tp"]
        pips = (exit_px - t["entry"]) / t["pip"] * t["dir"]
        r = (exit_px - t["entry"]) / t["risk"] * t["dir"]
        win = r > 0
        t.update(exit=round(exit_px, 5), pips=round(pips, 1), r=round(r, 2),
                 closed=now.timestamp(), win=win)
        state["open"].remove(t)
        state["closed"].append(t)
        closed_now.append(t)

        if not win:
            state["cooldown"][t["symbol"]] = now.timestamp() + CFG["cooldown_loss_min"] * 60
            # consecutive losses -> breaker
            tail = state["closed"][-CFG["breaker_losses"]:]
            if len(tail) == CFG["breaker_losses"] and all(not x["win"] for x in tail):
                state["breaker_until"] = now.timestamp() + CFG["breaker_minutes"] * 60
    return closed_now

# ─────────────────────────────────────────────────────────── TELEGRAM
def send(text, state, key=None):
    h = hashlib.md5(text.encode()).hexdigest()
    if key != "hb" and h == state.get("last_msg"):
        return
    state["last_msg"] = h
    if not (CFG["tg_token"] and CFG["tg_chat"]):
        print(text); return
    try:
        requests.post(f"https://api.telegram.org/bot{CFG['tg_token']}/sendMessage",
                      json=dict(chat_id=CFG["tg_chat"], text=text,
                                parse_mode="HTML"), timeout=15)
    except Exception:
        print(text)

def fmt_sig(t):
    arrow = "🟢 BUY" if t["dir"] == 1 else "🔴 SELL"
    g = "🥇 A" if t["grade"] == "A" else "⚠️ B"
    rr_pips = abs(t["tp"] - t["entry"]) / t["pip"]
    sl_pips = t["risk"] / t["pip"]
    z = f"{t['vol']:.2f}x" if t["vol"] else "N/A"
    return (f"<b>{t['symbol']}</b> · SMC · {g} [{t['grade']}]\n"
            f"{arrow} @ {t['entry']}\n"
            f"SL {t['sl']} ({sl_pips:.0f}p) · TP {t['tp']} ({rr_pips:.0f}p · {t['rr']}R)\n"
            f"Why: {t['why']}\n"
            f"ADX {t['adx']} · vol {z} · z={t['z']:+.2f}")

# ─────────────────────────────────────────────────────────── CYCLE
def cycle(state, once=False):
    now = datetime.now(timezone.utc)
    feed = Feed(CFG["td_key"], state)

    closed = monitor(state, feed, now)
    for t in closed:
        icon = "🟢 WIN" if t["win"] else "🔴 LOSS"
        send(f"{icon} · {t['symbol']} {t['dir']:+d} · {t['pips']:+.0f}p · "
             f"{t['r']:+.2f}R · {((t['closed']-t['ts'])/3600):.1f}h", state, key="res")

    nearmiss = []
    for sym, cfg in SYMBOLS.items():
        m15 = feed.candles(cfg["td"], "15min", ttl=60)
        h1  = feed.candles(cfg["td"], "1h",    ttl=900)
        h4  = feed.candles(cfg["td"], "4h",    ttl=3600)
        if not (m15 and h1 and h4):
            nearmiss.append(f"{sym}: data missing"); continue

        qe_h1, qe_h4 = qe(h1), qe(h4)
        trade, reason = build_setup(sym, cfg, m15, h1, h4, qe_h1, qe_h4, state, now)
        if trade:
            state["open"].append(trade)
            send(fmt_sig(trade), state, key="sig")
        else:
            nearmiss.append(f"{sym}: {reason}")

    # hourly heartbeat — max 1/hr, deduped
    if now.timestamp() - state["last_hb"] > CFG["heartbeat_min"] * 60:
        state["last_hb"] = now.timestamp()
        lines = [f"⏱ <b>{now:%H:%M} UTC</b> · open {len(state['open'])}/{CFG['max_open_total']}"]
        for sym, cfg in SYMBOLS.items():
            h1 = feed.candles(cfg["td"], "1h", ttl=900)
            if not h1: continue
            q = qe(h1)
            if not q: continue
            lines.append(f"  {sym}: {q['regime']} · bias {q['bias']:+.2f} · z {q['z']:+.2f}")
        uniq = list(dict.fromkeys(nearmiss))[:CFG["nearmiss_max"]]
        if uniq:
            lines.append("🚫 " + " | ".join(uniq))
        send("\n".join(lines), state, key="hb")

    save_state(state)
    if once:
        print(f"[ok] credits {state['credit_used']}/{CFG['credit_daily_cap']} · "
              f"open {len(state['open'])}")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=1800)
    a = ap.parse_args()
    state = load_state()
    if a.loop:
        while True:
            try: cycle(state)
            except Exception as e: print("[err]", e)
            time.sleep(a.interval)
    else:
        cycle(state, once=True)

if __name__ == "__main__":
    main()
  
