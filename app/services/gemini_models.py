from __future__ import annotations

from collections.abc import Iterable

DEFAULT_GEMINI_FLASH_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash", "gemini-flash-latest")


def gemini_model_candidates(
    configured_model: str | None,
    fallback_models: str | None = None,
    *,
    default_model: str = DEFAULT_GEMINI_FLASH_MODEL,
    default_fallbacks: Iterable[str] = DEFAULT_GEMINI_FALLBACK_MODELS,
) -> tuple[str, ...]:
    values = [configured_model or default_model]
    values.extend(fallback_models.split(",") if fallback_models else default_fallbacks)

    candidates: list[str] = []
    for value in values:
        model = (value or "").strip()
        if model.startswith("models/"):
            model = model.removeprefix("models/").strip()
        if model and model not in candidates:
            candidates.append(model)

    return tuple(candidates) or (default_model,)
