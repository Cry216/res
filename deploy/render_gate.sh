#!/usr/bin/env bash
# =============================================================================
# Phase 3b render gate (operator machine, READ-ONLY against production).
#
# Fetches the live config files of the production techno1688 VPS via scp,
# renders deploy/templates/* with THOSE REAL VALUES and byte-compares the
# result with the live files. Verifies the migration set too.
#
#     bash render_gate.sh [user@host]
#
# Nothing is ever written to the VPS; fetched files (they include real
# secrets) live only in a mktemp dir that is removed on exit; all output is
# masked. Exit code 0 = gate passed.
# =============================================================================
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE_DIR="$SCRIPT_DIR/templates"
TARGET="${1:-root@techno1688.duckdns.org}"
SSH_OPTS="${GATE_SSH_OPTS:--o BatchMode=yes -o ConnectTimeout=15}"
KEY="${GATE_SSH_KEY:-$HOME/.ssh/id_ed25519_vps1688}"
[[ -f "$KEY" ]] && SSH_OPTS="$SSH_OPTS -i $KEY"

LIVE_APP="/opt/techno1688/Research-products-commercial"
PASS=0
FAIL=0
WORK="$(mktemp -d "${TMPDIR:-/tmp}/render-gate.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

mask() {  # stdout filter: never print secret values
    sed -E 's/^((GEMINI_API_KEY|BOT_TOKEN|ADMIN_TELEGRAM_IDS)=).*/\1***MASKED***/'
}

fetch() {  # fetch <remote-path> <local-name>  (word split of SSH_OPTS is intended)
    # shellcheck disable=SC2086
    scp -q $SSH_OPTS "$TARGET:$1" "$WORK/$2"
}

esc_repl() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }

render() {  # render <template> <out>   (uses global SUBST_MAP; CR stripped — see bootstrap render())
    sed 's/\r$//' "$1" > "$2"
    while IFS=$'\t' read -r token value; do
        [[ -z "$token" ]] && continue
        sed -i "s|${token}|$(esc_repl "$value")|g" "$2"
    done <<< "$SUBST_MAP"
}

report() {  # report <name> <rendered> <live> [crlf-applied]
    local name="$1" rendered="$2" live="$3"
    if cmp -s "$rendered" "$live"; then
        printf 'PASS  %s (byte-identical, %s bytes)\n' "$name" "$(wc -c < "$live")"
        PASS=$((PASS + 1))
    else
        printf 'FAIL  %s (differs)\n' "$name"
        diff -u "$live" "$rendered" | mask | head -30 | sed 's/^/      /'
        FAIL=$((FAIL + 1))
    fi
}

echo "== render gate against $TARGET (read-only) =="

# --- fetch live files --------------------------------------------------------
fetch /etc/systemd/system/techno1688-api.service            live-api.service
fetch /etc/systemd/system/techno1688-bot.service            live-bot.service
fetch /etc/techno1688/provider.env                          live-provider.env
fetch "$LIVE_APP/.env"                                      live-env
fetch "$LIVE_APP/.env.local"                                live-env.local
fetch /etc/nginx/sites-available/techno1688                 live-nginx-site.conf
fetch "$LIVE_APP/app/db/milestone_1a_migration.py"          live-milestone_1a_migration.py
fetch "$LIVE_APP/app/db/burnin_hf4_migration.py"            live-burnin_hf4_migration.py

# --- extract the real values from the live files -----------------------------
SLUG="techno1688"
CLIENT_TITLE="$(sed -n 's/^Description=\(.*\) API$/\1/p' "$WORK/live-api.service" | head -1)"
SERVICE_USER="$(sed -n 's/^User=\(.*\)$/\1/p' "$WORK/live-api.service" | head -1)"
API_PORT="$(sed -n 's/.*--port \([0-9]*\).*/\1/p' "$WORK/live-api.service" | head -1)"
NOVNC_PORT="$(sed -n '/upstream [a-z0-9_]*_novnc {/,/}/s/.*127\.0\.0\.1:\([0-9]*\);.*/\1/p' "$WORK/live-nginx-site.conf" | head -1)"
DISPLAY_NUM="$(sed -n 's/^Environment=DISPLAY=\(.*\)$/\1/p' "$WORK/live-api.service" | head -1)"
SERVER_NAME="$(grep -E '^    server_name [^_]' "$WORK/live-nginx-site.conf" | head -1 | awk '{print $2}' | tr -d ';')"
SERVER_NAME_REGEX="$(printf '%s' "$SERVER_NAME" | sed -e 's/\./\\./g')"
GEMINI_API_KEY="$(sed -n 's/^GEMINI_API_KEY=//p' "$WORK/live-provider.env" | head -1)"
OWNER_TELEGRAM_IDS="$(sed -n 's/^ADMIN_TELEGRAM_IDS=//p' "$WORK/live-env" | head -1 | tr -d '\r')"
INSTANCE_LABEL="$(sed -n 's/^BOT_INSTANCE_NAME=//p' "$WORK/live-env.local" | head -1)"
BOT_TOKEN="$(sed -n 's/^BOT_TOKEN=//p' "$WORK/live-env.local" | head -1)"
UC_CHROME_MAIN="$(sed -n 's/^UC_CHROME_VERSION_MAIN=//p' "$WORK/live-env.local" | head -1)"

