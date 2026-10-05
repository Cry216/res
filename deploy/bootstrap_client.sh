#!/usr/bin/env bash
# =============================================================================
# Phase 3b operator cloning kit: bootstrap a CLIENT VPS for one bot instance.
#
# Runs ON the client VPS as root:
#     sudo bash bootstrap_client.sh /root/<slug>.params [--dry-run]
#
# Every value is derived from the production techno1688 VPS (snapshot
# 2026-10-05, repo tag phase-burnin-hf4-20261005) via deploy/templates/*.
# Nothing client-specific lives in this file or in the repo: all per-client
# values come from the operator-maintained params file (see
# deploy/client_params.example.env).
#
# HARD SAFETY: refuses to run on the production techno1688 VPS.
# Idempotent: safe to re-run; every step is guarded.
# DRY_RUN=1 / --dry-run: prints the planned actions, renders all templates
# into a staging dir, executes nothing and writes nothing outside that dir.
#
# App runtime code is NEVER touched here: this script only provisions the
# system, renders config from templates, initializes the DB (ORM create_all
# + the repo's own idempotent migrations) and manages systemd units.
# =============================================================================
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_DIR="$SCRIPT_DIR/templates"
DRY_RUN=0
SKIP_PACKAGES=0
PARAMS_FILE=""
STAGE_DIR=""
PASS=0
FAIL=0
PLAN=0
# Path prefix for /opt/<slug>/... — overridable only for local dry-run testing.
APP_ROOT_PREFIX="${BOOTSTRAP_APP_ROOT_PREFIX:-/opt}"

log()  { printf '\n=== %s\n' "$*"; }
info() { printf '  %s\n' "$*"; }
die()  { printf 'FATAL: %s\n' "$*" >&2; exit 1; }

trap '[[ -n "$STAGE_DIR" && -d "$STAGE_DIR" && "$DRY_RUN" -eq 0 ]] && rm -rf "$STAGE_DIR"' EXIT

# --- run helpers -------------------------------------------------------------
run() {  # execute a state-changing command (or print it in dry-run)
    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "[DRY-RUN] $*"
    else
        "$@"
    fi
}

run_pipe() {  # run() for pipelines: pass as a single bash -c string
    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "[DRY-RUN] bash -c \"$1\""
    else
        bash -c "$1"
    fi
}

