from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.config import settings
from app.services.supplier_chat.rate_limiter import SupplierChatRateLimiter, supplier_chat_rate_limiter


@dataclass(frozen=True, slots=True)
class SafeActionResult:
    allowed: bool
    reason: str | None = None


class SafeActionGuard:
    _BLOCKED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
        (re.compile(r"(payment promise|pay now|payment sent|предоплат|оплат|付款|支付|打款)", re.IGNORECASE), "нельзя обещать или отправлять оплату"),
        (re.compile(r"(confirm order|place order|order confirmation|заказ подтверждаю|подтверждаю заказ|确认订单|下单|提交订单)", re.IGNORECASE), "нельзя подтверждать заказ"),
        (re.compile(r"(delivery address|shipping address|change address|адрес доставки|收货地址|开户地址)", re.IGNORECASE), "нельзя отправлять или менять адрес доставки"),
        (re.compile(r"(password|login password|sms code|verification code|пароль|смс|код подтверждения|密码|验证码|短信)", re.IGNORECASE), "нельзя отправлять пароли, SMS-коды или данные аккаунта"),
        (re.compile(r"(bank card|credit card|card number|iban|swift|bank account|карта|банк|банковск|银行卡|银行账号)", re.IGNORECASE), "нельзя отправлять банковские или платежные данные"),
        (re.compile(r"(mass spam|bulk spam|спам|рассылка|群发)", re.IGNORECASE), "нельзя отправлять массовый спам"),
        (re.compile(r"(threat|abuse|угрож|оскорб|威胁|辱骂)", re.IGNORECASE), "сообщение похоже на угрозу или оскорбление"),
    )

    def __init__(self, rate_limiter: SupplierChatRateLimiter | None = None) -> None:
        self._rate_limiter = rate_limiter or supplier_chat_rate_limiter

    def validate_message_content(self, message_text: str) -> SafeActionResult:
        text = (message_text or "").strip()
        if not text:
            return SafeActionResult(False, "сообщение пустое")

        if len(text) > 1200:
            return SafeActionResult(False, "сообщение слишком длинное")

        for pattern, reason in self._BLOCKED_PATTERNS:
            if pattern.search(text):
                return SafeActionResult(False, reason)

        return SafeActionResult(True)

    def validate_send(
        self,
        *,
        telegram_id: int,
        supplier_key: str,
        message_text: str,
        auto_send: bool,
        user_auto_send_enabled: bool,
        user_approved: bool = False,
        ignore_dry_run: bool = False,
    ) -> SafeActionResult:
        content = self.validate_message_content(message_text)
        if not content.allowed:
            return content

        if settings.dry_run_1688_chat and not ignore_dry_run:
            return SafeActionResult(False, "включен DRY_RUN_1688_CHAT: финальная кнопка Send не нажимается")

        if auto_send:
            if not settings.auto_send_1688_messages:
                return SafeActionResult(False, "AUTO_SEND_1688_MESSAGES выключен")
            if not user_auto_send_enabled:
                return SafeActionResult(False, "автоотправка выключена для этого пользователя")
        elif not user_approved:
            return SafeActionResult(False, "нужно подтверждение пользователя перед отправкой")

        limit = self._rate_limiter.check(telegram_id=telegram_id, supplier_key=supplier_key)
        if not limit.allowed:
            return SafeActionResult(False, limit.reason)

        return SafeActionResult(True)

    def record_sent(self, *, telegram_id: int, supplier_key: str) -> None:
        self._rate_limiter.record_sent(telegram_id=telegram_id, supplier_key=supplier_key)
