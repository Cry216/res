"""Phase 3a-1c guardrail: client-facing Telegram texts must stay human Russian.

Sweeps the outputs of registered client-facing handlers/formatters for
operator tokens and English status leaks.  Operator/journal surfaces are
exempt on purpose (documented in the phase report):
  - format_send_1688_reply_preflight_result (admin/operator preflight)
  - _format_chat_open_diagnostic_result (admin-gated diagnostic)
  - admin_logs deep browser-status/cleanup bodies (operator console)
"""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from app.bot import deal_brief
from app.bot import negotiation_1688 as n1688
from app.bot import product_result_formatter as prf
from app.services import negotiation_summary_service as summary
from app.services import watch_1688_reply_service as watch

# Operator-diagnostic tokens that must never reach a client-facing text.
BANNED_PATTERNS = [
    r"Task ID:",
    r"Status:",
    r"Result:",
    r"Reason:",
    r"canonical_",
    r"draft_already_sent",
    r"still_waiting",
    r"notify_empty",
    r"consecutive_empty_checks",
    r"offer_id",
    r"Offer ID:",
    r"needs_review",
    r"seller_card_not_ready",
    r"chat_open_failed",
    r"approval_required",
    r"browser_profile_busy",
    r"login_required",
    r"task_not_found",
    r"no_pending_reply",
    r"empty_pending_reply",
    r"already_watched",
    r"not_watched",
    r"watch_enabled",
    r"watch_disabled",
    r"watch_limit_reached",
    r"chat_not_loaded",
    r"manual_required",
    r"auto_sent",
    r"auto_paused",
    r"send_failed",
    r"legacy_command_retired",
    r"No message was sent",
    r"No browser",
    r"Negotiation summary",
    r"Recommended next step",
    r"Watch mode",
    r"Watched 1688",
    r"Platform notice detected",
    r"Planner strategy",
    r"Planned message",
    r"Last error",
    r"Duplicate blocked",
    r"Manual review is needed",
]

_BANNED = [re.compile(pattern) for pattern in BANNED_PATTERNS]

# docs/UX_STANDARD.md: технический код разрешён ровно в одном месте — строке
# «Детали: заявка #N · причина: <код>».  Guardrail проверяет весь текст,
# КРОМЕ этой санкционированной строки: всё остальное по-прежнему под запретом.
_DETAILS_LINE_RE = re.compile(r"^Детали:.*$", flags=re.MULTILINE)


def _mask_details_line(text: str) -> str:
    return _DETAILS_LINE_RE.sub("Детали: [sanctioned by UX standard]", text)


def _assert_human(name: str, text: str) -> None:
    checked = _mask_details_line(text or "")
    for pattern, compiled in zip(BANNED_PATTERNS, _BANNED):
        assert compiled.search(checked) is None, (
            f"{name}: operator token leaked into client text: {pattern!r}\n---\n{text}"
        )


