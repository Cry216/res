from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlparse

from app.browser.controller_1688 import Controller1688
from app.core.config import settings
from app.db.models import SupplierConversationMessage
from app.services.local_owner_log_service import local_owner_log_service
from app.services.supplier_chat.browser_diagnostics_service import normalize_1688_url
from app.services.supplier_chat.ai_reply_service import AIReplyService
from app.services.supplier_chat.risk_analyzer import SupplierRiskAnalyzer
from app.services.supplier_chat.safe_action_guard import SafeActionGuard
from app.services.supplier_chat.state_service import SupplierChatState, SupplierChatStateService, supplier_chat_state_service
from app.services.supplier_chat.translation_service import TranslationResult, TranslationService
from app.storage.supplier_conversations_repo import (
    get_recent_supplier_conversation,
    save_supplier_conversation_message,
)

logger = logging.getLogger(__name__)
FIRST_CONTACT_DISABLED_REASON = "AUTO_SEND_1688_FIRST_CONTACT=false"
UNVERIFIED_CHAT_SEND_DISABLED_REASON = "chat input/send selector is not verified"
FIRST_CONTACT_AUTH_REQUIRED_MESSAGE = (
    "❌ 1688 ждёт входа в аккаунт.\n"
    "Окно Chrome уже открыто.\n"
    "Войдите в 1688 вручную, закройте Chrome и повторите /negotiate_1688."
)


@dataclass(slots=True)
class SupplierChatResult:
    supplier_message: str
    translated_text: str
    risk_level: str
    risk_notes: list[str]
    generated_reply: str
    next_step: str
    supplier_url: str | None = None
    supplier_id: str | None = None
    browser_error: str | None = None
    sent: bool = False
    send_blocked_reason: str | None = None
    approval_required: bool = False
    fallback_to_manual: bool = False


@dataclass(frozen=True, slots=True)
class SendApprovalResult:
    sent: bool
    message: str


@dataclass(slots=True)
class PreparedSupplierMessageResult:
    supplier_url: str
    request_text: str
    generated_reply: str
    supplier_chat_url: str | None = None
    draft_filled: bool = False
    sent: bool = False
    blocked_reason: str | None = None
    browser_error: str | None = None
    next_step: str = ""
    status: str | None = None
    message_for_supplier: str | None = None
    manual_required_reason: str | None = None
    duration_seconds: float | None = None
    user_data_dir: str = ""
    profile_dir_lock_files: tuple[str, ...] = ()
    matching_profile_process_count: int = 0
    browser_profile_busy: bool = False
    browser_start_reason: str | None = None
    primary_startup_error: str | None = None
    fallback_startup_error: str | None = None
    cleanup_attempted: bool = False
    cleanup_killed_process_count: int = 0
    cleanup_killed_process_ids: tuple[int, ...] = ()


