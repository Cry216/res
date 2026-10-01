# Production environment recipe (baseline 2026-10-01)

## Deployed phases (all assistant-reviewed before deploy)
- Phase 0: Preferences self-heal + shutdown bloat guard (backups/preferences_selfheal_2026-09-29)
- Phase 0.5: component-manifest strip in preferences_bloat_guard.py (backups/prefs_component_manifest_strip_2026-09-30); bloat source currently DORMANT, strip armed, alarm = growth past 2 MiB without strip line
- Phase 1: reader accepts supplier bubbles, translation telemetry, brief MISSING contract (backups/brain_input_reader_phase1_2026-09-29)
- Phase 1.1-R: UI-placeholder rejection, cross-run dedup, reconcile translate gate (backups/reader_hotfix_vps_20261001; SHA256SUMS.pre/.post + 4 diffs inside)
- Provider: GEMINI_API_KEY in /etc/techno1688/provider.env (root:bot1688 640), wired as EnvironmentFile= into BOTH systemd units; GEMINI_TRANSLATION_MODEL=gemini-3.5-flash pinned (AQ.-format keys 404 on gemini-2.5-flash)
- Negotiator: `GEMINI_NEGOTIATOR_MODEL=gemini-3.5-flash` in /etc/techno1688/provider.env — env-only fix for the legacy 404 noise: app/services/negotiation_service.py falls back to DEFAULT_GEMINI_FLASH_MODEL when unset, and AQ.-format keys 404 on gemini-2.5-flash; pinning the same gemini-3.5-flash stops those calls. No code change required.

## Services
- techno1688-bot / techno1688-api, run as bot1688, DISPLAY=:99
- restart both after any app/ change: `systemctl restart techno1688-api techno1688-bot`
- watch tick interval 1200 s; per-message translation runs in the check flow only (is_new_reply or reconcile with un-translated rows)

## Verification commands
- reader+regression: `.venv/bin/python -m pytest tests/test_1688_central_chat_reader.py tests/test_chat_reader_brain_input_regression.py tests/test_reader_hotfix_vps_regression.py -q -p no:cacheprovider` (expect 72 passed)
- replay kit: `cd /root/semantic_replay && PYTHONPATH=/opt/techno1688/Research-products-commercial /opt/techno1688/Research-products-commercial/.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` (expect 18 passed)

## Rollback
1. Code: `git checkout <tag> -- app tests scripts deploy` (or the whole tree from a tag archive)
2. Pre-git era: every deploy kept backups/<fix_name>_<date>/ with SHA256SUMS.pre
3. DB: backups/db_snapshot_20261001/app.db (sqlite backup API, taken live before this commit)
