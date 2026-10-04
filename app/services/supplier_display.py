"""Display-only helpers for seller identity surfaces (burn-in-hf3).

The raw chat-URL login carries the 1688 siteid prefix (cnalichn若伦箱包工厂).
Phase 2D already collapses that prefix for identity matching; this module
applies the same collapse at client display time only.  Stored identities
stay untouched.
"""

from __future__ import annotations

_SITEID_DISPLAY_PREFIXES = ("cnalichn",)


def supplier_display_name(value: object) -> str:
    """Strip the siteid login prefix for display; the client sees the bare nick."""

    text = str(value or "").strip()
    for prefix in _SITEID_DISPLAY_PREFIXES:
        if text.casefold().startswith(prefix) and len(text) > len(prefix):
            stripped = text[len(prefix):].strip()
            if stripped:
                return stripped
    return text