def _check_outcome(**kwargs) -> SimpleNamespace:
    base = dict(
        task_id=45,
        final_result="ok",
        error=None,
        canonical_state=None,
        translation_ru="перевод",
        original_text="你好",
        supplier_name="SupplierX",
        offer_id="789",
        summary_ru="кратко",
        suggested_reply_zh="你好吗",
        suggested_reply_saved=True,
        task=None,
        read_only_note=None,
        draft_preview_status=None,
        draft_preview_ru=None,
        known_facts={},
        analysis_facts={},
        missing_fields=[],
        risk_notes=[],
        recommended_next_step_ru="делай так",
        draft_explanation_fields=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _send_outcome(**kwargs) -> SimpleNamespace:
    base = dict(
        task_id=45,
        final_result="weird_case",
        error=None,
        message="你好",
        sent=True,
        task=SimpleNamespace(
            supplier_name="SupplierX",
            seller_name=None,
            shop_name=None,
            supplier_chat_url="",
            supplier_url="",
            product_url="https://detail.1688.com/offer/123.html",
            sent_message_zh="你好",
        ),
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _first_message_outcome(**kwargs) -> SimpleNamespace:
    base = dict(
        task_id=45,
        status="sent",
        last_error=None,
        duplicate_blocked=False,
        sent_message_zh="你好",
        message_strategy="polite_inquiry",
        duration_seconds=1.5,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _task(**kwargs) -> SimpleNamespace:
    base = dict(
        task_id=45,
        status=SimpleNamespace(value="sent"),
        product_url="https://detail.1688.com/offer/123.html",
        supplier_url="",
        supplier_chat_url="https://chat.1688.com/x",
        sent_message_zh="你好",
        last_error=None,
        updated_at=None,
        conditions="хочу 20 шт",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _watch_summary() -> SimpleNamespace:
    return SimpleNamespace(
        known_facts=None,
        missing_fields=None,
        recommended_next_step="ждём ответа поставщика",
        latest_pending_suggested_reply=None,
    )


def _watch_row() -> SimpleNamespace:
    return SimpleNamespace(
        task_id=45,
        task=_task(),
        last_checked_at=None,
        last_error_key=None,
        consecutive_empty_checks=2,
    )


def _watch_result(status: str) -> SimpleNamespace:
    return SimpleNamespace(
        task_id=45,
        status=status,
        watch=None,
        limit_decision=SimpleNamespace(active_count=3, max_allowed=3),
    )


CASES = []


def _case(name: str, fn):
    CASES.append((name, fn))


# --- negotiation_1688: check results (every client branch) -------------------
_case("check/task_not_found", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="task_not_found")))
_case("check/profile_busy", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="browser_profile_busy")))
_case("check/chat_url_missing", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="supplier_chat_url_missing")))
_case("check/chat_not_loaded", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="chat_not_loaded")))
_case("check/chat_open_failed", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="chat_open_failed")))
_case("check/login_required", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="login_required")))
_case("check/manual_action", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="manual_action_required")))
_case("check/extraction_failed", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="extraction_failed")))
_case("check/no_new_reply_no_state", lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="no_new_reply", canonical_state=None)))
_case(
    "check/platform_wait",
    lambda: n1688.format_check_1688_reply_result(
        _check_outcome(final_result=n1688.FINAL_PLATFORM_WAIT_NOTICE, translation_ru=None, original_text="休息一下")
    ),
)
_case(
    "check/reply_found_brief",
    lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="reply_found")),
)
_case(
    "check/unknown_fallback",
    lambda: n1688.format_check_1688_reply_result(_check_outcome(final_result="brand_new_failure")),
)

# --- negotiation_1688: pending / send results -------------------------------
_case("pending/not_found", lambda: n1688.format_pending_1688_reply_result(task_id=45, task=None, pending=None))
for final_result in (
    "task_not_found",
    "no_pending_reply",
    "empty_pending_reply",
    "already_sent",
    "draft_already_sent",
    "browser_profile_busy",
    "login_required",
    "chat_not_loaded_retry_later",
    "brand_new_failure",
):
    _case(
        f"send/{final_result}",
        lambda final_result=final_result: n1688.format_send_1688_reply_result(
            _send_outcome(final_result=final_result, error="profile_lock_busy" if final_result == "browser_profile_busy" else None)
        ),
    )
_case(
    "send/sent",
    lambda: n1688.format_send_1688_reply_result(_send_outcome(final_result="sent")),
)
_case(
    "send/stopped_before_send",
    lambda: n1688.format_send_1688_reply_result(_send_outcome(final_result="stopped_before_send")),
)

