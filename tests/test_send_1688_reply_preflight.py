from __future__ import annotations

import asyncio
import hashlib
import inspect
from types import SimpleNamespace

import pytest

import app.browser.hello_1688 as hello_module
import app.services.send_1688_reply_service as send_service_module
from app.browser.hello_1688 import (
    BrowserStartupCleanupResult,
    ChatReadinessResult,
    ElementCandidate,
    Saved1688ChatPreflightResult,
    SavedChatOpenState,
    UcStartupResult,
)
from app.db.models import User1688AuthStatus
from app.services.send_1688_reply_service import Send1688ReplyPreflightResult, Send1688ReplyService


def _run(coroutine):
    return asyncio.run(coroutine)


class _Lease:
    def __init__(self, *, acquired: bool = True) -> None:
        self.acquired = acquired
        self.released = False

    def release(self) -> None:
        self.released = True


class _ReadOnlyPreflightSender:
    def __init__(self, result: object) -> None:
        self.result = result
        self.preflight_calls: list[dict[str, object]] = []

    async def preflight_saved_chat(self, **kwargs):
        self.preflight_calls.append(kwargs)
        return self.result

    async def send_message(self, **_kwargs):
        raise AssertionError("preflight must not invoke the sender")


def _task_and_pending(*, task_id: int = 41, user_id: int = 41):
    text = "synthetic pending reply"
    draft_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    task = SimpleNamespace(
        task_id=task_id,
        telegram_user_id=user_id,
        supplier_chat_url="https://air.1688.com/def_cbu_web_im.htm?offerId=41",
        product_url="https://detail.1688.com/offer/41.html",
        pending_draft_revision=3,
        pending_draft_hash=draft_hash,
    )
    pending = {
        "suggested_reply_text": text,
        "draft_revision": 3,
        "draft_hash": draft_hash,
        "draft_kind": "reply",
        "sent": False,
    }
    return task, pending


def test_sync_saved_chat_preflight_reuses_delayed_history_readiness_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Driver:
        def __init__(self) -> None:
            self.visited_urls: list[str] = []

        def get(self, url: str) -> None:
            self.visited_urls.append(url)

    driver = Driver()
    cleanup_contexts: list[str] = []
    dangerous_calls: list[str] = []
    readiness_calls: list[str] = []
    scan_calls: list[str] = []

    monkeypatch.setattr(hello_module, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello_module,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: UcStartupResult(driver=driver),
    )
    monkeypatch.setattr(hello_module, "_set_driver_implicit_wait", lambda *_args: None)
    monkeypatch.setattr(hello_module, "_set_driver_page_load_timeout", lambda *_args: None)
    monkeypatch.setattr(
        hello_module,
        "_wait_for_saved_1688_chat_open",
        lambda *_args, **_kwargs: SavedChatOpenState(
            strict_chat_url_valid=True,
            chat_iframe_found=True,
            chat_ui_ready=True,
        ),
    )
    monkeypatch.setattr(hello_module, "_read_only_login_ui_detected", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(hello_module, "_visible_1688_challenge_category", lambda *_args, **_kwargs: None)
    readiness_states = iter(
        (
            ChatReadinessResult(False, reason="loading", loading_visible=True),
            ChatReadinessResult(False, reason="chat_not_ready"),
        )
    )

    def readiness(*_args, **_kwargs):
        readiness_calls.append("readiness")
        return next(readiness_states)

    def scan(*_args, **_kwargs):
        scan_calls.append("scan")
        if len(scan_calls) == 1:
            return [], [], {}
        return [SimpleNamespace()], [], {"supplier": 1}

    monkeypatch.setattr(hello_module, "_read_only_chat_conversation_readiness_state", readiness)
    monkeypatch.setattr(hello_module, "_scan_saved_1688_chat_messages", scan)
    monkeypatch.setattr(hello_module.time, "sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        hello_module,
        "_read_only_1688_chat_composer_present",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        hello_module,
        "_find_visible_1688_chat_input",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("preflight must not use the interactive composer finder")),
    )

    def cleanup(*_args, **kwargs):
        cleanup_contexts.append(kwargs["cleanup_context"])
        return BrowserStartupCleanupResult(attempted=True, matching_profile_processes=("pre_cleanup",))

    monkeypatch.setattr(hello_module, "_cleanup_1688_browser_lifecycle", cleanup)
    monkeypatch.setattr(hello_module, "_browser_profile_processes", lambda *_args, **_kwargs: ())
    for name in (
        "dismiss_known_1688_ai_inquiry_onboarding_if_present",
        "_wait_for_chat_ready_before_insert",
        "_focus_composer_for_real_input",
        "_clear_focused_composer_with_keys",
        "_insert_and_verify_message_candidate",
        "_click_send_button_with_fallbacks",
    ):
        monkeypatch.setattr(
            hello_module,
            name,
            lambda *_args, _name=name, **_kwargs: dangerous_calls.append(_name),
        )

    result = hello_module._sync_preflight_saved_1688_chat_with_uc(
        "https://air.1688.com/def_cbu_web_im.htm?offerId=41",
        "synthetic-profile",
        "41",
    )

    assert result.success is True
    assert result.final_result == "ready"
    assert result.strict_chat_valid is True
    assert result.conversation_readable is True
    assert result.composer_present is True
    assert result.cleanup_succeeded is True
    assert driver.visited_urls
    assert cleanup_contexts == ["preflight_1688_reply"]
    assert readiness_calls == ["readiness", "readiness"]
    assert scan_calls == ["scan", "scan"]
    assert dangerous_calls == []


