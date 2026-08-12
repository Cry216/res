# 1688 UC Connect runtime contract

Commercial `/connect_1688` uses the production UC/Chrome profile. The API process
must inherit `DISPLAY=:99` (or set `SUPPLIER_1688_INTERACTIVE_DISPLAY` to the same
X display), must have write access to the display-lease directory, and must bind
only to `127.0.0.1:8000` behind the trusted Nginx edge.

## Ownership

The canonical lock order is:

1. global interactive display lease;
2. exact per-user browser profile lock.

The display lease is an OS file lock. Its default coordination file is under the
platform temporary directory in `techno1688-display-leases/`; production may set
`SUPPLIER_1688_DISPLAY_LEASE_ROOT` to a stable API-writable runtime directory.
`SUPPLIER_1688_INTERACTIVE_DISPLAY_WAIT_SECONDS` is a bounded wait and defaults
to fail-fast (`0`) and is capped at 30 seconds. A process crash releases the OS lock; the next owner
overwrites stale categorical PID/display metadata.

After graceful browser shutdown, Connect waits for exact-profile Chrome
processes to disappear before invoking existing cleanup. The wait defaults to
10 seconds, is capped at 60 seconds, and is configured with
`SUPPLIER_1688_INTERACTIVE_CLOSE_WAIT_SECONDS`. Failure to inspect exact-profile
processes is inconclusive and blocks the fresh verifier.

Only interactive Connect takes the display lease. Diagnostic, send, watch, and
reply-check jobs remain isolated by the per-user profile lock and do not contend
for `:99` unless they are explicitly interactive.

## Existing noVNC dependency

The repository does not create or publish a VNC server. It relies on the
existing externally managed chain:

- Xvfb owns `:99`;
- x11vnc reads `:99` and listens only on loopback;
- websockify/noVNC listens only on loopback and proxies to x11vnc;
- the operator/user reaches noVNC through the existing authenticated HTTPS or
  SSH-tunnel boundary.

The token-bound Connect page derives its noVNC iframe URL from its own request
path, so the raw capability token is not emitted into page source. The API route
`GET /auth/1688/<token>/novnc-authorize` returns 204 only while that unexpired
auth session owns an active commercial UC browser; all other states return 403.
The noVNC client connects through the API route
`WS /auth/1688/<token>/novnc-websocket`, which relays only to the fixed loopback
websockify target `ws://127.0.0.1:6080/websockify`. The browser owner revokes
this authorization and drains all registered WebSocket viewers before closing
Chrome and before releasing `:99`, preventing a prior user from seeing the next
display owner. `websockets==16.0` is the reviewed Uvicorn runtime dependency;
`aiohttp` provides the fixed loopback upstream client.

The HTTPS reverse proxy must implement this exact route contract:

- intercept `/auth/1688/<token>/desktop/` before the API catch-all route;
- run an authorization subrequest to
  `/auth/1688/<token>/novnc-authorize` for every HTTP request and WebSocket
  handshake;
- on 2xx only, strip `/auth/1688/<token>/desktop/` and proxy the remainder to
  `http://127.0.0.1:6080/`;
- proxy `/auth/1688/<token>/novnc-websocket` to the API process with WebSocket
  Upgrade/Connection headers; do not send that path directly to port 6080;
- return 401/403 without proxying when the authorization subrequest fails;
- never expose ports 5900 or 6080 publicly, cache authorization responses, or
  log the raw token-bearing URI.

The API installs an idempotent `uvicorn.access` filter that renders the
capability segment as `<redacted>`. The reverse proxy must independently disable
or sanitize access logging for the protected desktop route because its logs are
outside the Python process.

The page requests `desktop/vnc.html` and supplies the session-bound API
`novnc-websocket` path to noVNC. If this reverse-proxy contract is absent,
the iframe cannot load and manual Connect is not deployment-ready.

The expected VPS services are `techno1688-x11vnc.service` and
`techno1688-novnc.service`, with ports 5900 and 6080 bound to loopback only.
The reproducible Nginx/TLS configuration and gated deployment/rollback process
are documented in `docs/SECURE_CONNECT_EDGE.md`.

## Authentication boundary

QR, SMS, password, CAPTCHA, slider, identity verification, and risk control are
manual in the real UC browser. The API observes categorical structural evidence
only. Warm success closes the manual browser gracefully; only a new fresh UC
verification against the same canonical profile may persist `connected`.

Set `SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE=playwright` only as a temporary
rollback/debug switch. That legacy path cannot establish production-connected
truth.