class SupplierNegotiationService:
    def __init__(
        self,
        *,
        state_service: SupplierChatStateService | None = None,
        translation_service: TranslationService | None = None,
        reply_service: AIReplyService | None = None,
        risk_analyzer: SupplierRiskAnalyzer | None = None,
        safe_guard: SafeActionGuard | None = None,
        browser_controller: Controller1688 | None = None,
    ) -> None:
        self._state = state_service or supplier_chat_state_service
        self._translation = translation_service or TranslationService()
        self._reply = reply_service or AIReplyService()
        self._risk = risk_analyzer or SupplierRiskAnalyzer()
        self._safe_guard = safe_guard or SafeActionGuard()
        self._browser = browser_controller or Controller1688()

    def get_state(self, telegram_id: int) -> SupplierChatState:
        return self._state.get_state(telegram_id)

    def clear_pending_reply(self, telegram_id: int) -> None:
        self._state.clear_pending_reply(telegram_id)

    async def start(self, *, telegram_id: int, username: str | None, supplier_url: str | None = None) -> SupplierChatState:
        supplier_id = _supplier_id_from_url(supplier_url)
        state = self._state.start(telegram_id, supplier_url=supplier_url, supplier_id=supplier_id)
        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=supplier_url,
            supplier_id=supplier_id,
            direction="system",
            state=state.status,
        )
        return state

    async def pause(self, *, telegram_id: int, username: str | None) -> SupplierChatState:
        state = self._state.pause(telegram_id)
        await self._save_current_state_event(telegram_id=telegram_id, username=username, state=state)
        return state

    async def resume(self, *, telegram_id: int, username: str | None) -> SupplierChatState:
        state = self._state.resume(telegram_id)
        await self._save_current_state_event(telegram_id=telegram_id, username=username, state=state)
        return state

    async def stop(self, *, telegram_id: int, username: str | None) -> SupplierChatState:
        state = self._state.stop(telegram_id)
        await self._save_current_state_event(telegram_id=telegram_id, username=username, state=state)
        return state

    async def set_auto_send(self, *, telegram_id: int, username: str | None, enabled: bool) -> SupplierChatState:
        state = self._state.set_auto_send(telegram_id, enabled)
        await self._save_current_state_event(telegram_id=telegram_id, username=username, state=state)
        return state

    async def process_manual_message(
        self,
        *,
        telegram_id: int,
        username: str | None,
        message_text: str,
        supplier_url: str | None = None,
        source: str = "manual",
    ) -> SupplierChatResult:
        state = self._state.start(
            telegram_id,
            supplier_url=supplier_url or self._state.get_state(telegram_id).supplier_url,
            supplier_id=_supplier_id_from_url(supplier_url) or self._state.get_state(telegram_id).supplier_id,
        )
        supplier_url = state.supplier_url
        supplier_id = state.supplier_id
        history = await self._safe_get_history(telegram_id=telegram_id, supplier_url=supplier_url)

        translation = await self._translation.translate_supplier_message_async(message_text)
        risk = self._risk.analyze(message_text, translation.translated_text)
        reply = self._reply.generate_reply(
            supplier_message=message_text,
            translation=translation,
            risk=risk,
            history=history,
        )

        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=supplier_url,
            supplier_id=supplier_id,
            direction="supplier",
            original_text=message_text,
            translated_text=translation.translated_text,
            generated_reply=reply,
            risk_level=risk.level,
            risk_notes=risk.notes,
            state=state.status,
        )
        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=supplier_url,
            supplier_id=supplier_id,
            direction="ai",
            generated_reply=reply,
            risk_level=risk.level,
            risk_notes=risk.notes,
            state=state.status,
        )
        await local_owner_log_service.log_supplier_conversation(
            telegram_user_id=telegram_id,
            supplier_url=supplier_url,
            supplier_message_original=message_text,
            supplier_message_translation=translation.translated_text,
            generated_chinese_reply=reply,
            risk_level=risk.level,
            next_step="manual_supplier_chat",
            metadata={"risk_notes": risk.notes, "source": source},
        )
        await local_owner_log_service.log_audit(
            telegram_user_id=telegram_id,
            telegram_username=username,
            event_type="translation_generated",
            feature="supplier_chat",
            command="/supplier_chat",
            status="success",
            supplier_url=supplier_url,
            risk_level=risk.level,
            sanitized_message=translation.translated_text,
        )
        await local_owner_log_service.log_audit(
            telegram_user_id=telegram_id,
            telegram_username=username,
            event_type="risk_analysis_generated",
            feature="supplier_chat",
            command="/supplier_chat",
            status="success",
            supplier_url=supplier_url,
            risk_level=risk.level,
            metadata={"risk_notes": risk.notes},
        )
        await local_owner_log_service.log_audit(
            telegram_user_id=telegram_id,
            telegram_username=username,
            event_type="generated_chinese_reply",
            feature="supplier_chat",
            command="/supplier_chat",
            status="success",
            supplier_url=supplier_url,
            risk_level=risk.level,
            sanitized_message=reply,
        )
        self._state.remember_pending_reply(
            telegram_id,
            reply=reply,
            supplier_url=supplier_url,
            supplier_id=supplier_id,
            source_message=message_text,
        )

        next_step = "Скопируйте ответ и отправьте поставщику вручную."
        if source == "browser":
            next_step = self._browser_next_step(state)

        return SupplierChatResult(
            supplier_message=message_text,
            translated_text=_translation_text_for_display(translation),
            risk_level=risk.level,
            risk_notes=risk.notes,
            generated_reply=reply,
            next_step=next_step,
            supplier_url=supplier_url,
            supplier_id=supplier_id,
        )

    async def process_supplier_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
    ) -> SupplierChatResult:
        state = await self.start(telegram_id=telegram_id, username=username, supplier_url=supplier_url)
        read_result = await self._browser.read_latest_messages(
            telegram_user_id=telegram_id,
            supplier_url=supplier_url,
        )
        if not read_result.success or not read_result.messages:
            logger.info("1688_chat_read_unavailable telegram_id=%s reason=%s", telegram_id, read_result.error)
            return SupplierChatResult(
                supplier_message="",
                translated_text="",
                risk_level="LOW",
                risk_notes=["чат не прочитан"],
                generated_reply="",
                next_step="Вставьте сообщение поставщика вручную.",
                supplier_url=supplier_url,
                supplier_id=state.supplier_id,
                browser_error=read_result.error,
                fallback_to_manual=True,
            )

        latest_message = read_result.messages[-1].text
        result = await self.process_manual_message(
            telegram_id=telegram_id,
            username=username,
            message_text=latest_message,
            supplier_url=supplier_url,
            source="browser",
        )
        return await self._maybe_send_browser_reply(telegram_id=telegram_id, username=username, result=result)

    async def prepare_message_for_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        request_text: str,
    ) -> PreparedSupplierMessageResult:
        normalized_url = normalize_1688_url(supplier_url)
        if not normalized_url:
            return PreparedSupplierMessageResult(
                supplier_url=supplier_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason="нужна корректная ссылка 1688",
                next_step="Пришлите ссылку 1688 — на товар или чат поставщика.",
            )

        request_guard = self._safe_guard.validate_message_content(request_text)
        if not request_guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=request_guard.reason,
                command="/supplier_prepare_message",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason=request_guard.reason,
                next_step="Сообщение не подготовлено: запрос содержит запрещенную тему.",
            )

        generated = build_supplier_chinese_message(request_text)
        generated_guard = self._safe_guard.validate_message_content(generated)
        if not generated_guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=generated_guard.reason,
                command="/supplier_prepare_message",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                blocked_reason=generated_guard.reason,
                next_step="Сообщение не подготовлено: итоговый текст не прошёл защитную проверку.",
            )

        browser_result = await self._browser.fill_message_draft(
            telegram_user_id=telegram_id,
            supplier_url=normalized_url,
            message_text=generated,
        )
        manual_required = getattr(browser_result, "status", None) == "manual_required"
        result = PreparedSupplierMessageResult(
            supplier_url=normalized_url,
            request_text=request_text,
            generated_reply=generated,
            supplier_chat_url=getattr(browser_result, "supplier_chat_url", None),
            draft_filled=browser_result.success,
            browser_error=getattr(browser_result, "reason", None) or browser_result.error,
            status="manual_required" if manual_required else None,
            message_for_supplier=(
                (getattr(browser_result, "message_for_supplier", None) or generated)
                if manual_required else None
            ),
            manual_required_reason=getattr(browser_result, "reason", None) if manual_required else None,
            next_step=(
                "Черновик вставлен в поле чата 1688. Проверьте его в браузере вручную. Send не нажимался."
                if browser_result.success
                else (
                    "Нужны действия вручную: не нашёл поле ввода в чате 1688 — скопируйте сообщение вручную."
                    if manual_required
                    else "Браузерная отправка пока не готова: поле ввода не проверено. Скопируйте текст вручную."
                )
            ),
        )
        await self._safe_save_owner_conversation(telegram_id=telegram_id, result=result, risk_level="LOW")
        return result

    async def send_message_for_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        request_text: str,
        planned_message: str | None = None,
    ) -> PreparedSupplierMessageResult:
        return PreparedSupplierMessageResult(
            supplier_url=supplier_url,
            request_text=request_text,
            generated_reply=planned_message or build_supplier_chinese_message(request_text),
            blocked_reason="explicit_approval_required",
            next_step="Прямая отправка отключена — работайте через черновик заявки с подтверждением.",
        )
        normalized_url = normalize_1688_url(supplier_url)
        if not normalized_url:
            return PreparedSupplierMessageResult(
                supplier_url=supplier_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason="нужна корректная ссылка 1688",
                next_step="Пришлите ссылку 1688 — на товар или чат поставщика.",
            )

        if not settings.auto_send_1688_messages:
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=planned_message or build_supplier_chinese_message(request_text),
                blocked_reason="AUTO_SEND_1688_MESSAGES=false",
                next_step="Автоотправка выключена. Используйте /supplier_prepare_message для безопасного черновика.",
            )
        if settings.dry_run_1688_chat:
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=planned_message or build_supplier_chinese_message(request_text),
                blocked_reason="DRY_RUN_1688_CHAT=true",
                next_step="Включён тестовый режим (DRY_RUN). Используйте /supplier_prepare_message для черновика.",
            )

        request_guard = self._safe_guard.validate_message_content(request_text)
        if not request_guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=request_guard.reason,
                command="/supplier_send_message",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason=request_guard.reason,
                next_step="Отправка заблокирована защитной проверкой.",
            )

        generated = planned_message or build_supplier_chinese_message(request_text)
        supplier_key = _supplier_id_from_url(normalized_url) or normalized_url
        guard = self._safe_guard.validate_send(
            telegram_id=telegram_id,
            supplier_key=supplier_key,
            message_text=generated,
            auto_send=True,
            user_auto_send_enabled=True,
            user_approved=True,
        )
        if not guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=guard.reason,
                command="/supplier_send_message",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                blocked_reason=guard.reason,
                next_step="Отправка заблокирована защитной проверкой.",
            )

        raise RuntimeError("legacy_supplier_send_disabled")
        if not browser_result.success:
            manual_required = getattr(browser_result, "status", None) == "manual_required"
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                supplier_chat_url=getattr(browser_result, "supplier_chat_url", None),
                draft_filled=bool(getattr(browser_result, "inserted_verified", False)),
                browser_error=getattr(browser_result, "reason", None) or browser_result.error,
                blocked_reason=None if manual_required else "chat input/send selector is not verified",
                status="manual_required" if manual_required else None,
                message_for_supplier=(
                    (getattr(browser_result, "message_for_supplier", None) or generated)
                    if manual_required else None
                ),
                manual_required_reason=getattr(browser_result, "reason", None) if manual_required else None,
                next_step=(
                    "Manual required: Could not detect 1688 chat input, please copy this message manually."
                    if manual_required
                    else "Не удалось безопасно отправить через браузер. Скопируйте текст вручную."
                ),
            )

        self._safe_guard.record_sent(telegram_id=telegram_id, supplier_key=supplier_key)
        result = PreparedSupplierMessageResult(
            supplier_url=normalized_url,
            request_text=request_text,
            generated_reply=generated,
            supplier_chat_url=getattr(browser_result, "supplier_chat_url", None),
            draft_filled=True,
            sent=True,
            next_step="Сообщение отправлено в обычный чат поставщика 1688.",
        )
        await self._safe_save_owner_conversation(telegram_id=telegram_id, result=result, risk_level="LOW")
        return result

    async def send_first_contact_message_for_url(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        request_text: str,
        planned_message: str,
    ) -> PreparedSupplierMessageResult:
        return PreparedSupplierMessageResult(
            supplier_url=supplier_url,
            request_text=request_text,
            generated_reply=planned_message or build_supplier_chinese_message(request_text),
            blocked_reason="explicit_approval_required",
            next_step="Прямая отправка отключена — работайте через черновик заявки с подтверждением.",
        )
        normalized_url = normalize_1688_url(supplier_url)
        logger.info("[NEGOTIATE_1688_FIRST_CONTACT] AUTO_SEND_1688_MESSAGES=%s", settings.auto_send_1688_messages)
        logger.info(
            "[NEGOTIATE_1688_FIRST_CONTACT] AUTO_SEND_1688_FIRST_CONTACT=%s",
            getattr(settings, "auto_send_1688_first_contact", False),
        )
        visible_automation = bool(getattr(settings, "visible_1688_automation", False))
        allow_unverified_chat_send = bool(getattr(settings, "allow_unverified_1688_chat_send", False))
        logger.info("[NEGOTIATE_1688_FIRST_CONTACT] VISIBLE_1688_AUTOMATION=%s", visible_automation)
        logger.info(
            "[NEGOTIATE_1688_FIRST_CONTACT] ALLOW_UNVERIFIED_1688_CHAT_SEND=%s",
            allow_unverified_chat_send,
        )
        logger.info("[NEGOTIATE_1688_FIRST_CONTACT] sender_path=uc_first_contact")
        if not normalized_url:
            return PreparedSupplierMessageResult(
                supplier_url=supplier_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason="нужна корректная ссылка 1688",
                next_step="Пришлите ссылку 1688 — на товар или чат поставщика.",
            )

        generated = planned_message or build_supplier_chinese_message(request_text)
        if not getattr(settings, "auto_send_1688_first_contact", False):
            logger.info("[NEGOTIATE_1688_FIRST_CONTACT] failure_reason=first_contact_auto_send_disabled")
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                blocked_reason=FIRST_CONTACT_DISABLED_REASON,
                next_step="Автоотправка первого сообщения выключена.",
            )

        if not allow_unverified_chat_send:
            logger.info("[NEGOTIATE_1688_FIRST_CONTACT] failure_reason=chat_input_send_selector_unverified")
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                blocked_reason=UNVERIFIED_CHAT_SEND_DISABLED_REASON,
                browser_error="chat_input_send_selector_unverified",
                next_step=(
                    "Отправка заблокирована: чат 1688 ещё не проверен. "
                    "Для отладки включите ALLOW_UNVERIFIED_1688_CHAT_SEND=true."
                ),
            )

        request_guard = self._safe_guard.validate_message_content(request_text)
        if not request_guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=request_guard.reason,
                command="/negotiate_1688",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply="",
                blocked_reason=request_guard.reason,
                next_step="Отправка заблокирована защитной проверкой.",
            )

        generated_guard = self._safe_guard.validate_send(
            telegram_id=telegram_id,
            supplier_key=_supplier_id_from_url(normalized_url) or normalized_url,
            message_text=generated,
            auto_send=False,
            user_auto_send_enabled=True,
            user_approved=True,
            ignore_dry_run=True,
        )
        if not generated_guard.allowed:
            await self._log_blocked_action(
                telegram_id=telegram_id,
                username=username,
                supplier_url=normalized_url,
                reason=generated_guard.reason,
                command="/negotiate_1688",
            )
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                blocked_reason=generated_guard.reason,
                next_step="Отправка заблокирована защитной проверкой.",
            )

        raise RuntimeError("legacy_first_contact_send_disabled")
        if browser_result.success and not getattr(browser_result, "message_sent", False):
            logger.info("[NEGOTIATE_1688_FIRST_CONTACT] failure_reason=chat_opened")
            return PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                supplier_chat_url=browser_result.supplier_chat_url,
                draft_filled=False,
                sent=False,
                browser_error="chat_opened",
                status="chat_opened",
                message_for_supplier=generated,
                duration_seconds=getattr(browser_result, "duration_seconds", None),
                next_step="Чат 1688 открыт. Текст не вводился и не отправлялся.",
            )

        if browser_result.success:
            supplier_key = _supplier_id_from_url(normalized_url) or normalized_url
            self._safe_guard.record_sent(telegram_id=telegram_id, supplier_key=supplier_key)
            result = PreparedSupplierMessageResult(
                supplier_url=normalized_url,
                request_text=request_text,
                generated_reply=generated,
                supplier_chat_url=browser_result.supplier_chat_url,
                draft_filled=True,
                sent=True,
                duration_seconds=getattr(browser_result, "duration_seconds", None),
                next_step="Сообщение отправлено продавцу 1688.",
            )
            await self._safe_save_owner_conversation(telegram_id=telegram_id, result=result, risk_level="LOW")
            return result

        failure_reason = _first_contact_failure_reason(browser_result)
        logger.info("[NEGOTIATE_1688_FIRST_CONTACT] failure_reason=%s", failure_reason)
        login_required = failure_reason == "login_required"
        manual_required = login_required or bool(getattr(browser_result, "browser_left_open", False))
        startup_failure = failure_reason == "browser_start_failed"
        selector_blocked = (
            None
            if manual_required
            or failure_reason
            in {
                "browser_start_failed",
                "browser_version_mismatch",
                "browser_profile_busy",
                "browser_session_died_before_product_open",
            }
            else UNVERIFIED_CHAT_SEND_DISABLED_REASON
        )
        result = PreparedSupplierMessageResult(
            supplier_url=normalized_url,
            request_text=request_text,
            generated_reply=generated,
            supplier_chat_url=browser_result.supplier_chat_url,
            draft_filled=False,
            sent=False,
            blocked_reason=selector_blocked,
            browser_error=failure_reason,
            status="manual_required" if manual_required else None,
            message_for_supplier=generated if manual_required else None,
            manual_required_reason=(
                FIRST_CONTACT_AUTH_REQUIRED_MESSAGE
                if login_required
                else failure_reason
            ),
            duration_seconds=getattr(browser_result, "duration_seconds", None),
            user_data_dir=str(getattr(browser_result, "user_data_dir", "") or ""),
            profile_dir_lock_files=tuple(getattr(browser_result, "profile_dir_lock_files", ()) or ()),
            matching_profile_process_count=int(getattr(browser_result, "matching_profile_process_count", 0) or 0),
            browser_profile_busy=bool(getattr(browser_result, "browser_profile_busy", False)),
            browser_start_reason=getattr(browser_result, "browser_start_reason", None),
            primary_startup_error=getattr(browser_result, "primary_startup_error", None),
            fallback_startup_error=getattr(browser_result, "fallback_startup_error", None),
            cleanup_attempted=bool(getattr(browser_result, "cleanup_attempted", False)),
            cleanup_killed_process_count=int(getattr(browser_result, "cleanup_killed_process_count", 0) or 0),
            cleanup_killed_process_ids=tuple(getattr(browser_result, "cleanup_killed_process_ids", ()) or ()),
            next_step=(
                FIRST_CONTACT_AUTH_REQUIRED_MESSAGE
                if login_required
                else "Не удалось безопасно отправить через браузер. Скопируйте текст вручную."
            ),
        )
        await self._safe_save_owner_conversation(telegram_id=telegram_id, result=result, risk_level="LOW")
        return result

    async def approve_pending_send(self, *, telegram_id: int, username: str | None) -> SendApprovalResult:
        return SendApprovalResult(False, "Нужен новый черновик и подтверждение через безопасный поток заявки.")
        state = self._state.get_state(telegram_id)
        if not state.pending_reply:
            return SendApprovalResult(False, "Нет готового ответа для отправки.")

        supplier_key = state.pending_supplier_id or state.pending_supplier_url or "manual"
        guard = self._safe_guard.validate_send(
            telegram_id=telegram_id,
            supplier_key=supplier_key,
            message_text=state.pending_reply,
            auto_send=False,
            user_auto_send_enabled=state.auto_send_enabled,
            user_approved=True,
        )
        if not guard.allowed:
            return SendApprovalResult(False, f"Не отправлено: {guard.reason}")

        raise RuntimeError("legacy_supplier_approval_send_disabled")
        if not send_result.success:
            return SendApprovalResult(False, f"Не удалось отправить в 1688: {send_result.error}")

        self._safe_guard.record_sent(telegram_id=telegram_id, supplier_key=supplier_key)
        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=state.pending_supplier_url,
            supplier_id=state.pending_supplier_id,
            direction="user",
            original_text=state.pending_reply,
            state=state.status,
        )
        self._state.clear_pending_reply(telegram_id)
        return SendApprovalResult(True, "Ответ отправлен в чат 1688.")

    async def get_recent_history(self, *, telegram_id: int, limit: int = 20) -> list[SupplierConversationMessage]:
        return await self._safe_get_history(telegram_id=telegram_id, supplier_url=None, limit=limit)

    async def _maybe_send_browser_reply(
        self,
        *,
        telegram_id: int,
        username: str | None,
        result: SupplierChatResult,
    ) -> SupplierChatResult:
        result.sent = False
        result.approval_required = True
        result.send_blocked_reason = "explicit_approval_required"
        result.next_step = "Автоотправка отключена до внедрения безопасной политики."
        return result
        state = self._state.get_state(telegram_id)
        supplier_key = result.supplier_id or result.supplier_url or "browser"

        if not state.auto_send_enabled:
            result.approval_required = not settings.dry_run_1688_chat
            result.next_step = self._browser_next_step(state)
            return result

        guard = self._safe_guard.validate_send(
            telegram_id=telegram_id,
            supplier_key=supplier_key,
            message_text=result.generated_reply,
            auto_send=True,
            user_auto_send_enabled=state.auto_send_enabled,
            user_approved=False,
        )
        if not guard.allowed:
            result.send_blocked_reason = guard.reason
            result.next_step = "Проверьте ответ и отправьте вручную."
            return result

        raise RuntimeError("legacy_supplier_auto_send_disabled")
        if not send_result.success:
            result.send_blocked_reason = send_result.error
            result.next_step = "Проверьте ответ и отправьте вручную."
            return result

        result.sent = True
        result.next_step = "Переговоры сохранены. Можно ждать ответ поставщика."
        self._safe_guard.record_sent(telegram_id=telegram_id, supplier_key=supplier_key)
        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=result.supplier_url,
            supplier_id=result.supplier_id,
            direction="user",
            original_text=result.generated_reply,
            state=state.status,
        )
        return result

    def _browser_next_step(self, state: SupplierChatState) -> str:
        if settings.dry_run_1688_chat:
            return "Тестовый режим (DRY_RUN): скопируйте ответ и отправьте вручную."
        if settings.auto_send_1688_messages and state.auto_send_enabled:
            return "Автоотправка включена: отправлю только если проверка безопасности пройдет."
        return "Проверьте ответ. Если все верно, нажмите кнопку подтверждения отправки."

    async def _save_current_state_event(
        self,
        *,
        telegram_id: int,
        username: str | None,
        state: SupplierChatState,
    ) -> None:
        await self._safe_save_message(
            telegram_id=telegram_id,
            username=username,
            supplier_url=state.supplier_url,
            supplier_id=state.supplier_id,
            direction="system",
            state=state.status,
        )

    async def _safe_save_message(self, **kwargs) -> None:
        try:
            await save_supplier_conversation_message(**kwargs)
        except Exception:
            logger.exception("supplier_conversation_save_failed")

    async def _safe_save_owner_conversation(
        self,
        *,
        telegram_id: int,
        result: PreparedSupplierMessageResult,
        risk_level: str,
    ) -> None:
        await local_owner_log_service.log_supplier_conversation(
            telegram_user_id=telegram_id,
            supplier_url=result.supplier_url,
            supplier_message_original=result.request_text,
            supplier_message_translation=None,
            generated_chinese_reply=result.generated_reply,
            risk_level=risk_level,
            next_step=result.next_step,
            metadata={
                "draft_filled": result.draft_filled,
                "sent": result.sent,
                "blocked_reason": result.blocked_reason,
                "browser_error": result.browser_error,
                "status": result.status,
                "manual_required_reason": result.manual_required_reason,
                "supplier_chat_url_saved": bool(result.supplier_chat_url),
            },
        )

    async def _log_blocked_action(
        self,
        *,
        telegram_id: int,
        username: str | None,
        supplier_url: str,
        reason: str | None,
        command: str,
    ) -> None:
        await local_owner_log_service.log_audit(
            telegram_user_id=telegram_id,
            telegram_username=username,
            event_type="safe_action_guard_blocked",
            feature="supplier_chat",
            command=command,
            status="blocked",
            mode="browser",
            supplier_url=supplier_url,
            safe_guard_result=f"blocked: {reason or 'unknown'}",
        )

    async def _safe_get_history(
        self,
        *,
        telegram_id: int,
        supplier_url: str | None,
        limit: int = 20,
    ) -> list[SupplierConversationMessage]:
        try:
            return await get_recent_supplier_conversation(
                telegram_id=telegram_id,
                supplier_url=supplier_url,
                limit=limit,
            )
        except Exception:
            logger.exception("supplier_conversation_history_failed telegram_id=%s", telegram_id)
            return []


