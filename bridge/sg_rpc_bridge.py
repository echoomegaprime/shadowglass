#!/usr/bin/env python3
"""ShadowGlass REST->RPC bridge shim (FORGE).

Restores the `claude.shadowglass.*` SDK-gate capabilities after the original
HAMMER-Windows REST bridge (sg_bridge.py, :9777, CDP-driven) was lost in the
Dec 6 HAMMER Linux reinstall.

The gate caps POST REST endpoints identical to the old bridge surface
(/targets, /js, /nav, ...). No :9777 listener existed anywhere in the fleet.
What IS live is the ShadowGlass Commander browser extension (v1.4.0) on
QUENCH, reachable through its relay at http://127.0.0.1:9780 (SSH reverse
tunnel to FORGE loopback) speaking POST /rpc with a {type, ...params}
protocol. This shim translates each REST endpoint into the relay RPC
equivalents — mappings are taken from the extension's own source
(echoomegaprime/echo-shadowglass-extension, src-ext/background.ts +
content.ts + cdp.ts) and verified live against the relay.

Mapped endpoints (REST -> RPC):
  /up        -> GET /status + rpc ping
  /targets   -> rpc tabs_list
  /open      -> rpc tabs_new            {url}
  /close     -> rpc tabs_close          {id}
  /nav       -> rpc navigate            {tabId, url}
  /text      -> rpc page_content        {tabId, limit}   (body -> text)
  /js        -> rpc cdp_evaluate        {tabId, expression}
  /click     -> rpc click               {tabId, selector}
  /clicktext -> rpc click_text          {tabId, text}    (cap's `tag` has no
                RPC counterpart; the extension searches all clickable tags)
  /fill      -> rpc fill                {tabId, selector, text=val}
  /type      -> rpc type                {tabId, selector, text}
                (+ optional submit via cdp_evaluate form requestSubmit)
  /wait      -> shim-side poll of cdp_evaluate(!!document.querySelector(sel))
  /shot      -> rpc cdp_screenshot      {tabId}  (dataUrl -> png_b64)
  /ax        -> rpc snapshot            {tabId, limit}   (semantic node list;
                the CDP ax-tree lane proved unreliable through the relay)
  /reserve   -> shim-side tab claims (bridge semantics) backed by tabs_new
  /release   -> shim-side tab claims

Endpoints with NO RPC equivalent in extension v1.4.0 (console, network,
har, perf, metrics, cookies, emulate, setheaders, respbody, webmcp,
webmcp_call) return {ok:false, error:"no_rpc_equivalent: ..."} — the same
HTTP-200 envelope the old bridge used — so callers see an honest gap, not a
hang or a fake success.

Tab addressing: the old bridge used CDP target-id strings; the extension
uses integer Chrome tab ids. Callers pass `tab` as a string: the shim
resolves an all-digit string to that tab id, a string equal to a live tab
id to it, a `match`/tab substring against live tab URLs, and otherwise
falls back to the extension's active-tab default (tabId omitted).

Auth: identical to the old bridge — every request except /health and
/healthz must carry the shared token as header X-SG-Token or ?t=<token>.
The token is supplied via the SG_BRIDGE_TOKEN environment variable
(systemd EnvironmentFile, mode 600); it is never logged.

Run: python3 sg_rpc_bridge.py   (env: SG_BRIDGE_PORT=9777,
     SG_RPC_URL=http://127.0.0.1:9780/rpc, SG_RELAY_STATUS_URL,
     SG_BRIDGE_STATE=<path to reservations state json>,
     SG_RPC_TIMEOUT_S=25)
"""
from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("SG_BRIDGE_PORT", "9777"))
RPC_URL = os.environ.get("SG_RPC_URL", "http://127.0.0.1:9780/rpc")
RELAY_STATUS_URL = os.environ.get("SG_RELAY_STATUS_URL", "http://127.0.0.1:9780/status")
RPC_TIMEOUT = float(os.environ.get("SG_RPC_TIMEOUT_S", "25"))
TOKEN = os.environ.get("SG_BRIDGE_TOKEN", "")
STATE_PATH = pathlib.Path(os.environ.get(
    "SG_BRIDGE_STATE", "/mnt/forge_nvme2t/shadowglass-bridge/reservations.json"))
