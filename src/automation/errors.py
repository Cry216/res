from __future__ import annotations

class ChatAutomationError(Exception):
    """Base exception for all chat automation errors."""
    pass

class ManualHandoffRequiredError(ChatAutomationError):
    """Raised when manual handoff is required (e.g. login or captcha page detected)."""
    pass

class ChatInputNotFoundError(ChatAutomationError):
    """Raised when the chat input field cannot be found on the page or frames."""
    pass

class MessageComposeError(ChatAutomationError):
    """Raised when writing the message text to input or verification fails."""
    pass