def _supplier_id_from_url(url: str | None) -> str | None:
    if not url:
        return None

    parsed = urlparse(url)
    if not parsed.netloc:
        return None

    path = parsed.path.strip("/")
    if path:
        return f"{parsed.netloc}/{path}".rstrip("/")

    return parsed.netloc


def _first_contact_failure_reason(browser_result: object) -> str:
    error = str(getattr(browser_result, "error", None) or "").lower()
    if error == "browser_profile_busy" or bool(getattr(browser_result, "browser_profile_busy", False)):
        return "browser_profile_busy"
    if (
        error == "browser_start_failed"
        or error == "sessionnotcreatedexception"
        or "cannot connect to chrome" in error
        or "chrome not reachable" in error
    ):
        return "browser_start_failed"
    if error == "automation_timeout":
        return "automation_timeout"
    if error == "browser_session_died_before_product_open":
        return "browser_session_died_before_product_open"
    if error == "product_not_usable":
        return "product_not_usable"
    if (
        error == "window_closed"
        or "web view not found" in error
        or "target window already closed" in error
        or "no such window" in error
    ):
        return "window_closed"
    if error == "browser_version_mismatch" or "chromedriver only supports chrome version" in error:
        return "browser_version_mismatch"
    if (
        getattr(browser_result, "needs_auth", False)
        or error in {"captcha_or_login_detected", "timeout_or_manual_check"}
        or "login" in error
        or "captcha" in error
        or "verification" in error
    ):
        return "login_required"
    if error in {"help_button_not_found", "chat_button_not_found", "wrong_help_click", "manual_action_required"}:
        return error
    if (
        error in {"chat_window_not_opened"}
        or "chat button" in error
        or "chat window" in error
        or "open chat" in error
    ):
        return "chat_open_failed"
    if error in {
        "chat_not_ready",
        "send_button_not_found",
        "send_click_ignored",
        "send_verify_timeout",
        "sent_text_mismatch",
        "send_not_verified",
        "send_failed",
    }:
        return error
    if error in {"input_not_found", "input_insert_timeout", "message_insert_failed"}:
        return error
    if error == "chat_input_not_found" or "input" in error:
        return "input_not_found"
    return "send_failed"


