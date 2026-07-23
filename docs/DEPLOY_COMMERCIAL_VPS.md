# Commercial 1688 Bot: Windows VPS Deployment Checklist

This checklist deploys the commercial Telegram bot on a Windows VPS without changing its business behavior. Run all commands in PowerShell from the repository root.

## 1. Server prerequisites

- [ ] Use 64-bit Windows Server with current security updates.
- [ ] Install 64-bit Python 3.11. The project's local virtual environment was created with Python 3.11; use the same minor version on the VPS.
- [ ] Install Git.
- [ ] Install 64-bit Google Chrome for the Windows account that will run the bot.
- [ ] Make Redis reachable from the VPS and keep it running. Production must not rely on the development in-memory fallbacks.
- [ ] Ensure the bot service account has read/write access to the repository and all runtime directories.

Redis may run on another host or through a Windows-compatible deployment such as WSL or a container. Restrict Redis network access and authentication to the bot host. Set the resulting connection string in `REDIS_URL`.

## 2. Install the application

```powershell
cd C:\path\to\Research-products-commercial
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Do not reuse a virtual environment copied from another machine. Recreate `.venv` on the VPS from `requirements.txt`.

If the VPS execution policy blocks a checked-in script, run it without changing the machine-wide policy:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\commercial\smoke_check.ps1
```

Use the same prefix with `run_bot.ps1` or `backup_runtime.ps1` when required.

## 3. Configure the environment

Copy the example, then edit the new file locally on the VPS:

```powershell
Copy-Item .env.example .env
notepad .env
```

Required commercial deployment settings:

| Variable | Production value |
| --- | --- |
| `BOT_INSTANCE_NAME` | A unique name such as `commercial` |
| `BOT_TOKEN` | Token issued for the commercial bot by Telegram BotFather |
| `DATABASE_URL` | `sqlite+aiosqlite:///./commercial_app.db` unless an intentionally different database is configured |
| `REDIS_URL` | Reachable production Redis URL; keep this instance/database isolated from other bots |
| `TASKIQ_BROKER` | `redis` |
| `TASKIQ_QUEUE_NAME` | A queue name unique to this bot instance |
| `SUPPLIER_1688_PROFILE_ROOT` | Absolute or repo-relative path to `browser_profiles_commercial` |
| `LOCAL_OWNER_LOG_DB_PATH` | `data_commercial/local_owner_logs.db` |
| `EXPORTS_DIR` | `exports_commercial` |
| `PUBLIC_1688_AUTH_BASE_URL` | Reachable public base URL ending in `/auth/1688`; placeholders, localhost, and private addresses are rejected |
| `ENV` / `ENVIRONMENT` | `production` |
| `UC_CHROME_VERSION_MAIN` | Leave empty for existing auto-detection, or set only to the installed Chrome major version when required |

Set any provider/API credentials used by the enabled product features. Keep disabled features and all 1688 safety flags at the values already documented in `.env.example` unless a separately approved deployment change requires otherwise.

Telegram setup checks:

- [ ] Obtain the token from BotFather for the commercial bot, not a development bot.
- [ ] Put the real token only in `.env` on the VPS.
- [ ] Restrict file access to the Windows account running the bot.
- [ ] Confirm no other process is polling with the same token.
- [ ] Set `ADMIN_TELEGRAM_IDS` to the comma-separated Telegram user IDs allowed to run admin diagnostics and cleanup.

Never commit `.env`, `commercial_app.db`, or a browser profile.

### Commercial Linux VPS auth endpoint

For the current VPS layout, use the same profile root for the bot and auth-session metadata:

```text
SUPPLIER_1688_PROFILE_ROOT=/opt/techno1688/Research-products-commercial/browser_profiles_commercial
```

For a temporary direct-IP test on the stated VPS, configure:

```text
PUBLIC_1688_AUTH_BASE_URL=http://93.170.73.239:8000/auth/1688
```

For the real domain behind TLS, configure:

```text
PUBLIC_1688_AUTH_BASE_URL=https://<domain>/auth/1688
```

