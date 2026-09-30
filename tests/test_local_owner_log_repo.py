from __future__ import annotations

from app.storage.local_owner_log_repo import LocalOwnerLogRepository


def test_local_owner_log_repo_creates_exports_and_sanitizes(tmp_path) -> None:
    repo = LocalOwnerLogRepository(
        db_path=tmp_path / "data" / "local_owner_logs.db",
        exports_dir=tmp_path / "exports",
    )

    repo.save_audit_log(
        telegram_user_id=42,
        telegram_username="owner",
        event_type="supplier_send_message",
        feature="supplier_chat",
        command="/supplier_send_message",
        status="blocked",
        safe_guard_result="blocked",
        sanitized_message="token=abcdefghijklmnopqrstuvwxyz1234567890",
        metadata={"password": "secret"},
    )
    repo.save_supplier_conversation(
        telegram_user_id=42,
        supplier_url="https://detail.1688.com/offer/123.html",
        supplier_message_original="password=secret",
        generated_chinese_reply="您好，请问MOQ是多少？",
        risk_level="LOW",
        next_step="manual",
    )

    rows = repo.get_recent_audit_logs(limit=10)
    assert rows[0]["event_type"] == "supplier_send_message"
    assert "abcdefghijklmnopqrstuvwxyz" not in rows[0]["sanitized_message"]
    assert "secret" not in rows[0]["metadata_json"]

    stats = repo.get_stats()
    assert stats.total_logs == 1
    assert stats.total_supplier_conversations == 1
    assert stats.blocked_actions_today == 1

    audit_export = repo.export_audit_logs_csv()
    chat_export = repo.export_supplier_conversations_csv()

    assert audit_export.exists()
    assert chat_export.exists()
    assert audit_export.read_bytes().startswith(b"\xef\xbb\xbf")
    assert chat_export.read_bytes().startswith(b"\xef\xbb\xbf")
