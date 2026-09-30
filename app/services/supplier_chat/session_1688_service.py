from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.browser.browser_session import browser_error_message, browser_profile_dir
from app.browser.controller_1688 import BrowserOpenResult, Controller1688
from app.core.config import settings
from app.services.supplier_chat.browser_diagnostics_service import (
    BrowserDiagnostics,
    SupplierBrowserDiagnosticsService,
)
from app.services.security.sanitizer import sanitize_text
from app.storage.local_owner_log_repo import LocalOwnerLogRepository, local_owner_log_repo


@dataclass(frozen=True, slots=True)
class SessionOperationResult:
    success: bool
    message: str
    error: str | None = None
    profile_path: Path | None = None


@dataclass(frozen=True, slots=True)
class SessionStatusReport:
    status: str
    diagnostics: BrowserDiagnostics
    metadata: dict[str, Any]
    days_since_connect: int | None
    days_until_refresh: int | None
    refresh_notice: str | None
    next_action: str


class Session1688Service:
    def __init__(
        self,
        *,
        browser_controller: Controller1688 | None = None,
        diagnostics_service: SupplierBrowserDiagnosticsService | None = None,
        repo: LocalOwnerLogRepository | None = None,
    ) -> None:
        self._browser = browser_controller or Controller1688()
        self._diagnostics = diagnostics_service or SupplierBrowserDiagnosticsService(
            browser_controller=self._browser,
            manual_action_wait_seconds=0,
        )
        self._repo = repo or local_owner_log_repo

    async def connect(self, telegram_user_id: int) -> SessionOperationResult:
        result = await self._browser.open_home(telegram_user_id=telegram_user_id)
        if not result.success:
            return self._browser_error_result(result)

        await self._upsert_metadata(telegram_user_id, last_status="opened", status_reason="browser_opened")
        return SessionOperationResult(
            success=True,
            message=(
                "Браузер 1688 открыт. Войдите в аккаунт вручную, если 1688 просит вход или проверку. "
                "После входа отправьте /supplier_1688_status. Cookies сохранятся в локальном профиле "
                "на этом компьютере, поэтому повторный вход обычно не нужен."
            ),
            profile_path=browser_profile_dir(telegram_user_id),
        )

    async def refresh(self, telegram_user_id: int) -> SessionOperationResult:
        result = await self._browser.open_home(telegram_user_id=telegram_user_id)
        if not result.success:
            return self._browser_error_result(result)

        await self._upsert_metadata(telegram_user_id, last_status="refresh_opened", status_reason="manual_refresh")
        return SessionOperationResult(
            success=True,
            message=(
                "Проверьте, что 1688 не просит вход или капчу. Если просит — пройдите вручную. "
                "Затем отправьте /supplier_1688_status."
            ),
            profile_path=browser_profile_dir(telegram_user_id),
        )

    async def status(self, telegram_user_id: int) -> SessionStatusReport:
        diagnostics = await self._diagnostics.run_status_check(telegram_user_id=telegram_user_id)
        status = classify_1688_status(diagnostics)
        next_action = next_action_for_status(status)
        storage_state_saved = await self._save_browser_state_if_supported(
            telegram_user_id,
            trigger=f"status_{status}",
        )
        metadata = await self._upsert_metadata(
            telegram_user_id,
            last_status=status,
            last_status_check_at=_utc_now(),
            status_reason=diagnostics.page_type if not diagnostics.error else diagnostics.error,
            storage_state_saved=storage_state_saved,
        )
        days_since, days_until, refresh_notice = refresh_state(metadata)

        return SessionStatusReport(
            status=status,
            diagnostics=diagnostics,
            metadata=metadata,
            days_since_connect=days_since,
            days_until_refresh=days_until,
            refresh_notice=refresh_notice,
            next_action=next_action,
        )

    async def close(self, telegram_user_id: int) -> SessionOperationResult:
        await self._save_browser_state_if_supported(telegram_user_id, trigger="manual_close")
        await self._browser.close_browser(telegram_user_id=telegram_user_id)
        await self._upsert_metadata(telegram_user_id, last_status="browser_closed", status_reason="closed_by_command")
        return SessionOperationResult(
            success=True,
            message="Браузер закрыт. Локальная сессия сохранена.",
            profile_path=browser_profile_dir(telegram_user_id),
        )

    async def disconnect(self, telegram_user_id: int) -> SessionOperationResult:
        profile_dir = browser_profile_dir(telegram_user_id)
        await self._browser.close_browser(telegram_user_id=telegram_user_id)
        try:
            if profile_dir.exists():
                await asyncio.to_thread(shutil.rmtree, profile_dir)
            await asyncio.to_thread(self._repo.delete_1688_session, telegram_user_id)
        except Exception as exc:
            return SessionOperationResult(
                success=False,
                message=f"Не удалось удалить локальную сессию 1688: {exc.__class__.__name__}",
                error=exc.__class__.__name__,
                profile_path=profile_dir,
            )
        return SessionOperationResult(
            success=True,
            message="Локальная сессия 1688 удалена. Нужно будет войти заново.",
            profile_path=profile_dir,
        )

    async def _upsert_metadata(
        self,
        telegram_user_id: int,
        *,
        last_status: str | None,
        status_reason: str | None,
        last_status_check_at: str | None = None,
        storage_state_saved: bool | None = None,
    ) -> dict[str, Any]:
        existing = await asyncio.to_thread(self._repo.get_1688_session, telegram_user_id)
        connected_at = (existing or {}).get("connected_at") or _utc_now()
        refresh_recommended_at = _refresh_recommended_at(connected_at)
        return await asyncio.to_thread(
            self._repo.upsert_1688_session,
            telegram_user_id=telegram_user_id,
            profile_path=str(browser_profile_dir(telegram_user_id)),
            connected_at=connected_at,
            last_status_check_at=last_status_check_at,
            last_status=last_status,
            refresh_recommended_at=refresh_recommended_at,
            status_reason=(
                f"{status_reason}; storage_state_saved={storage_state_saved}"
                if storage_state_saved is not None
                else status_reason
            ),
        )

    def _browser_error_result(self, result: BrowserOpenResult) -> SessionOperationResult:
        return SessionOperationResult(
            success=False,
            message=browser_error_message(result.error or "browser_error"),
            error=result.error,
        )

    async def _save_browser_state_if_supported(self, telegram_user_id: int, *, trigger: str) -> bool:
        save_session_state = getattr(self._browser, "save_session_state", None)
        if not callable(save_session_state):
            return False
        try:
            return bool(await save_session_state(telegram_user_id=telegram_user_id, trigger=trigger))
        except Exception:
            return False