def _translation_text_for_display(translation: TranslationResult) -> str:
    if not translation.explanation:
        return translation.translated_text
    return f"{translation.translated_text}\n{translation.explanation}"


_SUPPLIER_REQUEST_TOPICS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("moq", "minimum", "миним", "минимальный", "起订", "起批"), "最小起订量是多少？"),
    (("price", "tier", "10", "50", "100", "500", "цена", "прайс", "价格"), "10件/50件/100件/500件的价格分别是多少？"),
    (("photo", "photos", "picture", "фото", "real", "实拍"), "可以提供产品实拍图片吗？"),
    (("video", "видео", "视频"), "可以提供产品视频吗？"),
    (("material", "материал", "材质"), "产品材质是什么？"),
    (("color", "size", "цвет", "размер", "颜色", "尺寸"), "有哪些颜色和尺寸可以选择？"),
    (("weight", "вес", "单重", "重量"), "单个产品重量是多少？"),
    (("carton", "box", "короб", "箱", "外箱"), "外箱尺寸、毛重和每箱数量分别是多少？"),
    (("pack", "упаков", "international", "shipping", "包装", "运输"), "可以做适合国际运输的安全包装吗？"),
    (("neutral", "brand", "no-brand", "бренд", "без бренда", "中性", "无品牌"), "可以做无品牌的中性包装吗？"),
    (("sample", "образец", "样品"), "可以先购买样品吗？样品价格是多少？"),
    (("defect", "quality", "брак", "дефект", "质量", "退换"), "如果产品有质量问题，可以如何处理？"),
    (("discount", "long-term", "cooperation", "скид", "合作", "优惠"), "如果长期合作，价格可以优惠吗？"),
)


def build_supplier_chinese_message(request_text: str) -> str:
    normalized = (request_text or "").strip().lower()
    questions: list[str] = []
    for markers, question in _SUPPLIER_REQUEST_TOPICS:
        if any(marker.lower() in normalized for marker in markers):
            questions.append(question)

    if not questions:
        questions = [
            "最小起订量是多少？",
            "10件/50件/100件/500件的价格分别是多少？",
            "可以提供产品实拍图片和视频吗？",
            "外箱尺寸、毛重和每箱数量分别是多少？",
            "可以做适合国际运输的安全包装吗？",
            "可以先购买样品吗？",
        ]

    lines = ["您好，我对这个产品感兴趣。麻烦您帮忙确认一下："]
    lines.extend(f"{index}. {question}" for index, question in enumerate(_unique_texts(questions), start=1))
    lines.append("谢谢。")
    return "\n".join(lines)


def _unique_texts(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result
