from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from ipaddress import ip_address
from os import getenv
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parents[2]
LOCAL_ENV_FILE = ROOT_DIR / ".env.local"
ENV_FILE = ROOT_DIR / ".env"

TOKEN_PLACEHOLDERS = {
    "",
    "<commercial_bot_token_from_botfather>",
    "paste_your_real_telegram_bot_token_here",
    "your_telegram_bot_token_here",
}

PUBLIC_1688_AUTH_CONFIG_ERROR = (
    "1688 auth link is not configured. Set PUBLIC_1688_AUTH_BASE_URL to the trusted "
    "HTTPS domain ending in /auth/1688."
)


class Public1688AuthBaseUrlConfigurationError(RuntimeError):
    pass

DEFAULT_MAX_ACTIVE_1688_WATCH_PER_USER = 3
DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS = 1200
WATCH_1688_REPLY_INTERVAL_SECONDS_ENV = "WATCH_1688_REPLY_INTERVAL_SECONDS"


@dataclass(frozen=True, slots=True)
class Settings:
    bot_instance_name: str
    bot_token: str
    database_url: str
    redis_url: str
    local_owner_log_db_path: Path
    exports_dir: Path
    public_1688_auth_base_url: str
    openai_api_key: str
    gemini_api_key: str
    env: str
    china_search_provider: str
    use_direct_scraping_fallback: bool
    apify_token: str
    apify_aliexpress_actor: str
    apify_alibaba_actor: str
    apify_1688_actor: str
    serpapi_key: str
    serpapi_api_key: str
    api_1688_base_url: str
    api_1688_key: str
    default_daily_search_limit: int
    search_timeout_seconds: float
    max_results_per_provider: int
    environment: str
    usd_to_kzt: int
    cny_to_kzt: int
    enable_clip_reranking: bool
    clip_model_name: str
    clip_pretrained: str
    image_download_timeout_seconds: float
    image_download_max_bytes: int
    debug_search_pipeline: bool
    auto_send_1688_messages: bool
    auto_send_1688_first_contact: bool
    auto_1688_send_ambiguous_followup: bool
    visible_1688_automation: bool
    allow_unverified_1688_chat_send: bool
    close_1688_browser_on_success: bool
    uc_chrome_version_main: int
    dry_run_1688_chat: bool
    keep_1688_browser_open: bool
    supplier_1688_refresh_days: int
    max_1688_messages_per_supplier_per_hour: int
    max_1688_suppliers_per_day: int
    min_1688_seconds_between_messages: int
    max_1688_negotiation_turns: int
    supplier_1688_reply_wait_seconds: int
    watch_1688_reply_interval_seconds: int
    watch_1688_visible_browser: bool
    watch_1688_close_browser_after_check: bool
    max_active_1688_watch_per_user: int
    admin_telegram_ids: tuple[int, ...]