# --- negotiation_1688: initial-send / first-message results ------------------
_case("initial/sent", lambda: n1688.format_send_1688_initial_result(_first_message_outcome()))
_case("initial/not_found", lambda: n1688.format_send_1688_initial_result(_first_message_outcome(error="task_not_found")))
_case(
    "initial/retry_not_allowed",
    lambda: n1688.format_send_1688_initial_result(_first_message_outcome(error="initial_retry_not_allowed", status="needs_review")),
)
_case("initial/login_required", lambda: n1688.format_send_1688_initial_result(_first_message_outcome(error="login_required", status="needs_review")))
_case(
    "initial/session_died",
    lambda: n1688.format_send_1688_initial_result(_first_message_outcome(error="browser_session_died_before_product_open", status="failed")),
)
_case("initial/fallback", lambda: n1688.format_send_1688_initial_result(_first_message_outcome(status="something_else", error="weird")))
_case("first/duplicate", lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(duplicate_blocked=True, status="sent")))
_case(
    "first/browser_start_failed",
    lambda: n1688.format_negotiation_first_message_result(
        _first_message_outcome(last_error="browser_start_failed", status="failed")
    ),
)
_case(
    "first/approval_required",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="approval_required", status="needs_review")),
)
_case(
    "first/version_mismatch",
    lambda: n1688.format_negotiation_first_message_result(
        _first_message_outcome(last_error="browser_version_mismatch", status="failed")
    ),
)
_case(
    "first/chat_opened",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="chat_opened", status="chat_opened")),
)
_case(
    "first/window_closed",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="window_closed", status="failed")),
)
_case(
    "first/timeout",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="automation_timeout", status="failed")),
)
_case(
    "first/wrong_tab",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="wrong_product_tab", status="failed")),
)
_case(
    "first/needs_review_login",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="login_required", status="needs_review")),
)
_case(
    "first/needs_review_send_failed",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="send_failed", status="needs_review")),
)
_case(
    "first/needs_review_generic",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(last_error="mystery", status="needs_review")),
)
_case(
    "first/fallback",
    lambda: n1688.format_negotiation_first_message_result(_first_message_outcome(status="queued")),
)