esc_repl() {  # escape a value for use as sed replacement (delimiter |)
    printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

# render <template> <outfile>; SUBST_MAP is a newline-separated list of
# __TOKEN__<tab>value pairs (values must be single-line).
# CR is stripped from the template first: a Windows checkout (core.autocrlf)
# turns the stored LF blobs into CRLF working-tree files, and systemd/bash
# on the client VPS would choke on CRLF.
render() {
    local tmpl="$1" out="$2" token value
    sed 's/\r$//' "$tmpl" > "$out"
    while IFS=$'\t' read -r token value; do
        [[ -z "$token" ]] && continue
        sed -i "s|${token}|$(esc_repl "$value")|g" "$out"
    done <<< "$SUBST_MAP"
}

# install_rendered <rendered> <dest> <mode> <owner> <group> [crlf]
install_rendered() {
    local src="$1" dest="$2" mode="$3" owner="$4" group="$5" crlf="${6:-lf}"
    if [[ "$crlf" == "crlf" ]]; then
        sed -e 's/$/\r/' "$src" > "$src.crlf"
        src="$src.crlf"
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "[DRY-RUN] install -m $mode -o $owner -g $group $src -> $dest$( [[ "$crlf" == crlf ]] && echo ' (CRLF)' )"
    else
        install -m "$mode" -o "$owner" -g "$group" "$src" "$dest"
    fi
}

# --- params ------------------------------------------------------------------
load_params() {
    [[ -f "$PARAMS_FILE" ]] || die "params file not found: $PARAMS_FILE"
    local key value
    while IFS='=' read -r key value || [[ -n "$key" ]]; do
        key="$(printf '%s' "$key" | tr -d '[:space:]')"
        [[ -z "$key" || "$key" == \#* ]] && continue
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        case "$key" in
            CLIENT_SLUG|CLIENT_TITLE|INSTANCE_LABEL|SERVICE_USER|SERVER_NAME|\
            CERTBOT_EMAIL|OWNER_TELEGRAM_IDS|BOT_TOKEN|GEMINI_API_KEY|API_PORT|\
            NOVNC_PORT|VNC_PORT|DISPLAY|UC_CHROME_VERSION_MAIN)
                printf -v "$key" '%s' "$value" ;;
            *) die "unknown params key: $key" ;;
        esac
    done < "$PARAMS_FILE"

    for v in CLIENT_SLUG CLIENT_TITLE INSTANCE_LABEL SERVICE_USER SERVER_NAME \
             OWNER_TELEGRAM_IDS BOT_TOKEN GEMINI_API_KEY; do
        [[ -n "${!v:-}" ]] || die "required param is empty: $v"
        [[ "${!v}" == __*__ || "${!v}" == *REDACTED* ]] && die "param $v still holds a placeholder"
    done
    [[ "$CLIENT_SLUG" =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "CLIENT_SLUG must be dns-safe: $CLIENT_SLUG"
    [[ "$DISPLAY" =~ ^:[0-9]+$ ]] || die "DISPLAY must look like :99"
    for p in API_PORT NOVNC_PORT VNC_PORT; do
        [[ "${!p}" =~ ^[0-9]+$ ]] || die "$p must be numeric"
    done
    [[ "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "SERVICE_USER invalid: $SERVICE_USER"
    [[ "$SERVER_NAME" =~ ^[A-Za-z0-9.-]+$ ]] || die "SERVER_NAME invalid: $SERVER_NAME"
    [[ -n "$CERTBOT_EMAIL" ]] || die "CERTBOT_EMAIL is required for Let's Encrypt"
}

# --- safety ------------------------------------------------------------------
prod_guard() {
    if [[ -d /opt/techno1688 ]] || systemctl cat techno1688-api.service >/dev/null 2>&1; then
        die "live techno1688 production VPS detected — the cloning kit must never run here"
    fi
    if [[ "$CLIENT_SLUG" == "techno1688" ]]; then
        die "CLIENT_SLUG=techno1688 is reserved for the operator's own production instance"
    fi
}

# --- steps -------------------------------------------------------------------
APP_ROOT=""

step_packages() {
    log "STEP 1/9 system packages"
    local base=(ca-certificates curl gnupg sqlite3 ufw xvfb x11vnc novnc websockify \
                nginx redis-server fonts-liberation libnss3 libgbm1)
    local need=() p
    if [[ "$SKIP_PACKAGES" -eq 1 ]]; then
        info "[skip] --skip-packages"
        return 0
    fi
    for p in "${base[@]}"; do
        dpkg -s "$p" >/dev/null 2>&1 || need+=("$p")
    done
    if ! command -v python3.11 >/dev/null 2>&1; then
        run bash -c "add-apt-repository -y ppa:deadsnakes/ppa"
        need+=(python3.11 python3.11-venv python3.11-dev)
    fi
    if ! dpkg -s google-chrome-stable >/dev/null 2>&1; then
        run bash -c "install -m 644 /dev/stdin /usr/share/keyrings/google-chrome.gpg < <(curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor)"
        run bash -c "echo 'deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main' > /etc/apt/sources.list.d/google-chrome.list"
        need+=(google-chrome-stable)
    fi
    if [[ ${#need[@]} -gt 0 ]]; then
        info "to install: ${need[*]}"
        run apt-get update -qq
        run env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}"
    else
        info "all base packages already present"
    fi
}

step_timezone() {
    log "STEP 2/9 timezone (quiet hours depend on it — BEFORE units start)"
    run timedatectl set-timezone Asia/Almaty
    run timedatectl set-ntp true
}

step_user() {
    log "STEP 3/9 service user"
    if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
        info "user $SERVICE_USER already exists"
    else
        run useradd -m -s /bin/bash "$SERVICE_USER"
    fi
}

step_app_root() {
    log "STEP 4/9 application tree (delivered by operator rsync, no GitHub creds on this VPS)"
    APP_ROOT="$APP_ROOT_PREFIX/$CLIENT_SLUG/Research-products-commercial"
    if [[ ! -f "$APP_ROOT/requirements.txt" || ! -d "$APP_ROOT/app" || ! -d "$APP_ROOT/src" ]]; then
        die "app tree incomplete at $APP_ROOT — rsync the repo first (see CLIENT_CHECKLIST.md step 3)"
    fi
    run chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_ROOT"
}

step_venv() {
    log "STEP 5/9 python 3.11 venv + requirements"
    local venv="$APP_ROOT/.venv"
    local stamp="$venv/.requirements.sha256"
    local req_hash current=""
    req_hash="$(sha256sum "$APP_ROOT/requirements.txt" | cut -d' ' -f1)"
    if [[ -x "$venv/bin/python" ]] && [[ -f "$stamp" ]] && [[ "$(cat "$stamp")" == "$req_hash" ]]; then
        current="$("$venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo none)"
        if [[ "$current" == "3.11" ]]; then
            info "venv up to date (python 3.11, requirements sha256 unchanged)"
            return 0
        fi
    fi
    run bash -c "cd '$APP_ROOT' && python3.11 -m venv .venv"
    run bash -c "cd '$APP_ROOT' && .venv/bin/pip install --upgrade pip -q"
    run bash -c "cd '$APP_ROOT' && .venv/bin/pip install -r requirements.txt -q"
    if [[ "$DRY_RUN" -eq 0 ]]; then
        printf '%s\n' "$req_hash" > "$stamp"
        chown "$SERVICE_USER:$SERVICE_USER" "$stamp"
    else
        info "[DRY-RUN] write requirements stamp $stamp"
    fi
    run chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_ROOT/.venv"
}

step_env_files() {
    log "STEP 6/9 environment files (3-layer env structure of production)"
    local etc_dir="/etc/$CLIENT_SLUG"
    local chrome_main="$UC_CHROME_VERSION_MAIN"
    if [[ -z "$chrome_main" ]]; then
        if [[ "$DRY_RUN" -eq 1 ]]; then
            chrome_main="(auto-detect on real run)"
        else
            chrome_main="$("/opt/google/chrome/chrome" --version | grep -oE '^[0-9]+' )"
            [[ "$chrome_main" =~ ^[0-9]+$ ]] || die "cannot detect chrome major version; set UC_CHROME_VERSION_MAIN in params"
        fi
    fi
    local server_name_regex
    server_name_regex="$(printf '%s' "$SERVER_NAME" | sed -e 's/\./\\./g')"

    SUBST_MAP="__SLUG__	$CLIENT_SLUG
__CLIENT_TITLE__	$CLIENT_TITLE
__INSTANCE_LABEL__	$INSTANCE_LABEL
__SERVICE_USER__	$SERVICE_USER
__SERVER_NAME__	$SERVER_NAME
__SERVER_NAME_REGEX__	$server_name_regex
__OWNER_TELEGRAM_IDS__	$OWNER_TELEGRAM_IDS
__BOT_TOKEN__	$BOT_TOKEN
__GEMINI_API_KEY__	$GEMINI_API_KEY
__API_PORT__	$API_PORT
__NOVNC_PORT__	$NOVNC_PORT
__VNC_PORT__	$VNC_PORT
__DISPLAY__	$DISPLAY
__UC_CHROME_MAIN__	$chrome_main"

    run mkdir -p "$etc_dir"
    render "$TEMPLATE_DIR/provider.env.tmpl" "$STAGE_DIR/provider.env"
    install_rendered "$STAGE_DIR/provider.env" "$etc_dir/provider.env" 640 root "$SERVICE_USER"
    render "$TEMPLATE_DIR/env.tmpl" "$STAGE_DIR/env"
    install_rendered "$STAGE_DIR/env" "$APP_ROOT/.env" 600 "$SERVICE_USER" "$SERVICE_USER" crlf
    render "$TEMPLATE_DIR/env.local.tmpl" "$STAGE_DIR/env.local"
    install_rendered "$STAGE_DIR/env.local" "$APP_ROOT/.env.local" 600 "$SERVICE_USER" "$SERVICE_USER"

    for dir in "data_$INSTANCE_LABEL" "exports_$INSTANCE_LABEL" "browser_profiles_$INSTANCE_LABEL"; do
        run mkdir -p "$APP_ROOT/$dir"
        run chown "$SERVICE_USER:$SERVICE_USER" "$APP_ROOT/$dir"
    done
}

step_db() {
    log "STEP 7/9 database init (ORM create_all) + ALL pending migrations"
    local db_file="$APP_ROOT/data_$INSTANCE_LABEL/app.db"
    if [[ "$DRY_RUN" -eq 0 && ! -f "$db_file" ]]; then
        info "creating schema from app/db/models.py (no fresh-DB init exists in code; models are the only schema source)"
        su -s /bin/bash "$SERVICE_USER" -c "cd '$APP_ROOT' && .venv/bin/python -" <<'PY'
import asyncio

from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.db.models import Base


async def main() -> None:
    engine = create_async_engine(settings.database_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    print("create_all=done")


asyncio.run(main())
PY
    else
        info "[DRY-RUN] create_all into $db_file (skipped: file already present or dry-run)"
    fi

    local path modname
    for path in "$APP_ROOT"/app/db/*_migration.py; do
        [[ -e "$path" ]] || die "no migration modules found in $APP_ROOT/app/db/"
        modname="$(basename "$path" .py)"
        info "applying migration module: $modname (idempotent)"
        run su -s /bin/bash "$SERVICE_USER" -c "cd '$APP_ROOT' && .venv/bin/python -m app.db.$modname"
    done

    if [[ "$DRY_RUN" -eq 0 ]]; then
        local expected_modules expected_missing version
        expected_modules=("$APP_ROOT"/app/db/*_migration.py)
        expected_missing=""
        for path in "${expected_modules[@]}"; do
            version="$(grep -hE '^[A-Z_0-9]*SCHEMA_VERSION = ' "$path" | head -1 | sed -E 's/^[A-Z_0-9]*SCHEMA_VERSION = "([^"]+)".*/\1/')"
            if ! sqlite3 "$db_file" "SELECT 1 FROM app_schema_migrations WHERE version = '$version'" | grep -q 1; then
                expected_missing+="$version "
            fi
        done
        [[ -z "$expected_missing" ]] || die "migrations missing from registry: $expected_missing"
        info "app_schema_migrations registry: all ${#expected_modules[@]} expected versions present"
    else
        info "[DRY-RUN] registry verification via sqlite3 (real run only)"
    fi
}

step_units() {
    log "STEP 8/9 systemd units + display stack"
    render "$TEMPLATE_DIR/systemd-api.service.tmpl" "$STAGE_DIR/api.service"
    install_rendered "$STAGE_DIR/api.service" "/etc/systemd/system/$CLIENT_SLUG-api.service" 644 root root
    render "$TEMPLATE_DIR/systemd-bot.service.tmpl" "$STAGE_DIR/bot.service"
    install_rendered "$STAGE_DIR/bot.service" "/etc/systemd/system/$CLIENT_SLUG-bot.service" 644 root root
    render "$TEMPLATE_DIR/systemd-display.service.tmpl" "$STAGE_DIR/display.service"
    install_rendered "$STAGE_DIR/display.service" "/etc/systemd/system/$CLIENT_SLUG-display.service" 644 root root
    render "$TEMPLATE_DIR/display_stack.sh.tmpl" "$STAGE_DIR/display_stack.sh"
    install_rendered "$STAGE_DIR/display_stack.sh" "/usr/local/bin/$CLIENT_SLUG-display-stack.sh" 755 root root

    run systemctl daemon-reload
    run systemctl enable "$CLIENT_SLUG-display.service" "$CLIENT_SLUG-api.service" "$CLIENT_SLUG-bot.service"
}

step_nginx_ufw() {
    log "STEP 9/9 nginx + TLS + ufw"
    local cert_dir="/etc/letsencrypt/live/$SERVER_NAME"
    local site="/etc/nginx/sites-available/$CLIENT_SLUG"
    local enabled="/etc/nginx/sites-enabled/$CLIENT_SLUG"

    if [[ "$DRY_RUN" -eq 0 && ! -f "$cert_dir/fullchain.pem" ]]; then
        info "no certificate yet — issuing via certbot --nginx (same authenticator as production)"
        render "$TEMPLATE_DIR/nginx-site-http.conf.tmpl" "$STAGE_DIR/nginx-http.conf"
        install_rendered "$STAGE_DIR/nginx-http.conf" "$site" 644 root root
        run ln -sfn "$site" "$enabled"
        run mkdir -p /var/www/letsencrypt
        run bash -c "command -v nginx && nginx -t"
        run systemctl reload nginx 2>/dev/null || run systemctl start nginx
        run certbot certonly --nginx -n --agree-tos -m "$CERTBOT_EMAIL" -d "$SERVER_NAME"
    elif [[ "$DRY_RUN" -eq 1 ]]; then
        info "[DRY-RUN] if $cert_dir/fullchain.pem missing: install http-only site -> certbot certonly --nginx -d $SERVER_NAME"
    fi

    render "$TEMPLATE_DIR/nginx-site.conf.tmpl" "$STAGE_DIR/nginx-site.conf"
    install_rendered "$STAGE_DIR/nginx-site.conf" "$site" 644 root root
    run ln -sfn "$site" "$enabled"
    run bash -c "command -v nginx && nginx -t"
    run systemctl reload nginx 2>/dev/null || run systemctl start nginx

    run ufw default deny incoming
    run ufw default allow outgoing
    run ufw allow 22/tcp
    run ufw allow 80/tcp
    run ufw allow 443/tcp
    run ufw --force enable
}

step_start() {
    log "START services (display -> api -> bot; ordered by systemd dependencies)"
    run systemctl enable --now "$CLIENT_SLUG-display.service" "$CLIENT_SLUG-api.service"
    run bash -c "sleep 2"
    run systemctl enable --now "$CLIENT_SLUG-bot.service"
    run bash -c "sleep 3"
}

# --- self-check --------------------------------------------------------------
chk() {
    local name="$1"; shift
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf 'PLAN  %s\n' "$name"
        PLAN=$((PLAN + 1))
        return 0
    fi
    if "$@" >/dev/null 2>&1; then
        printf 'PASS  %s\n' "$name"; PASS=$((PASS + 1))
    else
        printf 'FAIL  %s\n' "$name"; FAIL=$((FAIL + 1))
    fi
}

self_check() {
    log "SELF-CHECK"
    local db_file="$APP_ROOT/data_$INSTANCE_LABEL/app.db"
    local etc_dir="/etc/$CLIENT_SLUG"
    local versions_missing="" version path

    chk "timezone is Asia/Almaty" bash -c "[[ \$(timedatectl show -p Timezone --value) == 'Asia/Almaty' ]]"
    chk "service user exists" getent passwd "$SERVICE_USER"
    for p in ca-certificates curl gnupg sqlite3 ufw xvfb x11vnc novnc websockify \
             nginx redis-server fonts-liberation libnss3 libgbm1 \
             python3.11 python3.11-venv google-chrome-stable; do
        chk "package $p" dpkg -s "$p"
    done
    chk "app tree markers" bash -c "[[ -f '$APP_ROOT/requirements.txt' && -d '$APP_ROOT/app' && -d '$APP_ROOT/src' && -d '$APP_ROOT/app/db' ]]"
    chk "venv python 3.11" bash -c "'$APP_ROOT/.venv/bin/python' -c 'import sys; assert sys.version_info[:2] == (3, 11)'"
    chk "venv imports (uvicorn aiogram sqlalchemy aiosqlite)" bash -c "'$APP_ROOT/.venv/bin/python' -c 'import uvicorn, aiogram, sqlalchemy, aiosqlite'"
    chk "chrome binary" bash -c "[[ -x /opt/google/chrome/chrome ]]"

    chk "provider.env perms 640 root:$SERVICE_USER" bash -c "[[ \$(stat -c '%a %U %G' '$etc_dir/provider.env') == '640 root $SERVICE_USER' ]]"
    chk "repo .env perms 600" bash -c "[[ \$(stat -c '%a %U %G' '$APP_ROOT/.env') == '600 $SERVICE_USER $SERVICE_USER' ]]"
    chk "repo .env.local perms 600" bash -c "[[ \$(stat -c '%a %U %G' '$APP_ROOT/.env.local') == '600 $SERVICE_USER $SERVICE_USER' ]]"
    chk "env files free of template placeholders" bash -c "! grep -rE '__[A-Z_]+__' '$etc_dir/provider.env' '$APP_ROOT/.env' '$APP_ROOT/.env.local'"

    for d in "data_$INSTANCE_LABEL" "exports_$INSTANCE_LABEL" "browser_profiles_$INSTANCE_LABEL"; do
        chk "data dir $d" bash -c "[[ -d '$APP_ROOT/$d' ]]"
    done

    chk "database file exists" bash -c "[[ -f '$db_file' ]]"
    if [[ "$DRY_RUN" -eq 0 && -f "$db_file" ]]; then
        for path in "$APP_ROOT"/app/db/*_migration.py; do
            version="$(grep -hE '^[A-Z_0-9]*SCHEMA_VERSION = ' "$path" | head -1 | sed -E 's/^[A-Z_0-9]*SCHEMA_VERSION = "([^"]+)".*/\1/')"
            versions_missing+="$version "
        done
        chk "migration registry complete" bash -c "registered=\$(sqlite3 '$db_file' 'SELECT version FROM app_schema_migrations'); for v in $versions_missing; do grep -qx \"\$v\" <<< \"\$registered\" || exit 1; done"
    fi

    for u in api bot display; do
        chk "unit $CLIENT_SLUG-$u installed" bash -c "[[ -f /etc/systemd/system/$CLIENT_SLUG-$u.service ]]"
        chk "unit $CLIENT_SLUG-$u enabled" systemctl is-enabled "$CLIENT_SLUG-$u.service"
        chk "unit $CLIENT_SLUG-$u active" systemctl is-active "$CLIENT_SLUG-$u.service"
    done
    chk "display socket present" bash -c "[[ -S /tmp/.X11-unix/X${DISPLAY#:} ]]"
    chk "redis responds" bash -c "redis-cli -u redis://127.0.0.1:6379/0 ping | grep -q PONG"
    chk "api listening on 127.0.0.1:$API_PORT" bash -c "ss -tln | grep -q '127.0.0.1:$API_PORT'"
    chk "noVNC port loopback-only" bash -c "ss -tln | grep '127.0.0.1:$NOVNC_PORT' && ! ss -tln | grep '0.0.0.0:$NOVNC_PORT'"
    chk "VNC port loopback-only" bash -c "ss -tln | grep '127.0.0.1:$VNC_PORT' && ! ss -tln | grep '0.0.0.0:$VNC_PORT'"
    chk "api port loopback-only" bash -c "! ss -tln | grep '0.0.0.0:$API_PORT'"
    chk "nginx config valid" nginx -t
    chk "TLS certificate present" bash -c "[[ -f /etc/letsencrypt/live/$SERVER_NAME/fullchain.pem ]]"
    chk "nginx site enabled" bash -c "[[ -L /etc/nginx/sites-enabled/$CLIENT_SLUG ]]"
    chk "ufw active" bash -c "ufw status | grep -q 'Status: active'"
    chk "ufw rules 22/80/443" bash -c "ufw status | grep -qE '22/tcp' && ufw status | grep -qE '80/tcp' && ufw status | grep -qE '443/tcp'"

    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '\nSELF-CHECK SUMMARY: dry-run — %d planned checks listed above, nothing executed.\n' "$PLAN"
    else
        printf '\nSELF-CHECK SUMMARY: %d PASS, %d FAIL\n' "$PASS" "$FAIL"
        [[ "$FAIL" -eq 0 ]] || die "self-check has failures — fix them before handing the client over"
        info "bootstrap complete: $CLIENT_SLUG-api / $CLIENT_SLUG-bot / $CLIENT_SLUG-display are up"
    fi
}

# --- main --------------------------------------------------------------------
usage() {
    cat <<'USAGE'
Usage: sudo bash bootstrap_client.sh <params.env> [--dry-run] [--skip-packages]

  params.env        per-client parameters (copy of deploy/client_params.example.env,
                    filled in, chmod 600, NEVER committed)
  --dry-run         render templates + print planned actions, change nothing
  --skip-packages   skip the apt step (reruns on an already-provisioned box)
USAGE
}

main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            --skip-packages) SKIP_PACKAGES=1 ;;
            -h|--help) usage; exit 0 ;;
            *)
                [[ -z "$PARAMS_FILE" ]] || die "unexpected argument: $1"
                PARAMS_FILE="$1" ;;
        esac
        shift
    done
    [[ -n "$PARAMS_FILE" ]] || { usage; exit 1; }
    [[ -d "$TEMPLATE_DIR" ]] || die "templates dir not found next to script: $TEMPLATE_DIR"

    STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bootstrap-stage.XXXXXX")"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf 'MODE: DRY-RUN — templates render into %s (kept for inspection)\n' "$STAGE_DIR"
    fi

    load_params
    prod_guard

    printf 'CLIENT_SLUG=%s  SERVER_NAME=%s  SERVICE_USER=%s  APP_ROOT=/opt/%s/Research-products-commercial\n' \
        "$CLIENT_SLUG" "$SERVER_NAME" "$SERVICE_USER" "$CLIENT_SLUG"

    step_packages
    step_timezone
    step_user
    step_app_root
    step_venv
    step_env_files
    step_db
    step_units
    step_nginx_ufw
    step_start
    self_check
}

main "$@"