def _load_environment() -> None:
    if LOCAL_ENV_FILE.exists():
        load_dotenv(LOCAL_ENV_FILE, override=True)

    if ENV_FILE.exists():
        load_dotenv(ENV_FILE, override=False)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_environment()

    redis_url = getenv("REDIS_URL", "redis://localhost:6379/0").strip()
    import sys
    from urllib.parse import urlparse, urlunparse
    if sys.platform == "win32":
        try:
            parsed = urlparse(redis_url)
            if parsed.hostname == "redis":
                netloc = "localhost"
                if parsed.port:
                    netloc = f"localhost:{parsed.port}"
                parsed = parsed._replace(netloc=netloc)
                redis_url = urlunparse(parsed)
        except Exception:
            pass

    return Settings(
        bot_instance_name=getenv("BOT_INSTANCE_NAME", "default").strip() or "default",
        bot_token=getenv("BOT_TOKEN", "").strip(),
        database_url=getenv("DATABASE_URL", "sqlite+aiosqlite:///./app.db").strip(),
        redis_url=redis_url,
        local_owner_log_db_path=_env_path(
            "LOCAL_OWNER_LOG_DB_PATH",
            ROOT_DIR / "data" / "local_owner_logs.db",
        ),
        exports_dir=_env_path("EXPORTS_DIR", ROOT_DIR / "exports"),
        public_1688_auth_base_url=get_public_1688_auth_base_url(),
        openai_api_key=getenv("OPENAI_API_KEY", "").strip(),
        gemini_api_key=getenv("GEMINI_API_KEY", "").strip(),
        env=(getenv("ENVIRONMENT") or getenv("ENV", "local")).strip(),
        china_search_provider=getenv("CHINA_SEARCH_PROVIDER", "mock").strip().lower(),
        use_direct_scraping_fallback=_env_bool("USE_DIRECT_SCRAPING_FALLBACK", True),
        apify_token=getenv("APIFY_TOKEN", "").strip(),
        apify_aliexpress_actor=getenv("APIFY_ALIEXPRESS_ACTOR", "").strip(),
        apify_alibaba_actor=getenv("APIFY_ALIBABA_ACTOR", "").strip(),
        apify_1688_actor=getenv("APIFY_1688_ACTOR", "").strip(),
        serpapi_key=(getenv("SERPAPI_API_KEY") or getenv("SERPAPI_KEY", "")).strip(),
        serpapi_api_key=(getenv("SERPAPI_API_KEY") or getenv("SERPAPI_KEY", "")).strip(),
        api_1688_base_url=getenv("API_1688_BASE_URL", "").strip().rstrip("/"),
        api_1688_key=getenv("API_1688_KEY", "").strip(),
        default_daily_search_limit=_env_int("DEFAULT_DAILY_SEARCH_LIMIT", 20),
        search_timeout_seconds=_env_float("SEARCH_TIMEOUT_SECONDS", 20.0),
        max_results_per_provider=_env_int("MAX_RESULTS_PER_PROVIDER", 10),
        environment=(getenv("ENVIRONMENT") or getenv("ENV", "local")).strip(),
        usd_to_kzt=_env_int("USD_TO_KZT", 500),
        cny_to_kzt=_env_int("CNY_TO_KZT", 70),
        enable_clip_reranking=_env_bool("ENABLE_CLIP_RERANKING", False),
        clip_model_name=getenv("CLIP_MODEL_NAME", "ViT-B-32").strip(),
        clip_pretrained=getenv("CLIP_PRETRAINED", "laion2b_s34b_b79k").strip(),
        image_download_timeout_seconds=_env_float("IMAGE_DOWNLOAD_TIMEOUT_SECONDS", 10.0),
        image_download_max_bytes=_env_int("IMAGE_DOWNLOAD_MAX_BYTES", 5_000_000),
        debug_search_pipeline=_env_bool("DEBUG_SEARCH_PIPELINE", False),
        auto_send_1688_messages=_env_bool("AUTO_SEND_1688_MESSAGES", False),
        auto_send_1688_first_contact=_env_bool("AUTO_SEND_1688_FIRST_CONTACT", False),
        auto_1688_send_ambiguous_followup=_env_bool("AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP", False),
        visible_1688_automation=_env_bool("VISIBLE_1688_AUTOMATION", False),
        allow_unverified_1688_chat_send=_env_bool("ALLOW_UNVERIFIED_1688_CHAT_SEND", False),
        close_1688_browser_on_success=_env_bool("CLOSE_1688_BROWSER_ON_SUCCESS", True),
        uc_chrome_version_main=_env_int("UC_CHROME_VERSION_MAIN", 0),
        dry_run_1688_chat=_env_bool("DRY_RUN_1688_CHAT", True),
        keep_1688_browser_open=_env_bool("KEEP_1688_BROWSER_OPEN", True),
        supplier_1688_refresh_days=_env_int("SUPPLIER_1688_REFRESH_DAYS", 30),
        max_1688_messages_per_supplier_per_hour=_env_int("MAX_1688_MESSAGES_PER_SUPPLIER_PER_HOUR", 10),
        max_1688_suppliers_per_day=_env_int("MAX_1688_SUPPLIERS_PER_DAY", 20),
        min_1688_seconds_between_messages=_env_int("MIN_1688_SECONDS_BETWEEN_MESSAGES", 30),
        max_1688_negotiation_turns=_env_int("MAX_1688_NEGOTIATION_TURNS", 5),
        supplier_1688_reply_wait_seconds=_env_int("SUPPLIER_1688_REPLY_WAIT_SECONDS", 90),
        watch_1688_reply_interval_seconds=get_watch_1688_reply_interval_seconds(),
        watch_1688_visible_browser=_env_bool("WATCH_1688_VISIBLE_BROWSER", False),
        watch_1688_close_browser_after_check=_env_bool("WATCH_1688_CLOSE_BROWSER_AFTER_CHECK", False),
        max_active_1688_watch_per_user=_env_int(
            "MAX_ACTIVE_1688_WATCH_PER_USER",
            DEFAULT_MAX_ACTIVE_1688_WATCH_PER_USER,
        ),
        admin_telegram_ids=parse_admin_telegram_ids(getenv("ADMIN_TELEGRAM_IDS", "")),
    )