# --- negotiation_1688: owner command outputs ---------------------------------
_case("negotiation_status", lambda: n1688.format_negotiation_status(_task()))
_case("negotiation_list", lambda: n1688.format_negotiation_list([_task()]))
_case("negotiation_list/empty", lambda: n1688.format_negotiation_list([]))
_case("negotiation_mode", lambda: n1688.format_negotiation_mode_result(SimpleNamespace(mode="manual")))
_case(
    "negotiation_check/not_found",
    lambda: n1688.format_negotiation_check_result(SimpleNamespace(task_id=45, status="not_found", error=None, manual_required=False, analysis=None, canonical_state_available=False, actionable_fields=[], deferred_fields=[])),
)
_case(
    "negotiation_check/forbidden",
    lambda: n1688.format_negotiation_check_result(SimpleNamespace(task_id=45, status="forbidden", error=None, manual_required=False, analysis=None, canonical_state_available=False, actionable_fields=[], deferred_fields=[])),
)
_case(
    "negotiation_check/manual_required",
    lambda: n1688.format_negotiation_check_result(SimpleNamespace(task_id=45, status="manual_required", error="boom", manual_required=True, analysis=None, canonical_state_available=False, actionable_fields=[], deferred_fields=[])),
)
_case(
    "negotiation_check/no_analysis",
    lambda: n1688.format_negotiation_check_result(SimpleNamespace(task_id=45, status="ok", error=None, manual_required=False, analysis=None, canonical_state_available=False, actionable_fields=[], deferred_fields=[])),
)
_case(
    "negotiation_check/canonical",
    lambda: n1688.format_negotiation_check_result(
        SimpleNamespace(
            task_id=45,
            status="ok",
            error=None,
            manual_required=False,
            canonical_state_available=True,
            actionable_fields=["moq"],
            deferred_fields=["packaging"],
            analysis=SimpleNamespace(
                supplier_reply_summary_ru="поставщик согласен",
                extracted_facts={"unit_price": "1.5"},
                risk_notes=["риск"],
                recommended_next_step_ru="спросить про доставку",
                decision="WAIT_FOR_SUPPLIER",
                chinese_draft_reply=None,
                missing_info=["moq"],
                confidence=0.9,
            ),
        )
    ),
)
_case(
    "negotiation_check/wait",
    lambda: n1688.format_negotiation_check_result(
        SimpleNamespace(
            task_id=45,
            status="ok",
            error=None,
            manual_required=False,
            canonical_state_available=False,
            actionable_fields=[],
            deferred_fields=[],
            analysis=SimpleNamespace(
                supplier_reply_summary_ru="",
                extracted_facts={},
                risk_notes=[],
                recommended_next_step_ru="ждать",
                decision="WAIT_FOR_SUPPLIER",
                chinese_draft_reply=None,
                missing_info=[],
                confidence=0.5,
            ),
        )
    ),
)
_case(
    "negotiation_check/legacy_analysis",
    lambda: n1688.format_negotiation_check_result(
        SimpleNamespace(
            task_id=45,
            status="ok",
            error=None,
            manual_required=False,
            canonical_state_available=False,
            actionable_fields=[],
            deferred_fields=[],
            analysis=SimpleNamespace(
                supplier_reply_summary_ru="ответ",
                extracted_facts={"price": "5"},
                risk_notes=[],
                recommended_next_step_ru="спросить",
                decision="SEND_FOLLOW_UP",
                chinese_draft_reply="你好",
                missing_info=[],
                confidence=0.8,
            ),
        )
    ),
)
_case("auto_cmd/off", lambda: n1688.format_auto_1688_command_result(task_id=45, task=None, enabled=False))
_case("auto_status/empty", lambda: n1688.format_auto_1688_status([]))
_case("auto_status/list", lambda: n1688.format_auto_1688_status([_task(auto_1688_paused_reason=None)], watched_task_ids={45}))
_case("repair/repaired", lambda: n1688.format_repair_1688_chat_url_result(SimpleNamespace(task_id=45, final_result="repaired", error=None, product_url="")))
_case("repair/already_valid", lambda: n1688.format_repair_1688_chat_url_result(SimpleNamespace(task_id=45, final_result="already_valid", error=None)))
_case("repair/not_found", lambda: n1688.format_repair_1688_chat_url_result(SimpleNamespace(task_id=45, final_result="task_not_found", error=None)))
_case("repair/fallback", lambda: n1688.format_repair_1688_chat_url_result(SimpleNamespace(task_id=45, final_result="boom", error="boom")))
_case(
    "buyer_new/sent",
    lambda: n1688.format_buyer_new_request_result(
        _first_message_outcome(),
        watch_result=SimpleNamespace(status="watch_enabled"),
        auto_task=SimpleNamespace(auto_1688_enabled=True),
        setup_errors=[],
    ),
)
_case(
    "buyer_new/duplicate",
    lambda: n1688.format_buyer_new_request_result(
        _first_message_outcome(duplicate_blocked=True), watch_result=None, auto_task=None, setup_errors=[]
    ),
)
_case(
    "buyer_new/limit",
    lambda: n1688.format_buyer_new_request_result(
        _first_message_outcome(),
        watch_result=SimpleNamespace(status="watch_limit_reached", limit_decision=SimpleNamespace(max_allowed=3)),
        auto_task=SimpleNamespace(auto_1688_enabled=True),
        setup_errors=[],
    ),
)
_case("buyer_watch/enabled", lambda: n1688.format_buyer_watch_result(SimpleNamespace(task_id=45, status="watch_enabled")))
_case("buyer_watch/not_found", lambda: n1688.format_buyer_watch_result(SimpleNamespace(task_id=45, status="task_not_found")))
_case(
    "buyer_stop",
    lambda: n1688.format_buyer_stop_result(task_id=45, watch_result=SimpleNamespace(status="watch_disabled"), task=SimpleNamespace(auto_1688_enabled=False)),
)
_case("buyer_stop_without_id/empty", lambda: n1688.format_buyer_stop_without_id([]))
_case("buyer_stop_without_id/list", lambda: n1688.format_buyer_stop_without_id([_watch_row()]))
_case("buyer_my", lambda: n1688.format_buyer_my_requests([_task()], active_watches=[_watch_row()], auto_task_ids={45}))
_case("buyer_my/empty", lambda: n1688.format_buyer_my_requests([], active_watches=[], auto_task_ids=set()))
_case("buyer_status", lambda: n1688.format_buyer_status([_watch_row()], auto_task_ids={45}))
_case(
    "user_1688_status",
    lambda: n1688.format_user_1688_status(
        SimpleNamespace(
            auth_status="connected",
            profile_dir="/x",
            latest_auth_session_status="",
            latest_auth_session_is_expired=False,
            latest_auth_session_expires_at=None,
            last_auth_error=None,
        )
    ),
)
_case(
    "connect_1688",
    lambda: n1688.format_connect_1688_result(
        SimpleNamespace(latest_auth_link="https://x", latest_auth_session_expires_at=None)
    ),
)
_case("legacy_reply_redirect", lambda: n1688._format_negotiation_reply_result(SimpleNamespace(task_id=45, send_requested=True)))
_case("watch_button/send_ok", lambda: n1688._watch_button_send_result_text(_send_outcome(final_result="sent", sent=True)))
_case("watch_button/draft_already_sent", lambda: n1688._watch_button_send_result_text(_send_outcome(final_result="draft_already_sent", sent=False)))
_case("watch_button/no_pending", lambda: n1688._watch_button_send_result_text(_send_outcome(final_result="no_pending_reply", sent=False)))
_case("watch_button/fail", lambda: n1688._watch_button_send_result_text(_send_outcome(final_result="boom", sent=False)))