`run_auth_server.py` currently binds `127.0.0.1:8000`. This is the correct command when an HTTPS reverse proxy on the same VPS forwards `/auth/1688` to that loopback listener:

```bash
cd /opt/techno1688/Research-products-commercial
source .venv/bin/activate
python -B run_auth_server.py
```

For the temporary direct-IP test only, start the API with the
version-controlled commercial VPS launcher:

```bash
runuser -u bot1688 -- /opt/techno1688/Research-products-commercial/scripts/commercial/run_api_vps.sh
```

The launcher resolves the project and virtualenv from its own path, defaults
`DISPLAY` to the commercial Xvfb display `:99`, verifies the display with
`xdpyinfo`, and then replaces itself with exactly one Uvicorn worker on
`0.0.0.0:8000`. It emits only categorical X11 startup diagnostics. If the
display is missing or unreachable, it exits before API startup with
`final_safe_reason=auth_browser_display_unavailable`.

Do not start the production auth API with a raw `python -m uvicorn` command or
rely on an operator to export `DISPLAY` manually. Stop the launcher-owned API
with `SIGTERM`; because the launcher uses `exec`, the signal reaches Uvicorn
directly.

Open TCP port 8000 only for the direct-IP test and restrict it at the VPS firewall where possible. For production, use the HTTPS domain and reverse proxy; do not expose raw VNC or browser-debugging ports.

Test the existing flow in this order:

1. Send `/connect_1688` in Telegram.
2. Confirm the link host is the configured public IP/domain and open the link before its expiration time.
3. Wait for the auth page status to become `waiting_for_scan` and scan the VPS Chrome screenshot QR code with the 1688/Taobao app.
4. Wait for the page status to become `connected`.
5. Send `/browser_status_1688` and confirm both `auth status from DB: connected` and `1688 login status: connected`.

The auth server exposes only token-bound routes:

- `GET /auth/1688/<token>` starts or resumes the exact per-user VPS Chrome auth browser.
- `GET /auth/1688/<token>/status` returns the broker status.
- `GET /auth/1688/<token>/screenshot` returns the latest in-memory PNG screenshot.

The screenshot route does not accept or serve filesystem paths. Invalid, revoked, or expired tokens cannot read status or screenshots. Run one Uvicorn worker for this MVP because browser ownership and screenshots are held in the auth-server process. The broker holds the existing per-profile lock, never types or sends supplier messages, and closes/cleans the exact profile after connection, failure, cancellation, or token expiration.

Ensure Playwright and its browser dependency are installed in the same virtual environment used by the auth server:

```bash
python -m playwright install chromium
```

## 4. Protect SQLite and runtime directories

`commercial_app.db` is the main application SQLite database. `data_commercial/local_owner_logs.db` stores local owner logs. Both are mutable production data and must be backed up while the bot is stopped so SQLite files are consistent.

Create runtime directories if this is a fresh deployment:

```powershell
New-Item -ItemType Directory -Force browser_profiles_commercial, data_commercial, exports_commercial, backups | Out-Null
```

Run a stopped-state backup before every deployment or rollback:

```powershell
.\scripts\commercial\backup_runtime.ps1
```

Include browser profiles only when a deliberate profile backup is required:

```powershell
.\scripts\commercial\backup_runtime.ps1 -IncludeBrowserProfile
```

Never delete `browser_profiles_commercial` blindly. It contains the persistent manual 1688 login state and may require a new manual login if lost.

## 5. Chrome, ChromeDriver, and undetected-chromedriver

- Keep the existing Selenium/UC startup flow unchanged.
- Install Chrome for the same Windows account that runs the bot.
- `undetected-chromedriver` manages its driver in the existing application flow. Do not add a second startup wrapper or an arbitrary ChromeDriver to `PATH` during deployment.
- If UC cannot determine the installed Chrome major version, set `UC_CHROME_VERSION_MAIN` to that major version only (for example, `149`, not a full version string).
- The VPS must be allowed to download/cache the compatible driver on first use if it is not already cached.
- Never let two bot processes or an interactive Chrome session use the same browser profile concurrently.
- Keep manual 1688 login and the persistent profile flow. Do not export passwords or place 1688 credentials in `.env`.

