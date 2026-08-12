# Secure Connect edge deployment contract

This document is the reproducible Phase 2.5 deployment plan for
`techno1688.duckdns.org`. It does not authorize deployment. Package installation,
certificate issuance, production file changes, systemd changes, and service
restarts require a separate explicit approval.

## Public and backend topology

The only public application entrypoint is:

```text
https://techno1688.duckdns.org:443
```

Nginx terminates trusted Let's Encrypt TLS. Its fixed upstreams are:

```text
API:       127.0.0.1:8000
noVNC:     127.0.0.1:6080
x11vnc:    127.0.0.1:5900
X display: :99
```

Ports 8000, 6080, and 5900 must never have a non-loopback listener or public
forwarding rule. `scripts/commercial/run_api_vps.sh` fixes the API bind to
`127.0.0.1` and permits Uvicorn proxy-header processing only from
`127.0.0.1`. Nginx replaces, rather than appends, incoming forwarded headers.

Ubuntu 22.04's supported Nginx 1.18 package does not provide
`ssl_reject_handshake`. The default TLS server therefore uses the existing
Certbot-managed trusted certificate only to complete TLS, disables its access
log, and returns `444` without any proxy location. The application TLS server
also requires both the negotiated SNI and raw Host header to identify
`techno1688.duckdns.org` (with only the standard `:443` port accepted).
Missing, malformed, and mismatched routing identities fail before any API,
desktop, or WebSocket location can select an upstream. Access logging is off
at the TLS server level so early SNI/Host rejection cannot log a capability URI
before protected-location logging rules apply. TLS 1.2/1.3 is specified on the
default TLS server as well as the named application server because Nginx chooses
the effective protocol list during the handshake's default-server context.

The public auth base is supplied to the existing API and bot units with the
non-secret repository-managed systemd drop-ins under `deploy/systemd/`:

```text
PUBLIC_1688_AUTH_BASE_URL=https://techno1688.duckdns.org/auth/1688
```

The deployment must not edit `.env`.

## Protected route contract

The Connect page derives all child paths from its own URL. It never emits the
raw capability token into returned HTML and it does not construct an absolute
`ws://` or `wss://` URL. On an HTTPS page, the relative noVNC path becomes WSS
in the browser.

### Desktop HTTP assets

1. Nginx matches `/auth/1688/<token>/desktop/<asset>` and suppresses its access
   log.
2. `auth_request` calls the internal-only Nginx location. It forwards the
   original protected URI in a replaced header to the fixed API endpoint
   `/_internal/authorize-1688-novnc`; the API strictly accepts only the desktop
   and WebSocket URI shapes, requires a loopback caller, and extracts the
   bounded capability.
3. The API returns 204 only when the token resolves to an accessible session,
   the broker runtime has the same `auth_session_id`, the engine is UC, the
   runtime is active, and that session owns interactive access.
4. Every denial is normalized to 403 with `Cache-Control: no-store`.
5. Only after 204, Nginx strips the capability/desktop prefix and sends the
   bounded asset path to fixed upstream `127.0.0.1:6080`.

The client cannot select an upstream host or port. Parent traversal segments
are rejected. Protected responses are no-store and can be framed only by the
same-origin Connect page.

### Desktop WebSocket

1. Nginx matches `/auth/1688/<token>/novnc-websocket`, suppresses its access
   log, and runs the same authorization subrequest.
2. Nginx forwards Upgrade/Connection only for this route and proxies it to the
   API, not to port 6080.
3. The API requires a browser `Origin` exactly matching the configured public
   HTTPS origin, repeats the exact session/runtime ownership check, and obtains
   a revocable interactive-access lease.
4. The API alone bridges to the fixed upstream
   `ws://127.0.0.1:6080/websockify`.
5. Revocation closes existing viewers before the display lease can move to
   another session.

Expired, revoked, invalid, wrong-session, inactive, wrong-engine, unauthorized,
and wrong-Origin requests all fail before the noVNC backend is opened.

## Token privacy and cache policy

`app/api/access_log_privacy.py` redacts the first capability segment in Uvicorn
access records. Nginx independently sets `access_log off` for every
`/auth/1688/<capability>/...` route on HTTP and HTTPS, and its per-site error log
uses `crit` severity. Neither layer may record a full token-bearing URI.

All capability routes and noVNC assets return `Cache-Control: no-store`. The
Connect page cannot be framed. The noVNC document may be framed only by the
same origin because the Connect UI intentionally embeds it.

## Dependency decision

Application code does not import the `websockets` package directly. Uvicorn
uses it as its WebSocket protocol implementation; the API's upstream bridge is
implemented with `aiohttp`. Production already runs `websockets==16.0`, its API
health check passes, and `pip check` reports no broken requirements. Phase 2.5
therefore aligns `requirements.txt` to exactly `websockets==16.0`; no production
dependency mutation is planned. Focused WebSocket tests and import smoke checks
remain mandatory before deployment.

## Explicitly gated deployment sequence

Use a file-copy deployment. The VPS checkout is not a Git deployment target;
never run `git pull` there.

The exact application/runtime source allowlist for the combined Phase 2 and
Phase 2.5 release is:

```text
app/api/access_log_privacy.py
app/api/main.py
app/api/routes/auth_1688.py
app/bot/admin_logs.py
app/browser/uc_profile_session.py
app/core/config.py
app/db/repositories.py
app/services/interactive_connect_access.py
app/services/interactive_display_lease.py
app/services/production_1688_auth_service.py
app/services/send_1688_reply_service.py
app/services/uc_connect_service.py
app/services/user_1688_auth_browser_service.py
app/services/user_1688_session_service.py
requirements.txt
scripts/commercial/run_api_vps.sh
deploy/nginx/techno1688-http-bootstrap.conf
deploy/nginx/techno1688.conf
deploy/certbot/renewal-hooks/deploy/techno1688-nginx-reload
deploy/systemd/techno1688-api-recovery.service.d/secure-edge.conf
deploy/systemd/techno1688-bot-recovery.service.d/secure-edge.conf
```

Tests and documentation are not copied into the production application tree.
Install the final Nginx site as `/etc/nginx/sites-available/techno1688`, its
enabled-site symlink as `/etc/nginx/sites-enabled/techno1688`, the renewal hook
as `/etc/letsencrypt/renewal-hooks/deploy/techno1688-nginx-reload` owned by root
with mode `0755`, and the two systemd drop-ins under their matching units in
`/etc/systemd/system/`. Record the package-created default enabled-site state
before disabling it; rollback must restore that state exactly.

1. Reconfirm DNS A=`93.170.73.239` and no AAAA. The current CAA preflight is
   resolver-inconsistent: Cloudflare returns NOERROR with no CAA RRset, while
   Google returns SERVFAIL because DuckDNS authoritative servers return an
   unexpected A answer to the CAA query. The first real Certbot issuance is
   therefore a mandatory fail-closed gate; do not deploy the Phase 2 runtime
   unless a trusted certificate is actually issued.
2. Fail closed if backup path
   `/opt/techno1688/deploy_backups/uc_connect_20260811_a62d96910eb4` already
   exists. Do not replace or merge it.
3. Record `ABSENT_BEFORE` for new Nginx and systemd files. Back up every existing
   runtime file that will be replaced. Do not include or alter `.env`, databases,
   profiles, cookies, browser storage, diagnostics, or recovery backups.
4. Stage committed blobs only and compare local, staged, backup, and live
   SHA-256 values before installation.
5. Install only the supported Ubuntu `nginx` and `certbot` packages. Verify the
   packaged Nginx includes `http_auth_request_module`.
6. Install `deploy/nginx/techno1688-http-bootstrap.conf` as the sole enabled
   site, create `/var/www/letsencrypt`, run `nginx -t`, and start Nginx.
7. Confirm a synthetic HTTP-01 file is externally retrievable by hostname, then
   remove the synthetic file.
8. Issue a trusted certificate with Certbot webroot for only
   `techno1688.duckdns.org`. Stop if CAA or validation fails. Install the
   repository-managed Certbot deploy hook, which runs `nginx -t` before
   reloading Nginx after a successful renewal.
9. Replace the bootstrap site with `deploy/nginx/techno1688.conf`; run `nginx -t`
   before any reload.
10. Install the two repository-managed systemd drop-ins, run `systemctl
    daemon-reload`, and deploy the exact approved application/runtime allowlist.
11. Confirm the production virtualenv still has `websockets==16.0`; do not run
    `pip install` when it already matches. Run `pip check`.
12. Gracefully restart `techno1688-api-recovery.service`, then
    `techno1688-bot-recovery.service`. Do not restart Xvfb, x11vnc, or noVNC.
13. Enable the final Nginx site only after the API is healthy on loopback, then
    reload Nginx and complete the no-browser acceptance checks below.

## No-browser acceptance checks

Before any real `/connect_1688` request:

- `nginx -t` passes and `nginx.service` is active;
- the trusted certificate validates for `techno1688.duckdns.org`;
- HTTP redirects to HTTPS while ACME challenge files remain available;
- public HTTPS `/health` returns `{"status":"ok"}`;
- `127.0.0.1:8000` is healthy and port 8000 is not externally reachable;
- ports 5900 and 6080 remain loopback-only;
- invalid and expired synthetic desktop requests return 403 without reaching
  port 6080;
- an unauthorized synthetic WebSocket upgrade fails before an upstream
  connection;
- a synthetic token never appears in Nginx or Uvicorn access logs;
- API and bot each have exactly one worker, Telegram polling is active, and
  there is no Telegram Conflict or fresh startup/import/DB error;
- `websockets==16.0`, `pip check`, compile, and import checks pass;
- Chrome count is zero; display and profile locks have no OS lock holder.

Do not run Telegram commands or launch Chrome for infrastructure acceptance.

## Rollback

Rollback remains file-copy based and uses the exact backup manifest:

1. Stop/restart only services included in the approved rollback boundary.
2. Restore prior application files and `run_api_vps.sh` hashes from the backup.
3. Remove only Nginx/systemd files marked `ABSENT_BEFORE`; restore any prior
   files from backup. Never remove unrelated configuration.
4. Restore the prior enabled-site state and run `nginx -t` before reload.
5. Restore the prior `websockets` version only if deployment actually changed
   it. Phase 2.5 plans no dependency change because production already has 16.0.
6. Run `systemctl daemon-reload` only if approved systemd files changed.
7. Restart API then bot and repeat loopback health/process checks.

Rollback must not touch `.env`, databases, browser profiles, cookies,
preferences, local state, secure preferences, Playwright storage, diagnostics,
or recovery backups.