# --- deal brief --------------------------------------------------------------
_case("brief/non_canonical", lambda: deal_brief.format_1688_deal_brief(_check_outcome(final_result="reply_found")))

# --- watch notifications ------------------------------------------------------
_case("watch/reply_notification", lambda: watch.format_watch_1688_reply_notification(_check_outcome()))
_case(
    "watch/needs_approval",
    lambda: watch.format_watch_1688_needs_approval_notification(_check_outcome(), message="你好", reason="anything"),
)
_case("watch/auto_sent", lambda: watch.format_watch_1688_auto_sent_notification(_check_outcome(), message="你好", reason=None))
_case(
    "watch/auto_paused",
    lambda: watch.format_watch_1688_auto_paused_notification(_check_outcome(), pause_reason="boom", negotiation_status="needs_manual_review"),
)
_case("watch/ready_for_decision", lambda: watch.format_watch_1688_ready_for_user_decision_notification(_check_outcome(), summary=_watch_summary()))
_case("watch/blocked_by_supplier", lambda: watch.format_watch_1688_blocked_by_supplier_notification(_check_outcome(), summary=_watch_summary()))
_case("watch/needs_manual_review", lambda: watch.format_watch_1688_needs_manual_review_notification(_check_outcome(), summary=_watch_summary()))
_case("watch/waiting_supplier", lambda: watch.format_watch_1688_waiting_supplier_notification(_check_outcome(), summary=_watch_summary()))
_case("watch/error", lambda: watch.format_watch_1688_error_notification(_check_outcome(final_result="boom", error="boom")))
_case("watch/empty_legacy", lambda: watch.format_watch_1688_empty_notification(task_id=45, notify_empty=3))
for status in ("watch_enabled", "already_watched", "watch_limit_reached", "watch_disabled", "not_watched", "task_not_found"):
    _case(f"watch_cmd/{status}", lambda status=status: watch.format_watch_1688_command_result(_watch_result(status)))
_case("watch_status/list", lambda: watch.format_watch_1688_status([_watch_row()]))
_case("watch_status/empty", lambda: watch.format_watch_1688_status([]))