### Copy an existing browser profile safely

1. Stop the bot cleanly on the source machine.
2. Close every Chrome/Chromium process using `browser_profiles_commercial` and wait for them to exit.
3. Run `backup_runtime.ps1 -IncludeBrowserProfile`, or copy the directory without mirroring/deleting the destination:

   ```powershell
   robocopy C:\source\browser_profiles_commercial C:\destination\browser_profiles_commercial /E /COPY:DAT /DCOPY:DAT /R:2 /W:2 /XJ
   ```

4. Preserve every `client_<telegram_user_id>` subdirectory and its contents.
5. Point `SUPPLIER_1688_PROFILE_ROOT` at the copied directory.
6. Start only one bot process, then use the existing read-only session/status command to verify the profile. If the session expired, perform the existing manual login flow.

Do not copy a profile while Chrome or the bot is using it. Do not use `robocopy /MIR` for this operation because it can delete destination files.

## 6. Pre-start smoke check

This check does not launch Chrome or contact 1688:

```powershell
.\scripts\commercial\smoke_check.ps1
```

Resolve every `[FAIL]` item before starting. Review `[WARN]` items, especially missing `.env`, databases, browser profiles, or Redis configuration. On a first deployment, missing database files and browser profiles may be expected until initialization/manual login.

Optional code import/compile smoke check, also without a browser:

```powershell
.\.venv\Scripts\python.exe -m compileall app src run_bot.py
```

Do not run browser tests as part of this VPS readiness check.

## 7. Start and verify polling

Start manually in the foreground for the first deployment:

```powershell
.\scripts\commercial\run_bot.ps1
```

Successful startup prints the configured runtime paths and these Telegram markers:

- `[TELEGRAM] bot_id=...`
- `[TELEGRAM] webhook_deleted=true`
- `[TELEGRAM] polling_starting=true`

Confirm only one `run_bot.py` process is active. From an authorized Telegram chat, use `/ping` to verify the bot responds. Do not use a send command as a health check.

For a stuck commercial 1688 profile, an ID listed in `ADMIN_TELEGRAM_IDS` can run:

- `/browser_status_1688` to inspect the current user's `browser_profiles_commercial\client_<telegram_user_id>` path, lock files, matching process IDs, and busy state without opening Chrome.
- `/cleanup_1688_profile` to stop only Chrome-family processes whose exact `--user-data-dir` is that current user's commercial profile, then remove stale profile lock files and report the final busy state.

Run `/browser_status_1688` again after cleanup. These commands do not open 1688 and do not type or send messages. Cleanup does not target unrelated Chrome processes or another user's profile.

Never run `/send_1688_reply` unless the user explicitly approves.

## 8. Stop safely

1. In the foreground PowerShell window, press `Ctrl+C` once.
2. Wait for `run_bot.py` to exit and return to the PowerShell prompt.
3. Confirm no second bot process is polling with the same token.
4. Before copying SQLite files or browser profiles, also confirm Chrome processes using the commercial profile have exited.

Do not terminate the VPS or copy live SQLite/profile files before the process has stopped.

## 9. Rollback

1. Stop the bot safely.
2. Run `backup_runtime.ps1` to preserve the current runtime state before changing anything.
3. Restore the previously deployed code from its known-good release/commit or deployment archive. Do not overwrite runtime data with source-control files.
4. Recreate `.venv` from the known-good `requirements.txt` if dependencies changed.
5. Restore `commercial_app.db`, `data_commercial/local_owner_logs.db`, or `.env` only from a known-good stopped-state backup and only when rollback requires it. Keep the newer files under a different backup name.
6. Restore `browser_profiles_commercial` only from a backup explicitly created with `-IncludeBrowserProfile`; never replace it as a routine code rollback.
7. Run `smoke_check.ps1`.
8. Start with `run_bot.ps1` and confirm `[TELEGRAM] polling_starting=true` and `/ping` before normal use.

Never delete a current database, `.env`, backup, or browser profile during rollback.
