from app.services.gemini_models import gemini_model_candidates


def test_gemini_model_candidates_use_current_default_and_fallbacks() -> None:
    assert gemini_model_candidates(None) == (
        "gemini-2.5-flash",
        "gemini-3.5-flash",
        "gemini-flash-latest",
    )


def test_gemini_model_candidates_normalize_models_prefix_and_dedupe() -> None:
    assert gemini_model_candidates(
        "models/gemini-1.5-flash",
        "gemini-2.5-flash, models/gemini-2.5-flash, gemini-flash-latest",
    ) == (
        "gemini-1.5-flash",
        "gemini-2.5-flash",
        "gemini-flash-latest",
    )