@pytest.mark.parametrize(
    ("login", "challenge", "expected"),
    (
        (True, None, "login_required"),
        (False, "security_challenge", "security_challenge"),
    ),
)
def test_sync_saved_chat_preflight_fails_closed_for_login_or_security(
    monkeypatch: pytest.MonkeyPatch,
    login: bool,
    challenge: str | None,
    expected: str,
) -> None:
    driver = SimpleNamespace(get=lambda _url: None)
    monkeypatch.setattr(hello_module, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello_module,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: UcStartupResult(driver=driver),
    )
    monkeypatch.setattr(hello_module, "_set_driver_implicit_wait", lambda *_args: None)
    monkeypatch.setattr(hello_module, "_set_driver_page_load_timeout", lambda *_args: None)
    monkeypatch.setattr(
        hello_module,
        "_wait_for_saved_1688_chat_open",
        lambda *_args, **_kwargs: SavedChatOpenState(
            strict_chat_url_valid=True,
            chat_iframe_found=True,
        ),
    )
    monkeypatch.setattr(hello_module, "_read_only_login_ui_detected", lambda *_args, **_kwargs: login)
    monkeypatch.setattr(hello_module, "_visible_1688_challenge_category", lambda *_args, **_kwargs: challenge)
    monkeypatch.setattr(
        hello_module,
        "_cleanup_1688_browser_lifecycle",
        lambda *_args, **_kwargs: BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(hello_module, "_browser_profile_processes", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(
        hello_module,
        "_find_visible_1688_chat_input",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("composer inspection must not run")),
    )

    result = hello_module._sync_preflight_saved_1688_chat_with_uc("https://air.1688.com/chat?offerId=41", "p", "41")

    assert result.success is False
    assert result.final_result == expected
    assert result.cleanup_succeeded is True


def test_sync_saved_chat_preflight_rejects_missing_pure_composer_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = SimpleNamespace(get=lambda _url: None)
    monkeypatch.setattr(hello_module, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello_module,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: UcStartupResult(driver=driver),
    )
    monkeypatch.setattr(hello_module, "_set_driver_implicit_wait", lambda *_args: None)
    monkeypatch.setattr(hello_module, "_set_driver_page_load_timeout", lambda *_args: None)
    monkeypatch.setattr(
        hello_module,
        "_wait_for_saved_1688_chat_open",
        lambda *_args, **_kwargs: SavedChatOpenState(strict_chat_url_valid=True, chat_iframe_found=True),
    )
    monkeypatch.setattr(hello_module, "_read_only_login_ui_detected", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(hello_module, "_visible_1688_challenge_category", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        hello_module,
        "_read_saved_1688_chat_messages_with_retry",
        lambda *_args, **_kwargs: (
            [],
            [],
            {},
            ChatReadinessResult(
                True,
                reason="ready",
                conversation_present=True,
                current_contact_selected=True,
                central_message_area_found=True,
            ),
        ),
    )
    monkeypatch.setattr(hello_module, "_read_only_1688_chat_composer_present", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        hello_module,
        "_find_visible_1688_chat_input",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("preflight must not use interactive composer lookup")),
    )
    monkeypatch.setattr(
        hello_module,
        "_cleanup_1688_browser_lifecycle",
        lambda *_args, **_kwargs: BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(hello_module, "_browser_profile_processes", lambda *_args, **_kwargs: ())

    result = hello_module._sync_preflight_saved_1688_chat_with_uc("https://air.1688.com/chat?offerId=41", "p", "41")

    assert result.success is False
    assert result.final_result == "composer_not_ready"
    assert result.composer_present is False
    assert result.cleanup_succeeded is True


def test_read_only_composer_probe_uses_only_pure_dom_inspection(monkeypatch: pytest.MonkeyPatch) -> None:
    inspected_scripts: list[str] = []

    monkeypatch.setattr(
        hello_module,
        "_read_only_1688_chat_composer_present_in_iframes",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(hello_module, "_switch_to_default_content", lambda *_args, **_kwargs: True)

    def pure_candidate(*_args, **kwargs):
        inspected_scripts.append(kwargs["script"])
        return ElementCandidate(element=object(), frame_path=(), score=1)

    monkeypatch.setattr(hello_module, "_poll_for_input_script_candidate", pure_candidate)

    assert hello_module._read_only_1688_chat_composer_present(object(), timeout_seconds=1.0) is True
    assert inspected_scripts == [hello_module._PLACEHOLDER_NEAREST_EDITABLE_SCRIPT]
    for script in inspected_scripts:
        for forbidden in (
            ".click(",
            "focus(",
            "dispatchEvent",
            "scrollIntoView",
            "send_keys",
            "Keys.",
            "clipboard",
            ".value =",
            "value=",
            "execCommand",
            "InputEvent",
            "CompositionEvent",
        ):
            assert forbidden not in script
    assert "_AIR_1688_COMPOSER_SCRIPT" in inspect.getsource(hello_module._find_visible_1688_chat_input)
    assert "dispatchClickAt" in hello_module._AIR_1688_COMPOSER_SCRIPT


def test_sync_saved_chat_preflight_fails_closed_when_cleanup_still_has_exact_profile_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = SimpleNamespace(get=lambda _url: None)
    monkeypatch.setattr(hello_module, "_ensure_selenium_available", lambda: None)
    monkeypatch.setattr(
        hello_module,
        "_start_uc_driver_with_startup_retry",
        lambda *_args, **_kwargs: UcStartupResult(driver=driver),
    )
    monkeypatch.setattr(hello_module, "_set_driver_implicit_wait", lambda *_args: None)
    monkeypatch.setattr(hello_module, "_set_driver_page_load_timeout", lambda *_args: None)
    monkeypatch.setattr(
        hello_module,
        "_wait_for_saved_1688_chat_open",
        lambda *_args, **_kwargs: SavedChatOpenState(strict_chat_url_valid=True, chat_iframe_found=True),
    )
    monkeypatch.setattr(hello_module, "_read_only_login_ui_detected", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(hello_module, "_visible_1688_challenge_category", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        hello_module,
        "_read_saved_1688_chat_messages_with_retry",
        lambda *_args, **_kwargs: (
            [],
            [],
            {},
            ChatReadinessResult(
                True,
                reason="ready",
                conversation_present=True,
                current_contact_selected=True,
                central_message_area_found=True,
            ),
        ),
    )
    monkeypatch.setattr(
        hello_module,
        "_read_only_1688_chat_composer_present",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        hello_module,
        "_cleanup_1688_browser_lifecycle",
        lambda *_args, **_kwargs: BrowserStartupCleanupResult(attempted=True),
    )
    monkeypatch.setattr(hello_module, "_browser_profile_processes", lambda *_args, **_kwargs: (object(),))

    result = hello_module._sync_preflight_saved_1688_chat_with_uc("https://air.1688.com/chat?offerId=41", "p", "41")

    assert result.success is False
    assert result.final_result == "inconclusive"
    assert result.cleanup_succeeded is False


def test_service_preflight_reuses_guards_without_creating_send_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path / "browser_profiles_commercial"))
    monkeypatch.delenv("SUPPLIER_1688_USER_DATA_DIR", raising=False)
    task, pending = _task_and_pending()
    lease = _Lease()
    sender = _ReadOnlyPreflightSender(
        Saved1688ChatPreflightResult(
            success=True,
            final_result="ready",
            strict_chat_valid=True,
            conversation_readable=True,
            composer_present=True,
            cleanup_succeeded=True,
        )
    )
    mutation_calls: list[str] = []

    async def pending_loader(**_kwargs):
        return task, pending

    async def auth_loader(_user_id):
        return SimpleNamespace(auth_status=User1688AuthStatus.CONNECTED.value)

    async def profile_lock(**_kwargs):
        return lease

    async def forbidden(*_args, **_kwargs):
        mutation_calls.append("mutation")
        raise AssertionError("preflight must not alter send state")

    monkeypatch.setattr(send_service_module, "is_production_uc_verified", lambda _session: True)
    service = Send1688ReplyService(
        pending_loader=pending_loader,
        sender=sender,
        auth_loader=auth_loader,
        profile_lock_acquirer=profile_lock,
        send_claim=forbidden,
        sent_marker=forbidden,
        claim_releaser=forbidden,
        reconciliation_marker=forbidden,
    )

    outcome = _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41))

    assert outcome == Send1688ReplyPreflightResult(
        task_id=41,
        outcome="ready",
        canonical_profile=True,
        strict_chat_valid=True,
        conversation_readable=True,
        composer_present=True,
        would_require_mutation_next=True,
        cleanup_succeeded=True,
    )
    assert sender.preflight_calls == [
        {
            "telegram_user_id": 41,
            "chat_url": task.supplier_chat_url,
            "requested_offer_id": "41",
        }
    ]
    assert lease.released is True
    assert mutation_calls == []


