from __future__ import annotations

from app.services.security.sanitizer import REDACTED, sanitize_metadata, sanitize_text


def test_sanitizer_masks_tokens_cookies_passwords_and_sms_codes() -> None:
    text = (
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456 "
        "Cookie: sessionid=secret-cookie "
        "password=super-secret "
        "sms code 123456 "
        "api_key=sk-abcdefghijklmnopqrstuvwxyz123456"
    )

    sanitized = sanitize_text(text)

    assert sanitized is not None
    assert REDACTED in sanitized
    assert "abcdefghijklmnopqrstuvwxyz123456" not in sanitized
    assert "secret-cookie" not in sanitized
    assert "super-secret" not in sanitized
    assert "123456" not in sanitized


def test_sanitize_metadata_redacts_sensitive_keys_recursively() -> None:
    metadata = sanitize_metadata(
        {
            "token": "secret-token-value",
            "safe": {"cookie": "session=secret", "status": "ok"},
        }
    )

    assert metadata["token"] == REDACTED
    assert metadata["safe"]["cookie"] == REDACTED
    assert metadata["safe"]["status"] == "ok"