def classify_1688_status(diagnostics: BrowserDiagnostics) -> str:
    if diagnostics.error:
        return "expired_or_unknown"
    if diagnostics.looks_like_captcha or diagnostics.page_type == "captcha_or_checkpoint":
        return "captcha_or_checkpoint"
    if diagnostics.looks_like_login_or_checkpoint or diagnostics.page_type == "login_required":
        return "login_required"
    if diagnostics.page_type == "chat":
        return "chat_page"
    if diagnostics.page_type == "product":
        return "product_page"
    if diagnostics.page_type in {"home", "search"}:
        return "likely_logged_in"
    if diagnostics.page_loaded and diagnostics.current_url:
        return "unknown"
    return "expired_or_unknown"


def next_action_for_status(status: str) -> str:
    if status == "captcha_or_checkpoint":
        return "Пройдите проверку вручную в открытом браузере. После этого отправьте /supplier_1688_status."
    if status == "login_required":
        return "Войдите в аккаунт 1688 вручную в открытом браузере. После входа отправьте /supplier_1688_status."
    if status in {"product_page", "chat_page", "likely_logged_in"}:
        return "Можно готовить сообщение поставщику через /supplier_prepare_message."
    if status == "expired_or_unknown":
        return "Откройте /supplier_1688_refresh и вручную проверьте вход или проверку 1688."
    return "Оставьте браузер открытым и проверьте страницу вручную."