def test_service_preflight_fails_closed_for_auth_and_invalid_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    task, pending = _task_and_pending()
    sender = _ReadOnlyPreflightSender(SimpleNamespace())
    lease_calls: list[object] = []

    async def pending_loader(**_kwargs):
        return task, pending

    async def auth_loader(_user_id):
        return SimpleNamespace(auth_status="not_connected")

    async def lock(**_kwargs):
        lease_calls.append(True)
        return _Lease()

    service = Send1688ReplyService(
        pending_loader=pending_loader,
        sender=sender,
        auth_loader=auth_loader,
        profile_lock_acquirer=lock,
    )
    assert _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41)).outcome == "auth_required"
    assert sender.preflight_calls == []
    assert lease_calls == []

    pending["draft_hash"] = "inconsistent"
    assert _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41)).outcome == "inconclusive"
    assert sender.preflight_calls == []

    task.pending_draft_revision = 99
    pending["draft_hash"] = task.pending_draft_hash
    assert _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41)).outcome == "inconclusive"
    assert sender.preflight_calls == []

    task.pending_draft_revision = 3
    task.pending_send_claim_token = "already_claimed"
    assert _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41)).outcome == "inconclusive"
    assert sender.preflight_calls == []

    task.pending_send_claim_token = None
    task.pending_draft_sent_at = object()
    assert _run(service.preflight_latest_pending_reply(task_id=41, telegram_user_id=41)).outcome == "no_pending_draft"
    assert sender.preflight_calls == []


