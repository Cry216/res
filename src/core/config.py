from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from os import getenv
from pathlib import Path

from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parents[2]
LOCAL_ENV_FILE = ROOT_DIR / ".env.local"
ENV_FILE = ROOT_DIR / ".env"


@dataclass(frozen=True, slots=True)
class NegotiatorSettings:
    bot_token: str
    redis_url: str
    taskiq_broker: str
    taskiq_queue_name: str
    max_playwright_contexts: int
    playwright_slot_ttl_seconds: int
    playwright_slot_acquire_timeout_seconds: int
    negotiation_task_timeout_seconds: int
    user_profile_root: Path
    browser_headless: bool
    max_negotiation_turns: int
    supplier_reply_timeout_seconds: int
    typing_delay_min_ms: int
    typing_delay_max_ms: int
    think_delay_min_seconds: float
    think_delay_max_seconds: float
    llm_provider: str
    openai_api_key: str
    openai_model: str
    gemini_api_key: str
    gemini_model: str
    summary_language: str
    admin_telegram_ids: tuple[int, ...]
    sourcing_1688_image_search_url: str
    sourcing_image_download_max_bytes: int
    sourcing_browser_timeout_seconds: int
    usd_to_kzt: float
    cny_to_kzt: float
    usd_to_rub: float
    cny_to_rub: float
    default_cargo_usd_per_kg: float
    default_cargo_usd_per_m3: float
    default_local_delivery_buffer_kzt: float
    default_local_delivery_buffer_rub: float
    thermal_label_dpi: int
    okta_cargo_api_base_url: str
    okta_cargo_api_token: str
    okta_cargo_manifest_path: str
    okta_cargo_webhook_secret: str
    okta_cargo_timeout_seconds: float


def _load_environment() -> None:
    if LOCAL_ENV_FILE.exists():
        load_dotenv(LOCAL_ENV_FILE, override=True)
    if ENV_FILE.exists():
        load_dotenv(ENV_FILE, override=False)