for v in CLIENT_TITLE SERVICE_USER API_PORT NOVNC_PORT SERVER_NAME GEMINI_API_KEY \
         OWNER_TELEGRAM_IDS INSTANCE_LABEL BOT_TOKEN UC_CHROME_MAIN; do
    [[ -n "${!v}" ]] || { printf 'FAIL  extract %s from live files\n' "$v"; exit 1; }
done
echo "extracted: slug=$SLUG title=$CLIENT_TITLE user=$SERVICE_USER domain=$SERVER_NAME instance=$INSTANCE_LABEL api=$API_PORT novnc=$NOVNC_PORT display=$DISPLAY_NUM uc=$UC_CHROME_MAIN"

SUBST_MAP="__SLUG__	$SLUG
__CLIENT_TITLE__	$CLIENT_TITLE
__INSTANCE_LABEL__	$INSTANCE_LABEL
__SERVICE_USER__	$SERVICE_USER
__SERVER_NAME__	$SERVER_NAME
__SERVER_NAME_REGEX__	$SERVER_NAME_REGEX
__OWNER_TELEGRAM_IDS__	$OWNER_TELEGRAM_IDS
__BOT_TOKEN__	$BOT_TOKEN
__GEMINI_API_KEY__	$GEMINI_API_KEY
__API_PORT__	$API_PORT
__NOVNC_PORT__	$NOVNC_PORT
__VNC_PORT__	5900
__DISPLAY__	$DISPLAY_NUM
__UC_CHROME_MAIN__	$UC_CHROME_MAIN"

# --- byte-compare every gated file -------------------------------------------
render "$TEMPLATE_DIR/systemd-api.service.tmpl"   "$WORK/r-api.service"
report "systemd techno1688-api.service"  "$WORK/r-api.service"  "$WORK/live-api.service"

render "$TEMPLATE_DIR/systemd-bot.service.tmpl"   "$WORK/r-bot.service"
report "systemd techno1688-bot.service"  "$WORK/r-bot.service"  "$WORK/live-bot.service"

render "$TEMPLATE_DIR/provider.env.tmpl"          "$WORK/r-provider.env"
report "/etc/techno1688/provider.env"             "$WORK/r-provider.env"  "$WORK/live-provider.env"

render "$TEMPLATE_DIR/env.tmpl" "$WORK/r-env"; sed -i 's/$/\r/' "$WORK/r-env"
report "repo .env (CRLF as on live)"              "$WORK/r-env"  "$WORK/live-env"

render "$TEMPLATE_DIR/env.local.tmpl"             "$WORK/r-env.local"
report "repo .env.local"                          "$WORK/r-env.local"  "$WORK/live-env.local"

render "$TEMPLATE_DIR/nginx-site.conf.tmpl"       "$WORK/r-nginx.conf"
report "nginx sites-available/techno1688"         "$WORK/r-nginx.conf"  "$WORK/live-nginx-site.conf"

# --- migration gate ----------------------------------------------------------
echo "== migration set =="
MODULES="$(cd "$REPO_ROOT" && ls app/db/*_migration.py)"
EXPECTED_COUNT=0
for m in $MODULES; do
    base="$(basename "$m")"
    EXPECTED_COUNT=$((EXPECTED_COUNT + 1))
    # Compare the committed blob (git show), not the working tree: Windows
    # core.autocrlf rewrites endings on checkout, while the live VPS files
    # keep their original mixed endings (known repo gotcha).
    if cmp -s <(git -C "$REPO_ROOT" show "HEAD:app/db/$base") "$WORK/live-$base"; then
        printf 'PASS  app/db/%s byte-identical to live (git blob)\n' "$base"
        PASS=$((PASS + 1))
    else
        printf 'FAIL  app/db/%s differs from live\n' "$base"
        FAIL=$((FAIL + 1))
    fi
    if grep -q 'if __name__ == "__main__"' "$REPO_ROOT/app/db/$base" \
       && grep -qE '^[A-Z_0-9]*SCHEMA_VERSION = ' "$REPO_ROOT/app/db/$base"; then
        printf 'PASS  app/db/%s standalone runner + registry version\n' "$base"
        PASS=$((PASS + 1))
    else
        printf 'FAIL  app/db/%s missing __main__ or SCHEMA_VERSION\n' "$base"
        FAIL=$((FAIL + 1))
    fi
done
echo "bootstrap DB init order: create_all (app/db/models.py) -> all migrations (python -m app.db.<module>, idempotent) -> registry must list all $EXPECTED_COUNT versions"

printf '\nGATE SUMMARY: %d PASS, %d FAIL\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]] || exit 1
echo "gate PASSED: templates reproduce the live techno1688 config byte-for-byte"
