from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_CLIENT_PROFILE_PATTERN = re.compile(r"client_(\d+)\Z", re.IGNORECASE)
_COMMERCIAL_PROFILE_ROOT_NAME = "browser_profiles_commercial"
_ROOT_DIR = Path(__file__).resolve().parents[2]


class BrowserProfileConfigurationError(RuntimeError):
    """Raised when a browser profile configuration could mix user identities."""


@dataclass(frozen=True, slots=True)
class BrowserProfileIdentity:
    telegram_user_id: int | None
    user_data_dir: Path
    profile_directory: str
    browser_category: str
    browser_binary: Path | None = None
    commercial: bool = False

    @property
    def effective_profile_dir(self) -> Path:
        return self.user_data_dir / self.profile_directory

    @property
    def safe_diagnostic(self) -> dict[str, str | int | bool | None]:
        return {
            "telegram_user_id": self.telegram_user_id,
            "profile_directory": self.profile_directory,
            "browser_category": self.browser_category,
            "commercial": self.commercial,
        }


def resolve_browser_profile_identity(
    telegram_user_id: int,
    *,
    managed_only: bool = False,
    commercial: bool | None = None,
    environment: Mapping[str, str] | None = None,
) -> BrowserProfileIdentity:
    env = os.environ if environment is None else environment
    normalized_user_id = _normalized_telegram_user_id(telegram_user_id)
    profile_root = _profile_root(env)
    commercial_mode = _is_commercial_profile_root(profile_root, env) if commercial is None else bool(commercial)
    shared_user_data_dir = None if managed_only else _shared_user_data_dir(env)
    managed_user_data_dir = profile_root / f"client_{normalized_user_id}"
    if (
        commercial_mode
        and shared_user_data_dir is not None
        and _normalized_path(shared_user_data_dir) != _normalized_path(managed_user_data_dir)
    ):
        raise BrowserProfileConfigurationError(
            "commercial_1688_shared_profile_override_forbidden"
        )

    user_data_dir = managed_user_data_dir if commercial_mode else shared_user_data_dir or managed_user_data_dir
    return BrowserProfileIdentity(
        telegram_user_id=normalized_user_id,
        user_data_dir=_normalized_path(user_data_dir),
        profile_directory=_profile_directory(env),
        browser_category=_browser_category(env),
        browser_binary=_browser_binary(env),
        commercial=commercial_mode,
    )


def browser_profile_identity_for_user_data_dir(
    user_data_dir: str | Path,
    *,
    telegram_user_id: int | None = None,
    profile_directory: str | None = None,
    commercial: bool | None = None,
    environment: Mapping[str, str] | None = None,
) -> BrowserProfileIdentity:
    env = os.environ if environment is None else environment
    normalized_path = _normalized_path(Path(user_data_dir))
    inferred_user_id = telegram_user_id
    if inferred_user_id is None:
        match = _CLIENT_PROFILE_PATTERN.fullmatch(normalized_path.name)
        inferred_user_id = int(match.group(1)) if match else None
    elif inferred_user_id is not None:
        inferred_user_id = _normalized_telegram_user_id(inferred_user_id)
    commercial_mode = (
        _is_commercial_profile_root(normalized_path.parent, env)
        if commercial is None
        else bool(commercial)
    )
    return BrowserProfileIdentity(
        telegram_user_id=inferred_user_id,
        user_data_dir=normalized_path,
        profile_directory=_validated_profile_directory(
            profile_directory if profile_directory is not None else env.get("SUPPLIER_1688_PROFILE_DIRECTORY", "")
        ),
        browser_category=_browser_category(env),
        browser_binary=_browser_binary(env),
        commercial=commercial_mode,
    )


def is_commercial_browser_profile_identity(identity: BrowserProfileIdentity) -> bool:
    return bool(identity.commercial)


def _profile_root(environment: Mapping[str, str]) -> Path:
    configured = (
        environment.get("SUPPLIER_1688_PROFILE_ROOT")
        or environment.get("NEGOTIATOR_USER_PROFILE_ROOT")
        or ""
    ).strip()
    return _normalized_path(Path(configured)) if configured else _normalized_path(_ROOT_DIR / "browser_profiles")


def _is_commercial_profile_root(profile_root: Path, environment: Mapping[str, str]) -> bool:
    if profile_root.name.casefold() == _COMMERCIAL_PROFILE_ROOT_NAME:
        return True
    explicit = environment.get("SUPPLIER_1688_COMMERCIAL_MULTI_USER")
    if explicit is not None and explicit.strip():
        return _env_bool_value(explicit)
    return False


def _shared_user_data_dir(environment: Mapping[str, str]) -> Path | None:
    configured = environment.get("SUPPLIER_1688_USER_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if _env_bool_value(environment.get("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", "")):
        return (
            Path(environment.get("LOCALAPPDATA", ""))
            / "BraveSoftware"
            / "Brave-Browser"
            / "User Data"
        )
    return None


def _profile_directory(environment: Mapping[str, str]) -> str:
    return _validated_profile_directory(environment.get("SUPPLIER_1688_PROFILE_DIRECTORY", ""))


def _validated_profile_directory(value: str | None) -> str:
    normalized = str(value or "").strip() or "Default"
    if (
        normalized in {".", ".."}
        or len(normalized) > 128
        or any(
            character in normalized
            for character in ('/', '\\', ':', '<', '>', '"', '|', '?', '*', "\x00", "\r", "\n")
        )
    ):
        raise BrowserProfileConfigurationError("invalid_1688_profile_directory")
    return normalized


def _browser_category(environment: Mapping[str, str]) -> str:
    if (
        environment.get("SUPPLIER_1688_BROWSER_EXECUTABLE_PATH", "").strip()
        or environment.get("SUPPLIER_1688_BROWSER_EXECUTABLE", "").strip()
    ):
        return "custom_chromium"
    browser_name = environment.get("SUPPLIER_1688_BROWSER", "chrome").strip().casefold()
    return "brave" if browser_name == "brave" else "chrome"


def _browser_binary(environment: Mapping[str, str]) -> Path | None:
    configured = (
        environment.get("SUPPLIER_1688_BROWSER_EXECUTABLE_PATH")
        or environment.get("SUPPLIER_1688_BROWSER_EXECUTABLE")
        or ""
    ).strip()
    return _normalized_path(Path(configured)) if configured else None


def _normalized_path(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _normalized_telegram_user_id(value: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise BrowserProfileConfigurationError("invalid_telegram_user_id") from exc
    if normalized <= 0:
        raise BrowserProfileConfigurationError("invalid_telegram_user_id")
    return normalized


def _env_bool_value(value: str | None) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}