LOG_PATH = pathlib.Path(os.environ.get(
    "SG_BRIDGE_LOG", "/mnt/forge_nvme2t/shadowglass-bridge/sg_rpc_bridge.log"))

_START_TS = time.time()

# owner -> {tab (str), expires_at, ttl_s} — bridge-compatible tab claims
_RESERVATIONS: dict[str, dict] = {}
_RESERVATIONS_LOCK = threading.RLock()
_DEFAULT_RESERVE_TTL = 600.0
_MAX_RESERVE_TTL = 3600.0

# short tabs_list cache so tab resolution doesn't hammer the relay
_TABS_CACHE: tuple[float, list] = (0.0, [])
_TABS_LOCK = threading.Lock()

import logging as _logging  # noqa: E402

try:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
except Exception:  # noqa: BLE001
    pass
_logging.basicConfig(filename=str(LOG_PATH), level=_logging.INFO,
                     format="%(asctime)s %(levelname)s %(message)s")
log = _logging.getLogger("sg_rpc_bridge")


# ── relay RPC ────────────────────────────────────────────────────────────────

def _rpc(rtype: str, params: dict | None = None, timeout: float | None = None) -> dict:
    """One relay RPC call. Returns the relay's {ok, data|error} dict."""
    body = {"type": rtype}
    if params:
        body.update(params)
    req = urllib.request.Request(
        RPC_URL, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or RPC_TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "relay_unreachable: " + str(e)[:200]}
    if not raw.strip():
        return {"ok": False, "error": "relay_no_response: empty body (relay/ext timeout)"}
    try:
        out = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "relay_bad_json: " + raw[:160]}
    if not isinstance(out, dict):
        return {"ok": False, "error": "relay_bad_shape"}
    return out


def _relay_status() -> dict:
    try:
        with urllib.request.urlopen(RELAY_STATUS_URL, timeout=5) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:160]}


def _tabs(force: bool = False) -> list:
    global _TABS_CACHE
    now = time.time()
    with _TABS_LOCK:
        if not force and now - _TABS_CACHE[0] < 2.0 and _TABS_CACHE[1]:
            return _TABS_CACHE[1]
    r = _rpc("tabs_list")
    tabs = r.get("data") if r.get("ok") and isinstance(r.get("data"), list) else []
    with _TABS_LOCK:
        _TABS_CACHE = (now, tabs)
    return tabs


def _resolve_tab(p: dict) -> int | None:
    """Resolve a cap's `tab`/`match` params to an extension tab id (or None
    to let the extension use its active-tab default)."""
    tab = p.get("tab")
    match = p.get("match")
    tabs = _tabs()
    if isinstance(tab, (int, float)) and tab:
        return int(tab)
    if isinstance(tab, str) and tab.strip():
        t = tab.strip()
        if t.isdigit():
            return int(t)
        for tb in tabs:
            if str(tb.get("id")) == t:
                return int(tb["id"])
        for tb in tabs:  # tolerate a URL fragment passed as tab
            if t in (tb.get("url") or ""):
                return int(tb["id"])
    if isinstance(match, str) and match:
        for tb in tabs:
            if match in (tb.get("url") or ""):
                return int(tb["id"])
    return None


def _tab_param(p: dict) -> dict:
    tid = _resolve_tab(p)
    return {"tabId": tid} if tid is not None else {}


def _tab_str(p: dict, data: dict | None = None) -> str | None:
    tid = _resolve_tab(p)
    if tid is not None:
        return str(tid)
    if data and data.get("tabId"):
        return str(data["tabId"])
    return None


# ── reservations (bridge-compatible, shim-side) ─────────────────────────────

def _save_reservations() -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_RESERVATIONS), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except Exception:  # noqa: BLE001
        log.exception("reservation state save failed")


def _load_reservations() -> None:
    global _RESERVATIONS
    try:
        if STATE_PATH.exists():
            _RESERVATIONS = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        _RESERVATIONS = {}


def _purge_expired(now: float | None = None) -> None:
    now = time.time() if now is None else now
    dead = [o for o, r in _RESERVATIONS.items() if r.get("expires_at", 0) <= now]
    for o in dead:
        _RESERVATIONS.pop(o, None)
    if dead:
        _save_reservations()


