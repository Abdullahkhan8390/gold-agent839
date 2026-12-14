"""sitecustomize.py — Python khud load karta hai (PYTHONPATH=. ke sath)."""
import os
import builtins

try:
    import websocket
except Exception as e:
    print(f"[patch] websocket import failed: {e}")
    websocket = None

USE_TOR = os.environ.get("USE_TOR", "0") == "1"
TOR_HOST, TOR_PORT = "127.0.0.1", 9050
print(f"[patch] sitecustomize loaded · USE_TOR={USE_TOR}")

if websocket is not None:
    def _deriv_connect(url, timeout=15):
        t = timeout if timeout and timeout >= 12 else 15
        kw = {"timeout": t, "origin": "https://app.deriv.com"}
        if USE_TOR:
            kw.update({"http_proxy_host": TOR_HOST,
                       "http_proxy_port": TOR_PORT,
                       "proxy_type": "socks5"})
        return websocket.create_connection(url, **kw)

    builtins._deriv_connect = _deriv_connect

    if USE_TOR:
        _orig_cc = websocket.create_connection
        def _cc_patched(*a, **kw):
            kw.setdefault("http_proxy_host", TOR_HOST)
            kw.setdefault("http_proxy_port", TOR_PORT)
            kw.setdefault("proxy_type", "socks5")
            if not kw.get("timeout"):
                kw["timeout"] = 15
            return _orig_cc(*a, **kw)
        websocket.create_connection = _cc_patched
        print("[patch] create_connection -> Tor socks5 patched")