def _env_bool(name: str, default: bool) -> bool:
    value = getenv(name)
    if value is None:
        return default

    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(getenv(name, str(default)).strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(getenv(name, str(default)).strip())
    except ValueError:
        return default


def _env_path(name: str, default: Path) -> Path:
    raw_value = getenv(name, "").strip()
    path = Path(raw_value).expanduser() if raw_value else default
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def get_public_1688_auth_base_url() -> str:
    return getenv("PUBLIC_1688_AUTH_BASE_URL", "").strip().rstrip("/")


def require_public_1688_auth_base_url() -> str:
    value = get_public_1688_auth_base_url()
    if not _is_reachable_public_1688_auth_base_url(value):
        raise Public1688AuthBaseUrlConfigurationError(PUBLIC_1688_AUTH_CONFIG_ERROR)
    return value


def get_supplier_1688_profile_root() -> Path:
    configured = (
        getenv("SUPPLIER_1688_PROFILE_ROOT")
        or getenv("NEGOTIATOR_USER_PROFILE_ROOT")
        or ""
    ).strip()
    return Path(configured).expanduser() if configured else Path("browser_profiles")


def _is_reachable_public_1688_auth_base_url(value: str) -> bool:
    parsed = urlparse(str(value or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() != "https" or not host:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment or parsed.path.rstrip("/") != "/auth/1688":
        return False
    try:
        if parsed.port not in {None, 443}:
            return False
    except ValueError:
        return False
    if host == "your-commercial-domain.example" or host.endswith(
        (".example", ".localhost", ".local", ".test", ".invalid")
    ):
        return False
    if host in {"localhost", "host.docker.internal"}:
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        return "." in host


def get_max_active_1688_watch_per_user() -> int:
    return max(
        1,
        _env_int("MAX_ACTIVE_1688_WATCH_PER_USER", DEFAULT_MAX_ACTIVE_1688_WATCH_PER_USER),
    )


def get_watch_1688_reply_interval_seconds(interval_seconds: int | None = None) -> int:
    value = (
        _env_int(WATCH_1688_REPLY_INTERVAL_SECONDS_ENV, DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS)
        if interval_seconds is None
        else int(interval_seconds)
    )
    return max(1, int(value or DEFAULT_WATCH_1688_REPLY_INTERVAL_SECONDS))


def parse_admin_telegram_ids(raw_value: str | None) -> tuple[int, ...]:
    ids: list[int] = []
    for part in (raw_value or "").split(","):
        value = part.strip()
        if not value:
            continue
        try:
            ids.append(int(value))
        except ValueError:
            continue
    return tuple(dict.fromkeys(ids))


def validate_bot_token(token: str | None = None) -> str:
    bot_token = (token if token is not None else settings.bot_token).strip()

    if bot_token in TOKEN_PLACEHOLDERS:
        raise RuntimeError(
            "BOT_TOKEN is missing or still uses the placeholder value. "
            "Create .env.local and set BOT_TOKEN from BotFather."
        )

    return bot_token


settings = get_settings()
BOT_INSTANCE_NAME = settings.bot_instance_name
BOT_TOKEN = settings.bot_token
DATABASE_URL = settings.database_url
REDIS_URL = settings.redis_url
LOCAL_OWNER_LOG_DB_PATH = settings.local_owner_log_db_path
EXPORTS_DIR = settings.exports_dir
PUBLIC_1688_AUTH_BASE_URL = settings.public_1688_auth_base_url
ENV = settings.env
CHINA_SEARCH_PROVIDER = settings.china_search_provider
USE_DIRECT_SCRAPING_FALLBACK = settings.use_direct_scraping_fallback
SERPAPI_API_KEY = settings.serpapi_api_key
API_1688_BASE_URL = settings.api_1688_base_url
API_1688_KEY = settings.api_1688_key
DEFAULT_DAILY_SEARCH_LIMIT = settings.default_daily_search_limit
SEARCH_TIMEOUT_SECONDS = settings.search_timeout_seconds
MAX_RESULTS_PER_PROVIDER = settings.max_results_per_provider
ENVIRONMENT = settings.environment
USD_TO_KZT = settings.usd_to_kzt
CNY_TO_KZT = settings.cny_to_kzt
ENABLE_CLIP_RERANKING = settings.enable_clip_reranking
CLIP_MODEL_NAME = settings.clip_model_name
CLIP_PRETRAINED = settings.clip_pretrained
IMAGE_DOWNLOAD_TIMEOUT_SECONDS = settings.image_download_timeout_seconds
IMAGE_DOWNLOAD_MAX_BYTES = settings.image_download_max_bytes
DEBUG_SEARCH_PIPELINE = settings.debug_search_pipeline
AUTO_SEND_1688_MESSAGES = settings.auto_send_1688_messages
AUTO_SEND_1688_FIRST_CONTACT = settings.auto_send_1688_first_contact
AUTO_1688_SEND_AMBIGUOUS_FOLLOWUP = settings.auto_1688_send_ambiguous_followup
VISIBLE_1688_AUTOMATION = settings.visible_1688_automation
ALLOW_UNVERIFIED_1688_CHAT_SEND = settings.allow_unverified_1688_chat_send
CLOSE_1688_BROWSER_ON_SUCCESS = settings.close_1688_browser_on_success
UC_CHROME_VERSION_MAIN = settings.uc_chrome_version_main
DRY_RUN_1688_CHAT = settings.dry_run_1688_chat
KEEP_1688_BROWSER_OPEN = settings.keep_1688_browser_open
SUPPLIER_1688_REFRESH_DAYS = settings.supplier_1688_refresh_days
MAX_1688_MESSAGES_PER_SUPPLIER_PER_HOUR = settings.max_1688_messages_per_supplier_per_hour
MAX_1688_SUPPLIERS_PER_DAY = settings.max_1688_suppliers_per_day
MIN_1688_SECONDS_BETWEEN_MESSAGES = settings.min_1688_seconds_between_messages
MAX_1688_NEGOTIATION_TURNS = settings.max_1688_negotiation_turns
SUPPLIER_1688_REPLY_WAIT_SECONDS = settings.supplier_1688_reply_wait_seconds
WATCH_1688_REPLY_INTERVAL_SECONDS = settings.watch_1688_reply_interval_seconds
WATCH_1688_VISIBLE_BROWSER = settings.watch_1688_visible_browser
WATCH_1688_CLOSE_BROWSER_AFTER_CHECK = settings.watch_1688_close_browser_after_check
MAX_ACTIVE_1688_WATCH_PER_USER = settings.max_active_1688_watch_per_user
ADMIN_TELEGRAM_IDS = settings.admin_telegram_ids