def test_preflight_command_never_reaches_send_service(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.bot.negotiation_1688 as bot

    answers: list[str] = []
    lease = _Lease()
    audits: list[dict[str, object]] = []

    class Message:
        text = "/preflight_1688_reply 41"
        from_user = SimpleNamespace(id=41)

        async def answer(self, text: str, **_kwargs) -> None:
            answers.append(text)

    class Guard:
        async def try_acquire(self, **kwargs):
            assert kwargs["chrome_job_type"] == "manual_preflight_1688_reply"
            return lease

    class Service:
        async def preflight_latest_pending_reply(self, **kwargs):
            assert kwargs == {"task_id": 41, "telegram_user_id": 41}
            return Send1688ReplyPreflightResult(
                task_id=41,
                outcome="ready",
                canonical_profile=True,
                strict_chat_valid=True,
                conversation_readable=True,
                composer_present=True,
                would_require_mutation_next=True,
                cleanup_succeeded=True,
            )

        async def send_latest_pending_reply(self, **_kwargs):
            raise AssertionError("preflight command must never send")

    class OwnerLog:
        async def log_audit_from_message(self, *_args, **kwargs) -> None:
            audits.append(kwargs)

    monkeypatch.setattr(bot, "chrome_heavy_job_guard", Guard())
    monkeypatch.setattr(bot, "send_1688_reply_service", Service())
    monkeypatch.setattr(bot, "local_owner_log_service", OwnerLog())

    _run(bot.preflight_1688_reply_handler(Message()))

    assert lease.released is True
    assert audits and audits[0]["safe_guard_result"] == "read_only_no_send"
    assert answers and "No message was sent." in answers[-1]
    assert "Would require mutation next: yes" in answers[-1]