def _reserve_tab(p: dict) -> dict:
    owner = (p.get("owner") or p.get("caller") or "").strip()
    if not owner:
        return {"ok": False, "error": "reserve requires owner"}
    try:
        ttl = float(p.get("ttl_s") or _DEFAULT_RESERVE_TTL)
    except (TypeError, ValueError):
        ttl = _DEFAULT_RESERVE_TTL
    ttl = max(5.0, min(ttl, _MAX_RESERVE_TTL))
    now = time.time()
    with _RESERVATIONS_LOCK:
        _purge_expired(now)
        live_ids = {str(t.get("id")) for t in _tabs(force=True)}
        existing = _RESERVATIONS.get(owner)
        if existing and existing.get("tab") in live_ids:
            existing["expires_at"] = now + ttl
            existing["ttl_s"] = ttl
            _save_reservations()
            return {"ok": True, "tab": existing["tab"], "owner": owner, "ttl_s": ttl}
        want = _resolve_tab(p)
        if want is not None and str(want) in live_ids:
            held = next((o for o, r in _RESERVATIONS.items()
                         if r.get("tab") == str(want) and o != owner), None)
            if held is None:
                _RESERVATIONS[owner] = {"tab": str(want), "expires_at": now + ttl, "ttl_s": ttl}
                _save_reservations()
                return {"ok": True, "tab": str(want), "owner": owner, "ttl_s": ttl}
        r = _rpc("tabs_new", {"url": "about:blank"})
        if not r.get("ok"):
            return {"ok": False, "error": "reserve could not open tab: " + str(r.get("error"))[:160]}
        tab = str((r.get("data") or {}).get("id"))
        _RESERVATIONS[owner] = {"tab": tab, "expires_at": now + ttl, "ttl_s": ttl}
        _save_reservations()
        return {"ok": True, "tab": tab, "owner": owner, "ttl_s": ttl}


def _release_tab(p: dict) -> dict:
    owner = (p.get("owner") or p.get("caller") or "").strip()
    force = bool(p.get("force"))
    if not owner and not force:
        return {"ok": False, "error": "release requires owner"}
    with _RESERVATIONS_LOCK:
        _purge_expired()
        if force and p.get("tab"):
            for o, r in list(_RESERVATIONS.items()):
                if r.get("tab") == str(p["tab"]):
                    _RESERVATIONS.pop(o, None)
            _save_reservations()
            return {"ok": True, "tab": str(p["tab"])}
        rec = _RESERVATIONS.pop(owner, None) if owner else None
        if rec or owner:
            _save_reservations()
        return {"ok": True, "tab": (rec or {}).get("tab") or (str(p["tab"]) if p.get("tab") else None)}


# ── endpoint implementations ─────────────────────────────────────────────────

_NO_RPC = {
    "console", "network", "har", "perf", "metrics", "cookies", "emulate",
    "setheaders", "respbody", "webmcp", "webmcp_call",
}


