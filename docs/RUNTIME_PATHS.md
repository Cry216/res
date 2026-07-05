# Commercial Runtime Paths

The repository contains source code and mutable runtime data. Deploy code through source control; back up runtime data separately.

## Code and configuration templates

These paths are source-controlled and should be deployed from a known commit:

- `app/` and `src/`: application code.
- `run_bot.py`: Telegram bot entry point.
- `requirements.txt`: pinned Python dependencies.
- `scripts/commercial/`: Windows VPS run, smoke-check, and backup scripts.
- `docs/`: operational documentation.
- `.env.example` and `.env.commercial.example`: placeholder-only configuration templates.

Changing these files is a code deployment. Do not store real tokens, cookies, database contents, or profile data in them.

## Runtime data: never commit

| Path | Purpose | Handling |
| --- | --- | --- |
| `.env` | Real bot token, URLs, and credentials | Keep only on the deployment host; restrict access; back up securely |
| `commercial_app.db` | Main SQLite application database | Stop the bot before backup/restore |
| `commercial_app.db-*` | SQLite WAL/shared-memory/sidecar files | Treat as part of the database; never commit or delete blindly |
| `browser_profiles_commercial/` | Persistent per-user Chrome/1688 profiles | Stop bot and Chrome before copying; include only with explicit backup switch |
| `data_commercial/*.db` | Commercial local databases, including owner logs | Stop the bot before backup/restore |
| `exports_commercial/` | Generated commercial exports | Runtime output; retain according to operational policy |
| `data/diagnostics/` | Runtime diagnostics such as screenshots or captured debug artifacts | May contain sensitive operational context; restrict and rotate intentionally |
| `backups/` | Timestamped runtime backups created by deployment scripts | Keep outside source control; copy off-host according to backup policy |

The ignore rules also cover SQLite sidecars under `data_commercial/`.

Never delete `browser_profiles_commercial` blindly. Losing it can invalidate persistent manual 1688 sessions and force a new login.

Never commit `commercial_app.db` or browser profile data.

## Expected commercial layout

With the example deployment values, mutable paths resolve under the repository root:

```text
Research-products-commercial\
|-- .env
|-- commercial_app.db
|-- browser_profiles_commercial\
|   `-- client_<telegram_user_id>\
|-- data_commercial\
|   `-- local_owner_logs.db
|-- exports_commercial\
|-- data\
|   `-- diagnostics\
`-- backups\
```

`SUPPLIER_1688_PROFILE_ROOT`, `LOCAL_OWNER_LOG_DB_PATH`, and `EXPORTS_DIR` can use absolute paths on the VPS. If they are relative, resolve and verify them from the repository root before starting the bot.

Use `scripts/commercial/smoke_check.ps1` to verify the required code files and Git ignore coverage without launching Chrome. Use `scripts/commercial/backup_runtime.ps1` while the bot is stopped to create a timestamped backup.