@lru_cache(maxsize=1)
def get_negotiator_settings() -> NegotiatorSettings:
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

    openai_api_key = getenv("OPENAI_API_KEY", "").strip()
    gemini_api_key = getenv("GEMINI_API_KEY", "").strip()
    configured_provider = getenv("NEGOTIATOR_LLM_PROVIDER", "").strip().lower()
    llm_provider = configured_provider or (
        "openai" if openai_api_key else "gemini" if gemini_api_key else "fallback"
    )

    profile_root = Path(
        getenv("NEGOTIATOR_USER_PROFILE_ROOT", str(ROOT_DIR / "user_profiles")).strip()
    )

    return NegotiatorSettings(
        bot_token=(getenv("BOT_TOKEN") or getenv("TELEGRAM_BOT_TOKEN", "")).strip(),
        redis_url=redis_url,
        taskiq_broker=getenv("TASKIQ_BROKER", "redis").strip().lower(),
        taskiq_queue_name=getenv("TASKIQ_QUEUE_NAME", "supplier-negotiations").strip(),
        max_playwright_contexts=_env_int("MAX_PLAYWRIGHT_CONTEXTS", 2, minimum=1),
        playwright_slot_ttl_seconds=_env_int("PLAYWRIGHT_SLOT_TTL_SECONDS", 900, minimum=30),
        playwright_slot_acquire_timeout_seconds=_env_int(
            "PLAYWRIGHT_SLOT_ACQUIRE_TIMEOUT_SECONDS",
            120,
            minimum=1,
        ),
        negotiation_task_timeout_seconds=_env_int(
            "NEGOTIATION_TASK_TIMEOUT_SECONDS",
            600,
            minimum=60,
        ),
        user_profile_root=profile_root,
        browser_headless=_env_bool("NEGOTIATOR_BROWSER_HEADLESS", False),
        max_negotiation_turns=_env_int("MAX_NEGOTIATION_TURNS", 5, minimum=1),
        supplier_reply_timeout_seconds=_env_int("SUPPLIER_REPLY_TIMEOUT_SECONDS", 90, minimum=10),
        typing_delay_min_ms=_env_int("TYPING_DELAY_MIN_MS", 75, minimum=0),
        typing_delay_max_ms=_env_int("TYPING_DELAY_MAX_MS", 130, minimum=0),
        think_delay_min_seconds=_env_float("THINK_DELAY_MIN_SECONDS", 5.0, minimum=0.0),
        think_delay_max_seconds=_env_float("THINK_DELAY_MAX_SECONDS", 15.0, minimum=0.0),
        llm_provider=llm_provider,
        openai_api_key=openai_api_key,
        openai_model=getenv("OPENAI_NEGOTIATOR_MODEL", "gpt-4o-mini").strip(),
        gemini_api_key=gemini_api_key,
        gemini_model=getenv("GEMINI_NEGOTIATOR_MODEL", "gemini-1.5-flash").strip(),
        summary_language=getenv("NEGOTIATION_SUMMARY_LANGUAGE", "English").strip(),
        admin_telegram_ids=_parse_admin_ids(getenv("ADMIN_TELEGRAM_IDS", "")),
        sourcing_1688_image_search_url=getenv(
            "SOURCING_1688_IMAGE_SEARCH_URL",
            "https://s.1688.com/youyuan/index.htm?tab=imageSearch",
        ).strip(),
        sourcing_image_download_max_bytes=_env_int(
            "SOURCING_IMAGE_DOWNLOAD_MAX_BYTES",
            7_000_000,
            minimum=100_000,
        ),
        sourcing_browser_timeout_seconds=_env_int(
            "SOURCING_BROWSER_TIMEOUT_SECONDS",
            55,
            minimum=10,
        ),
        usd_to_kzt=_env_float("USD_TO_KZT", 500.0, minimum=1.0),
        cny_to_kzt=_env_float("CNY_TO_KZT", 70.0, minimum=1.0),
        usd_to_rub=_env_float("USD_TO_RUB", 90.0, minimum=1.0),
        cny_to_rub=_env_float("CNY_TO_RUB", 12.5, minimum=1.0),
        default_cargo_usd_per_kg=_env_float("DEFAULT_CARGO_USD_PER_KG", 4.5, minimum=0.0),
        default_cargo_usd_per_m3=_env_float("DEFAULT_CARGO_USD_PER_M3", 450.0, minimum=0.0),
        default_local_delivery_buffer_kzt=_env_float(
            "DEFAULT_LOCAL_DELIVERY_BUFFER_KZT",
            1_500.0,
            minimum=0.0,
        ),
        default_local_delivery_buffer_rub=_env_float(
            "DEFAULT_LOCAL_DELIVERY_BUFFER_RUB",
            300.0,
            minimum=0.0,
        ),
        thermal_label_dpi=_env_int("THERMAL_LABEL_DPI", 203, minimum=150),
        okta_cargo_api_base_url=getenv("OKTA_CARGO_API_BASE_URL", "").strip().rstrip("/"),
        okta_cargo_api_token=getenv("OKTA_CARGO_API_TOKEN", "").strip(),
        okta_cargo_manifest_path=getenv(
            "OKTA_CARGO_MANIFEST_PATH",
            "/api/cargo/manifests",
        ).strip(),
        okta_cargo_webhook_secret=getenv("OKTA_CARGO_WEBHOOK_SECRET", "").strip(),
        okta_cargo_timeout_seconds=_env_float(
            "OKTA_CARGO_TIMEOUT_SECONDS",
            12.0,
            minimum=1.0,
        ),
    )


def _env_bool(name: str, default: bool) -> bool:
    raw = getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    try:
        value = int(getenv(name, str(default)).strip())
    except ValueError:
        value = default
    if minimum is not None:
        return max(minimum, value)
    return value


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    try:
        value = float(getenv(name, str(default)).strip())
    except ValueError:
        value = default
    if minimum is not None:
        return max(minimum, value)
    return value


def _parse_admin_ids(raw_value: str | None) -> tuple[int, ...]:
    values: list[int] = []
    for part in (raw_value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(int(part))
        except ValueError:
            continue
    return tuple(dict.fromkeys(values))


settings = get_negotiator_settings()