def _do(cmd: str, p: dict) -> dict:
    if cmd in _NO_RPC:
        return {"ok": False,
                "error": f"no_rpc_equivalent: /{cmd} is not exposed by the ShadowGlass "
                         "relay extension v1.4.0 (no handler in background.ts); "
                         "the CDP-era bridge endpoint has no translation"}
    if cmd == "up":
        st = _relay_status()
        ping = _rpc("ping", timeout=8)
        ok = bool(st.get("ext_connected")) and bool(ping.get("ok"))
        ver = (ping.get("data") or {}).get("version") if ping.get("ok") else None
        return {"ok": ok, "browser": f"shadowglass-relay-ext/{ver}" if ver else None,
                "relay": st}
    if cmd == "targets":
        r = _rpc("tabs_list")
        if not r.get("ok"):
            return {"ok": False, "error": str(r.get("error"))[:300]}
        return {"ok": True, "tabs": [
            {"id": str(t.get("id")), "url": t.get("url", ""), "title": t.get("title", ""),
             "active": t.get("active"), "windowId": t.get("windowId")}
            for t in r.get("data") or []]}
    if cmd == "open":
        r = _rpc("tabs_new", {"url": p.get("url") or "about:blank"})
        if not r.get("ok"):
            return {"ok": False, "error": str(r.get("error"))[:300]}
        return {"ok": True, "tab": str((r.get("data") or {}).get("id"))}
    if cmd == "close":
        if not p.get("tab"):
            return {"ok": False, "error": "close requires tab"}
        tid = _resolve_tab(p)
        if tid is None:
            return {"ok": False, "error": "tab not found: " + str(p["tab"])}
        with _RESERVATIONS_LOCK:
            for o, rec in list(_RESERVATIONS.items()):
                if rec.get("tab") == str(tid):
                    _RESERVATIONS.pop(o, None)
            _save_reservations()
        r = _rpc("tabs_close", {"id": tid})
        if not r.get("ok"):
            return {"ok": False, "error": str(r.get("error"))[:300]}
        return {"ok": True, "closed": str(tid)}
    if cmd == "reserve":
        return _reserve_tab(p)
    if cmd == "release":
        return _release_tab(p)
    if cmd == "nav":
        if not p.get("url"):
            return {"ok": False, "error": "nav requires url"}
        r = _rpc("navigate", {**_tab_param(p), "url": p["url"]})
        if not r.get("ok"):
            return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
        return {"ok": True, "tab": _tab_str(p, r.get("data") or {}), "result": r.get("data")}
    if cmd == "text":
        r = _rpc("page_content", {**_tab_param(p), **({"limit": p["limit"]} if p.get("limit") else {})})
        if not r.get("ok"):
            return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
        d = r.get("data") or {}
        return {"ok": True, "tab": _tab_str(p), "url": d.get("url"), "title": d.get("title"),
                "text": d.get("body", "")}
    if cmd == "js":
        if p.get("expr") is None:
            return {"ok": False, "error": "js requires expr"}
        r = _rpc("cdp_evaluate", {**_tab_param(p), "expression": p["expr"]},
                 timeout=max(RPC_TIMEOUT, 40))
        if not r.get("ok"):
            return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
        return {"ok": True, "tab": _tab_str(p), "result": r.get("data")}
    if cmd == "click":
        if not p.get("sel"):
            return {"ok": False, "error": "click requires sel"}
        r = _rpc("click", {**_tab_param(p), "selector": p["sel"]})
        return _wrap(r, p)
    if cmd == "clicktext":
        if not p.get("text"):
            return {"ok": False, "error": "clicktext requires text"}
        r = _rpc("click_text", {**_tab_param(p), "text": p["text"]})
        return _wrap(r, p)
    if cmd == "fill":
        if not p.get("sel") or p.get("val") is None:
            return {"ok": False, "error": "fill requires sel and val"}
        r = _rpc("fill", {**_tab_param(p), "selector": p["sel"], "text": p["val"]})
        return _wrap(r, p)
    if cmd == "type":
        if not p.get("sel"):
            return {"ok": False, "error": "type requires sel"}
        txt = p.get("text", p.get("val", ""))
        r = _rpc("type", {**_tab_param(p), "selector": p["sel"], "text": txt})
        out = _wrap(r, p)
        if out.get("ok") and p.get("submit"):
            sel = json.dumps(p["sel"])
            _rpc("cdp_evaluate", {**_tab_param(p), "expression":
                                  f"(function(){{var el=document.querySelector({sel});"
                                  "if(el&&el.form){el.form.requestSubmit();return 'submitted';}"
                                  "return 'no-form';})()"}, timeout=15)
        return out
    if cmd == "wait":
        if not p.get("sel"):
            return {"ok": False, "error": "wait requires sel"}
        try:
            timeout = float(p.get("timeout") or 15)
        except (TypeError, ValueError):
            timeout = 15.0
        timeout = max(0.5, min(timeout, 25.0))  # stay inside the gate's cap timeout
        expr = f"!!document.querySelector({json.dumps(p['sel'])})"
        deadline = time.time() + timeout
        found = False
        while True:
            r = _rpc("cdp_evaluate", {**_tab_param(p), "expression": expr}, timeout=10)
            if r.get("ok") and r.get("data") is True:
                found = True
                break
            if time.time() >= deadline:
                break
            time.sleep(0.5)
        return {"ok": found, "tab": _tab_str(p), "result": found,
                **({} if found else {"error": f"timeout waiting for {p['sel']}"})}
    if cmd == "shot":
        r = _rpc("cdp_screenshot", {**_tab_param(p)}, timeout=max(RPC_TIMEOUT, 60))
        if not r.get("ok"):
            return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
        data_url = (r.get("data") or {}).get("dataUrl") or ""
        b64 = data_url.split(",", 1)[1] if "," in data_url else ""
        if not b64:
            return {"ok": False, "tab": _tab_str(p),
                    "error": "screenshot returned no image data (relay CDP lane)"}
        return {"ok": True, "tab": _tab_str(p), "png_b64": b64}
    if cmd == "ax":
        params = {**_tab_param(p), **({"limit": int(p["limit"])} if p.get("limit") else {})}
        r = _rpc("snapshot", params)
        if not r.get("ok"):
            return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
        nodes = (r.get("data") or {}).get("nodes") or []
        simple = [{"role": n.get("role"), "name": n.get("name")} for n in nodes if n.get("name")]
        return {"ok": True, "tab": _tab_str(p), "ax_count": len(nodes), "ax": simple,
                "nodes": nodes}
    return {"ok": False, "error": "unknown command: " + cmd}