def refresh_state(metadata: dict[str, Any]) -> tuple[int | None, int | None, str | None]:
    connected_at = _parse_datetime(metadata.get("connected_at"))
    if not connected_at:
        return None, None, None

    now = datetime.now(timezone.utc)
    days_since = max(0, (now - connected_at).days)
    days_until = settings.supplier_1688_refresh_days - days_since
    if days_since >= settings.supplier_1688_refresh_days:
        return days_since, days_until, "Рекомендуется проверить/обновить сессию 1688."
    if days_until <= 5:
        return days_since, days_until, "Скоро рекомендуется проверить сессию 1688."
    return days_since, days_until, None


def format_1688_status(report: SessionStatusReport) -> str:
    diagnostics = report.diagnostics
    if diagnostics.error:
        return browser_error_message(diagnostics.error)

    counts = diagnostics.counts
    sample = "\n".join(f"- {sanitize_text(line, max_length=120)}" for line in diagnostics.visible_text_sample)
    if not sample:
        sample = "- safe visible text sample not found"

    header = ""
    if report.status == "captcha_or_checkpoint":
        header = (
            "1688 показал страницу проверки. Пройдите проверку вручную в открытом браузере. "
            "После этого отправьте /supplier_1688_status.\n\n"
        )

    metadata = report.metadata
    refresh_line = f"\n{report.refresh_notice}" if report.refresh_notice else ""
    return (
        f"{header}"
        "Статус 1688 сессии\n\n"
        f"current URL: {sanitize_text(diagnostics.current_url or diagnostics.requested_url or 'unknown', max_length=1000)}\n"
        f"page title: {sanitize_text(diagnostics.title or 'unknown', max_length=200)}\n"
        f"page type: {diagnostics.page_type}\n\n"
        "signals:\n"
        f"- login/checkpoint: {_yes_no(diagnostics.looks_like_login_or_checkpoint)}\n"
        f"- captcha/checkpoint: {_yes_no(diagnostics.looks_like_captcha)}\n"
        f"- product: {_yes_no(diagnostics.looks_like_product)}\n"
        f"- chat: {_yes_no(diagnostics.looks_like_chat)}\n\n"
        "safe diagnostics:\n"
        f"- iframe count: {counts.iframes}\n"
        f"- input count: {counts.inputs}\n"
        f"- textarea count: {counts.textareas}\n"
        f"- button count: {counts.buttons}\n"
        f"- contenteditable count: {counts.contenteditable}\n"
        f"- possible message elements count: {counts.possible_messages}\n\n"
        "visible text sample:\n"
        f"{sample}\n\n"
        "session metadata:\n"
        f"- profile_path: {sanitize_text(metadata.get('profile_path') or 'unknown', max_length=1000)}\n"
        f"- connected_at: {metadata.get('connected_at') or 'unknown'}\n"
        f"- last_status_check_at: {metadata.get('last_status_check_at') or 'unknown'}\n"
        f"- days_since_connect: {report.days_since_connect if report.days_since_connect is not None else 'unknown'}\n"
        f"- refresh_recommended_at: {metadata.get('refresh_recommended_at') or 'unknown'}\n"
        f"- current status: {report.status}\n"
        f"- status reason: {metadata.get('status_reason') or 'unknown'}\n"
        f"- next suggested action: {report.next_action}"
        f"{refresh_line}"
    )


def _refresh_recommended_at(connected_at: str) -> str:
    connected = _parse_datetime(connected_at) or datetime.now(timezone.utc)
    return (connected + timedelta(days=settings.supplier_1688_refresh_days)).isoformat(timespec="seconds")


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


session_1688_service = Session1688Service()
