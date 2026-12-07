# ShadowGlass REST→RPC bridge shim

Restores the `claude.shadowglass.*` SDK-gate capabilities after the original
HAMMER-Windows REST bridge (`sg_bridge.py`, port 9777, CDP-driven) was lost
in the Dec 6, 2026 HAMMER Linux reinstall.

## Why

The gate caps POST to REST endpoints identical to the old bridge surface
(`/targets`, `/js`, `/nav`, …). No `:9777` listener existed anywhere in the
fleet after the reinstall. What is live is the ShadowGlass Commander browser
extension (v1.4.0) on QUENCH, reachable through its relay at
`http://127.0.0.1:9780` (SSH reverse tunnel to FORGE loopback), speaking
`POST /rpc` with a `{type, ...params}` protocol. This shim translates each
REST endpoint into the relay's RPC equivalents. Mappings come from the
extension's own source (`echoomegaprime/echo-shadowglass-extension`,
`src-ext/background.ts`, `content.ts`, `cdp.ts`) and were verified live.

## Deployment (FORGE)

- Code: `/home/forge/services/shadowglass-bridge/sg_rpc_bridge.py`
  (this directory is the canonical source)
- Unit: `echo-shadowglass-rpc-bridge.service` (systemd, User=forge,
  Restart=always), listens on `0.0.0.0:9777`
- Env: `/etc/echo/shadowglass-bridge.env` (mode 600) — `SG_BRIDGE_TOKEN`
  holds the same vault-resolved secret the gate injects as `X-SG-Token`
  (the cap rows carry a `vault:` reference in `static_headers`; the gate
  resolves it per dispatch). Provision/refresh with
  `provision_sg_token.py` (resolves exactly like the gate does; values are
  never printed).
- Logs + reservation state: `/mnt/forge_nvme2t/shadowglass-bridge/`
  (data drive, per FORGE root-drive discipline)

## Endpoint map (REST → RPC)

| REST | RPC | Notes |
|---|---|---|
| `/up` | `GET /status` + `ping` | ok = ext_connected && ping ok |
| `/targets` | `tabs_list` | ids returned as strings |
| `/open` | `tabs_new` | `{url}` |
| `/close` | `tabs_close` | `{id}` |
| `/nav` | `navigate` | `{tabId, url}` |
| `/text` | `page_content` | response `body` → `text` |
| `/js` | `cdp_evaluate` | `{tabId, expression}` |
| `/click` | `click` | `{tabId, selector}` |
| `/clicktext` | `click_text` | cap's `tag` has no RPC counterpart; extension searches all clickable tags |
| `/fill` | `fill` | `{tabId, selector, text=val}` |
| `/type` | `type` | optional `submit` via `cdp_evaluate` form requestSubmit |
| `/wait` | shim-side poll | `cdp_evaluate(!!document.querySelector(sel))` until timeout (capped 25 s) |
| `/shot` | `cdp_screenshot` | dataUrl → `png_b64`; relay CDP lane can be slow |
| `/ax` | `snapshot` | semantic node list; CDP ax-tree lane proved unreliable through the relay |
| `/reserve` | shim-side | bridge-compatible owner tab claims backed by `tabs_new`, persisted to the data drive |
| `/release` | shim-side | |

Tab addressing: caps carry CDP-era target-id strings in `tab`. The shim
resolves an all-digit string to that Chrome tab id, a string equal to a
live tab id to it, a `match`/tab substring against live tab URLs, and
otherwise omits `tabId` (extension uses the active tab).

## No RPC equivalent (honest gaps)

`/console`, `/network`, `/har`, `/perf`, `/metrics`, `/cookies`,
`/emulate`, `/setheaders`, `/respbody`, `/webmcp`, `/webmcp_call` return
`{ok:false, error:"no_rpc_equivalent: ..."}` with HTTP 200 (the old
bridge's envelope) — extension v1.4.0 exposes no handler for them.

## Auth

Identical to the old bridge: every request except `/health` and
`/healthz` requires the shared token as `X-SG-Token` header or `?t=`.