def _wrap(r: dict, p: dict) -> dict:
    if not r.get("ok"):
        return {"ok": False, "tab": _tab_str(p), "error": str(r.get("error"))[:300]}
    return {"ok": True, "tab": _tab_str(p), "result": r.get("data")}


def _healthz() -> dict:
    st = _relay_status()
    ping = _rpc("ping", timeout=8)
    return {"ok": bool(st.get("ext_connected")) and bool(ping.get("ok")),
            "bridge": "sg-rpc-shim", "relay": st,
            "ext_version": (ping.get("data") or {}).get("version") if ping.get("ok") else None,
            "uptime_s": int(time.time() - _START_TS)}


# ── HTTP surface (bridge-compatible) ─────────────────────────────────────────

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _auth(self) -> bool:
        if not TOKEN:
            return True
        q = parse_qs(urlparse(self.path).query)
        tok = (q.get("t", [None])[0]) or self.headers.get("X-SG-Token")
        if tok != TOKEN:  # shape-only diagnostics; never log values
            log.info("auth reject: header_present=%s header_len=%s query_t=%s",
                     bool(self.headers.get("X-SG-Token")),
                     len(self.headers.get("X-SG-Token") or ""),
                     bool(q.get("t")))
        return tok == TOKEN

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cmd(self) -> str:
        return urlparse(self.path).path.strip("/").split("/")[0]

    def do_GET(self):
        cmd = self._cmd()
        if cmd in ("healthz", "health"):
            try:
                r = _healthz() if cmd == "healthz" else {
                    "ok": True, "bridge": "sg-rpc-shim",
                    "uptime_s": int(time.time() - _START_TS)}
            except Exception as e:  # noqa: BLE001
                r = {"ok": False, "bridge": "sg-rpc-shim", "error": str(e)[:200]}
            return self._send(200, r)
        if not self._auth():
            return self._send(403, {"ok": False, "error": "forbidden"})
        t0 = time.time()
        try:
            r = _do(cmd, {})
            self._send(200, r)
            log.info("GET %s ok=%s %dms", cmd, r.get("ok"), int((time.time() - t0) * 1000))
        except Exception as e:  # noqa: BLE001
            log.exception("GET %s failed", cmd)
            self._send(200, {"ok": False, "error": str(e)[:300]})

    def do_POST(self):
        if not self._auth():
            return self._send(403, {"ok": False, "error": "forbidden"})
        cmd = self._cmd()
        t0 = time.time()
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            p = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}") if n else {}
            r = _do(cmd, p if isinstance(p, dict) else {})
            self._send(200, r)
            log.info("POST %s ok=%s %dms", cmd, r.get("ok"), int((time.time() - t0) * 1000))
        except Exception as e:  # noqa: BLE001
            log.exception("POST %s failed", cmd)
            self._send(200, {"ok": False, "error": str(e)[:300]})

    def log_message(self, *a):  # quiet (structured logs go to the log file)
        pass


if __name__ == "__main__":
    _load_reservations()
    log.info("ShadowGlass RPC bridge shim starting on 0.0.0.0:%s (relay %s)", PORT, RPC_URL)
    print(f"ShadowGlass RPC bridge shim on 0.0.0.0:{PORT} — relay {RPC_URL}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
