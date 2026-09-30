from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class SupplierChatState:
    status: str = "stopped"
    supplier_url: str | None = None
    supplier_id: str | None = None
    auto_send_enabled: bool = False
    pending_reply: str | None = None
    pending_supplier_url: str | None = None
    pending_supplier_id: str | None = None
    pending_source_message: str | None = None


class SupplierChatStateService:
    def __init__(self) -> None:
        self._states: dict[int, SupplierChatState] = {}

    def get_state(self, telegram_id: int) -> SupplierChatState:
        state = self._states.get(telegram_id)
        if state is None:
            state = SupplierChatState()
            self._states[telegram_id] = state
        return state

    def start(self, telegram_id: int, supplier_url: str | None = None, supplier_id: str | None = None) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.status = "active"
        if supplier_url:
            state.supplier_url = supplier_url
        if supplier_id:
            state.supplier_id = supplier_id
        return state

    def pause(self, telegram_id: int) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.status = "paused"
        return state

    def resume(self, telegram_id: int) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.status = "active"
        return state

    def stop(self, telegram_id: int) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.status = "stopped"
        state.pending_reply = None
        state.pending_supplier_url = None
        state.pending_supplier_id = None
        state.pending_source_message = None
        return state

    def set_auto_send(self, telegram_id: int, enabled: bool) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.auto_send_enabled = enabled
        return state

    def remember_pending_reply(
        self,
        telegram_id: int,
        *,
        reply: str,
        supplier_url: str | None,
        supplier_id: str | None,
        source_message: str | None,
    ) -> SupplierChatState:
        state = self.get_state(telegram_id)
        state.pending_reply = reply
        state.pending_supplier_url = supplier_url
        state.pending_supplier_id = supplier_id
        state.pending_source_message = source_message
        return state

    def clear_pending_reply(self, telegram_id: int) -> None:
        state = self.get_state(telegram_id)
        state.pending_reply = None
        state.pending_supplier_url = None
        state.pending_supplier_id = None
        state.pending_source_message = None

    def should_handle_text(self, telegram_id: int) -> bool:
        return self.get_state(telegram_id).status == "active"


supplier_chat_state_service = SupplierChatStateService()
