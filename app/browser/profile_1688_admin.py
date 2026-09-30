from __future__ import annotations

from dataclasses import dataclass
from os import getenv
from pathlib import Path

from app.browser import hello_1688 as hello_module
from app.browser.browser_session import browser_profile_root


@dataclass(frozen=True, slots=True)
class BrowserProfileAdminStatus:
    profile_root: str
    profile_dir: str
    profile_dir_exists: bool
    lock_files: tuple[str, ...]
    matching_process_count: int
    matching_process_ids: tuple[int, ...]
    bot_would_consider_busy: bool


@dataclass(frozen=True, slots=True)
class BrowserProfileCleanupResult:
    profile_root: str
    profile_dir: str
    matched_process_count: int
    killed_process_ids: tuple[int, ...]
    lock_files_removed: tuple[str, ...]
    errors: tuple[str, ...]
    final_busy: bool


@dataclass(frozen=True, slots=True)
class StaleChromeSingletonCleanupResult:
    removed_count: int
    failure_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.failure_reason is None


_STALE_CHROME_SINGLETON_FILE_NAMES = (
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
)


def get_browser_profile_status_1688(telegram_user_id: int) -> BrowserProfileAdminStatus:
    profile_root, profile_dir = _commercial_profile_paths(telegram_user_id)
    lock_files = hello_module._profile_lock_files(profile_dir, _profile_directory())
    matching_processes = hello_module._browser_profile_processes(profile_dir)
    return BrowserProfileAdminStatus(
        profile_root=str(profile_root),
        profile_dir=str(profile_dir),
        profile_dir_exists=profile_dir.exists(),
        lock_files=lock_files,
        matching_process_count=len(matching_processes),
        matching_process_ids=tuple(process.process_id for process in matching_processes),
        bot_would_consider_busy=bool(lock_files) or bool(matching_processes),
    )


def cleanup_stale_chrome_singleton_artifacts(
    profile_dir: Path,
    *,
    profile_directory: str = "",
) -> StaleChromeSingletonCleanupResult:
    """Remove only stale Chrome Singleton artifacts; never inspect or kill processes."""
    try:
        root = Path(profile_dir).expanduser().resolve(strict=False)
        directories = [root]
        if profile_directory:
            nested = (root / profile_directory).resolve(strict=False)
            if not nested.is_relative_to(root):
                return StaleChromeSingletonCleanupResult(0, "profile_path_invalid")
            directories.append(nested)
    except (OSError, TypeError, ValueError):
        return StaleChromeSingletonCleanupResult(0, "profile_path_invalid")

    removed_count = 0
    for directory in directories:
        for name in _STALE_CHROME_SINGLETON_FILE_NAMES:
            candidate = directory / name
            try:
                present = candidate.exists() or candidate.is_symlink()
            except OSError:
                return StaleChromeSingletonCleanupResult(
                    removed_count,
                    "singleton_artifact_check_failed",
                )
            if not present:
                continue
            try:
                candidate.unlink()
            except OSError:
                return StaleChromeSingletonCleanupResult(
                    removed_count,
                    "singleton_artifact_unlink_failed",
                )
            try:
                still_present = candidate.exists() or candidate.is_symlink()
            except OSError:
                return StaleChromeSingletonCleanupResult(
                    removed_count,
                    "singleton_artifact_check_failed",
                )
            if still_present:
                return StaleChromeSingletonCleanupResult(
                    removed_count,
                    "singleton_artifact_unlink_failed",
                )
            removed_count += 1
    return StaleChromeSingletonCleanupResult(removed_count)


def cleanup_browser_profile_1688(telegram_user_id: int) -> BrowserProfileCleanupResult:
    profile_root, profile_dir = _commercial_profile_paths(telegram_user_id)
    errors: list[str] = []
    removed_lock_files: list[str] = []

    matching_processes = hello_module._browser_profile_processes(profile_dir)
    matched_process_count = len(matching_processes)
    reported_killed_ids = hello_module._terminate_browser_profile_processes(matching_processes)
    _clear_process_command_line_cache()

    remaining_processes = hello_module._browser_profile_processes(profile_dir)
    remaining_ids = {process.process_id for process in remaining_processes}
    killed_process_ids = tuple(
        process_id for process_id in reported_killed_ids if process_id not in remaining_ids
    )
    if remaining_processes:
        errors.append(
            "matching profile processes still running: "
            + ", ".join(str(process.process_id) for process in remaining_processes)
        )
    else:
        for lock_file in hello_module._profile_lock_files(profile_dir, _profile_directory()):
            lock_path = Path(lock_file)
            try:
                lock_path.unlink(missing_ok=True)
                if not lock_path.exists() and not lock_path.is_symlink():
                    removed_lock_files.append(str(lock_path))
            except OSError as exc:
                errors.append(f"could not remove {lock_path}: {type(exc).__name__}: {exc}")

    _clear_process_command_line_cache()
    final_lock_files = hello_module._profile_lock_files(profile_dir, _profile_directory())
    final_processes = hello_module._browser_profile_processes(profile_dir)
    return BrowserProfileCleanupResult(
        profile_root=str(profile_root),
        profile_dir=str(profile_dir),
        matched_process_count=matched_process_count,
        killed_process_ids=killed_process_ids,
        lock_files_removed=tuple(removed_lock_files),
        errors=tuple(errors),
        final_busy=bool(final_lock_files) or bool(final_processes),
    )


def _commercial_profile_paths(telegram_user_id: int) -> tuple[Path, Path]:
    normalized_user_id = int(telegram_user_id)
    if normalized_user_id <= 0:
        raise ValueError("telegram_user_id must be positive")

    root = browser_profile_root().expanduser().resolve(strict=False)
    profile_dir = (root / f"client_{normalized_user_id}").resolve(strict=False)
    if profile_dir.parent != root or profile_dir.name != f"client_{normalized_user_id}":
        raise ValueError("commercial browser profile path is outside the configured profile root")
    return root, profile_dir


def _profile_directory() -> str:
    return getenv("SUPPLIER_1688_PROFILE_DIRECTORY", "").strip()


def _clear_process_command_line_cache() -> None:
    try:
        delattr(hello_module._browser_process_command_lines, "_cache")
    except AttributeError:
        pass
