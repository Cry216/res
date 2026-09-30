from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import app.services.supplier_chat.session_1688_service as session_module
from app.browser.controller_1688 import BrowserOpenResult
from app.services.supplier_chat.browser_diagnostics_service import (
    BrowserDiagnostics,
    BrowserElementCounts,
)
from app.services.supplier_chat.session_1688_service import (
    Session1688Service,
    classify_1688_status,
    format_1688_status,
    refresh_state,
)
from app.storage.local_owner_log_repo import LocalOwnerLogRepository


class FakeBrowser:
    def __init__(self) -> None:
        self.closed: list[int] = []
        self.saved: list[dict[str, object]] = []

    async def open_home(self, *, telegram_user_id: int):
        return BrowserOpenResult(True, True, True)

    async def close_browser(self, *, telegram_user_id: int):
        self.closed.append(telegram_user_id)
        return True

    async def save_session_state(self, *, telegram_user_id: int, trigger: str):
        self.saved.append({"telegram_user_id": telegram_user_id, "trigger": trigger})
        return True


class FakeDiagnosticsService:
    async def run_status_check(self, *, telegram_user_id: int):
        return BrowserDiagnostics(
            requested_url="https://www.1688.com/",
            current_url="https://www.1688.com/",
            title="1688",
            page_type="home",
            counts=BrowserElementCounts(iframes=1, inputs=2, textareas=3, buttons=4, contenteditable=5, possible_messages=6),
            visible_text_sample=["1688 home"],
            looks_like_home=True,
            browser_opened=True,
            page_loaded=True,
        )


def test_profile_path_is_per_telegram_user(monkeypatch) -> None:
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_USE_EXISTING_BRAVE_PROFILE", raising=False)
    monkeypatch.delenv("SUPPLIER_1688_PROFILE_ROOT", raising=False)
    assert str(session_module.browser_profile_dir(123)).endswith("browser_profiles\\client_123") or str(
        session_module.browser_profile_dir(123)
    ).endswith("browser_profiles/client_123")


def test_close_does_not_delete_profile_and_disconnect_deletes(monkeypatch, tmp_path) -> None:
    async def run() -> None:
        profile_dir = tmp_path / "client_42"
        profile_dir.mkdir()
        (profile_dir / "Preferences").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(session_module, "browser_profile_dir", lambda telegram_user_id: profile_dir)

        repo = LocalOwnerLogRepository(db_path=tmp_path / "logs.db", exports_dir=tmp_path / "exports")
        browser = FakeBrowser()
        service = Session1688Service(
            browser_controller=browser,
            diagnostics_service=FakeDiagnosticsService(),
            repo=repo,
        )

        close_result = await service.close(42)
        assert close_result.success is True
        assert profile_dir.exists()

        disconnect_result = await service.disconnect(42)
        assert disconnect_result.success is True
        assert not profile_dir.exists()

    asyncio.run(run())


def test_refresh_recommendation_after_configured_days(monkeypatch) -> None:
    monkeypatch.setattr(session_module, "settings", SimpleNamespace(supplier_1688_refresh_days=30))
    connected_at = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(timespec="seconds")

    days_since, days_until, notice = refresh_state({"connected_at": connected_at})

    assert days_since >= 30
    assert days_until <= 0
    assert notice == "Рекомендуется проверить/обновить сессию 1688."


def test_status_saves_storage_state_snapshot(tmp_path) -> None:
    async def run() -> None:
        repo = LocalOwnerLogRepository(db_path=tmp_path / "logs.db", exports_dir=tmp_path / "exports")
        browser = FakeBrowser()
        service = Session1688Service(
            browser_controller=browser,
            diagnostics_service=FakeDiagnosticsService(),
            repo=repo,
        )

        report = await service.status(42)

        assert report.status == "likely_logged_in"
        assert browser.saved == [{"telegram_user_id": 42, "trigger": "status_likely_logged_in"}]
        assert "storage_state_saved=True" in (report.metadata.get("status_reason") or "")

    asyncio.run(run())


def test_captcha_checkpoint_classification() -> None:
    diagnostics = BrowserDiagnostics(
        requested_url="https://www.1688.com/",
        page_type="captcha_or_checkpoint",
        looks_like_captcha=True,
        browser_opened=True,
        page_loaded=True,
    )

    assert classify_1688_status(diagnostics) == "captcha_or_checkpoint"


def test_status_formatting_does_not_include_secrets() -> None:
    diagnostics = BrowserDiagnostics(
        requested_url="https://www.1688.com/?token=abcdefghijklmnopqrstuvwxyz123456",
        current_url="https://www.1688.com/?token=abcdefghijklmnopqrstuvwxyz123456",
        title="session abcdefghijklmnopqrstuvwxyz123456",
        page_type="home",
        visible_text_sample=["Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456"],
        looks_like_home=True,
        browser_opened=True,
        page_loaded=True,
    )
    report = session_module.SessionStatusReport(
        status="likely_logged_in",
        diagnostics=diagnostics,
        metadata={
            "connected_at": "2026-05-01T00:00:00+00:00",
            "last_status_check_at": "2026-05-17T00:00:00+00:00",
            "refresh_recommended_at": "2026-05-31T00:00:00+00:00",
        },
        days_since_connect=16,
        days_until_refresh=14,
        refresh_notice=None,
        next_action="ok",
    )

    text = format_1688_status(report)

    assert "abcdefghijklmnopqrstuvwxyz123456" not in text
    assert "Bearer abc" not in text
    assert "localStorage" not in text
