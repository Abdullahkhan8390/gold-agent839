"""sitecustomize.py — auto-loaded when PYTHONPATH includes repo root.
Adds browser-like headers to every websocket.create_connection call and
retries once WITHOUT the Origin header (some Cloudflare configs reject it).
No proxy logic here — torsocks handles Tor routing."""
import os

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

try:
    import websocket
except Exception:
    websocket = None

if websocket is not None:
    _orig_cc = websocket.create_connection

    def _cc(url, *a, **kw):
        hdr = kw.get("header")
        if isinstance(hdr, dict):
            hdr = ["%s: %s" % (k, v) for k, v in hdr.items()]
        hdr = list(hdr or [])
        if not any(str(h).lower().startswith("user-agent") for h in hdr):
            hdr.append("User-Agent: " + UA)
        if not any(str(h).lower().startswith("accept-language") for h in hdr):
            hdr.append("Accept-Language: en-US,en;q=0.9")
        kw["header"] = hdr
        try:
            return _orig_cc(url, *a, **kw)
        except Exception as e1:
            kw2 = {k: v for k, v in kw.items() if k != "origin"}
            kw2["suppress_origin"] = True
            try:
                ws = _orig_cc(url, *a, **kw2)
                print("[patch] connected WITHOUT Origin header")
                return ws
            except Exception:
                raise e1

    websocket.create_connection = _cc