# --- negotiation summary service ---------------------------------------------
_case(
    "summary/structured",
    lambda: summary._format_structured_summary_text(
        task_id=45,
        status="waiting_supplier",
        known_facts=SimpleNamespace(
            requested_quantity="20",
            exact_unit_price="1.5",
            direct_international_shipping_refused=False,
            china_warehouse_forwarder_available=None,
            china_domestic_shipping_cost="",
            shipping_time_dispatch_time="",
            package_weight="",
            package_dimensions="",
        ),
        missing_fields=["dispatch time", "MOQ"],
        deferred_fields=[],
        recommended_next_step="ждём",
        pending=None,
    ),
)
_case(
    "summary/1688_full",
    lambda: summary._format_1688_summary_text(
        task=_task(),
        task_id=45,
        status="ready_for_user_decision",
        state=summary.parse_negotiation_memory(
            {
                "schema_version": 2,
                "task_id": 45,
                "revision": 1,
                "negotiation_status": "requirements_confirmed",
                "recommendation": "проверьте вручную",
            }
        ),
        known_facts=SimpleNamespace(
            requested_quantity="20",
            exact_unit_price="1.5",
            direct_international_shipping_refused=True,
            direct_international_shipping_available=None,
            china_warehouse_forwarder_available=False,
            china_domestic_shipping_cost="20",
            kazakhstan_international_shipping_cost="",
            shipping_method="карго",
            shipping_time_dispatch_time="3 дня",
            package_weight="1 кг",
            package_dimensions="30x20",
            packaging_details="2 пары",
            risk_notes=[],
        ),
        missing_fields=["whether supplier can ship to China warehouse/freight forwarder"],
        deferred_fields=[],
        not_asked_fields=[],
        pending=None,
        sent_followup=None,
    ),
)
_case(
    "summary/canonical_unavailable",
    lambda: summary._canonical_state_unavailable_summary(
        task=_task(),
        task_id=45,
        supplier_messages=[],
        outgoing_messages=[],
        pending=None,
        sent_followup=None,
        check_context_exists=False,
    ).telegram_text,
)
_case("summary/missing_check_context", lambda: summary._format_1688_missing_check_context(task=_task(), task_id=45))
_case(
    "summary/missing_labels",
    lambda: " / ".join(
        summary.missing_field_label_ru(field)
        for field in (
            "exact unit price for 20 pcs",
            "MOQ",
            "whether supplier can ship to China warehouse/freight forwarder",
            "dispatch time",
            "package weight/dimensions",
            "shipping path",
            "latest supplier reply",
        )
    ),
)
_case(
    "summary/recommendation_labels",
    lambda: " | ".join(
        summary._structured_recommended_next_step(
            known_facts=SimpleNamespace(
                direct_international_shipping_refused=refused,
                china_warehouse_forwarder_available=forwarder,
            ),
            missing_fields=missing,
            pending=None,
            status=status,
        )
        for refused, forwarder, missing, status in (
            (False, None, [], "waiting_supplier"),
            (True, False, [], "blocked_by_supplier"),
            (False, True, [], "ready_for_user_decision"),
            (False, None, ["MOQ"], "needs_more_info"),
            (False, None, [], "needs_manual_review"),
        )
    ),
)

# --- product photo search ------------------------------------------------------
_case(
    "product/results",
    lambda: prf.format_product_results(
        [
            SimpleNamespace(
                title="Товар",
                translated_title="",
                source="aliexpress",
                price=10.0,
                currency="USD",
                similarity_score=0.7,
                business_score=0.8,
                risk_flags=[],
                url="https://example.com/x",
            )
        ]
    ),
)
_case("product/no_results", lambda: prf.NO_RESULTS_MESSAGE)


@pytest.mark.parametrize("name,fn", CASES, ids=[name for name, _ in CASES])
def test_client_texts_are_human_russian(name: str, fn) -> None:
    _assert_human(name, fn())
