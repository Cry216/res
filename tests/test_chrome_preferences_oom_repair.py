from __future__ import annotations

import hashlib
import os
import tracemalloc
from pathlib import Path

import pytest

from app.browser import hello_1688
from app.browser.profile_preferences_sanity import (
    MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES,
    MAX_PREFERENCES_BYTES,
    check_profile_preferences,
)
from scripts.commercial.repair_chrome_preferences_description import (
    RepairError,
    _print_inspection,
    fingerprint_preserved_profile_artifacts,
    inspect_preferences,
    repair_preferences,
    rollback_preferences,
    validate_repaired_preferences,
)
EXTENSION_ID = b"abcdefghijklmnopabcdefghijklmnop"
EXTENSION_FINGERPRINT = hashlib.sha256(EXTENSION_ID).hexdigest()
INSTALL_PATH = EXTENSION_ID + b"/1.0.0_0"
SOURCE_DESCRIPTION_TOKEN = b'"Legitimate installed description"'


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _fixture_parts() -> tuple[bytes, bytes]:
    prefix = (
        b'{"profile":{"content_settings":{"exceptions":{"cookies":'
        b'{"preserved":"yes"}}}},"extensions":{"settings":{"'
        + EXTENSION_ID
        + b'":{"location":1,"path":"'
        + INSTALL_PATH
        + b'","manifest":{"name":"Fixture","description":"'
    )
    suffix = (
        b'","version":"1.0.0"},"state":1}}},"protection":{"macs":'
        b'{"extensions":{"settings":{"'
        + EXTENSION_ID
        + b'":"preserved-mac"}}}},"unrelated":"preserved"}'
    )
    return prefix, suffix


def _write_preferences(
    profile_dir: Path,
    *,
    description_bytes: int = MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES + 17,
) -> tuple[Path, bytes, bytes]:
    profile_dir.mkdir(parents=True, exist_ok=True)
    preferences = profile_dir / "Preferences"
    prefix, suffix = _fixture_parts()
    with preferences.open("wb") as handle:
        handle.write(prefix)
        chunk = b"x" * (1024 * 1024)
        remaining = description_bytes
        while remaining:
            block = chunk[: min(len(chunk), remaining)]
            handle.write(block)
            remaining -= len(block)
        handle.write(suffix)
    return preferences, prefix, suffix


def _write_source_manifest(profile_dir: Path) -> Path:
    manifest = profile_dir / "Extensions" / EXTENSION_ID.decode("ascii") / "1.0.0_0" / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_bytes(
        b'{"name":"Fixture","version":"1.0.0","manifest_version":3,'
        b'"description":' + SOURCE_DESCRIPTION_TOKEN + b"}"
    )
    return manifest


def _profile_with_source(tmp_path: Path) -> tuple[Path, Path, Path, bytes, bytes]:
    user_data_dir = tmp_path / "client_42"
    profile_dir = user_data_dir / "Default"
    preferences, prefix, suffix = _write_preferences(profile_dir)
    manifest = _write_source_manifest(profile_dir)
    return user_data_dir, profile_dir, preferences, prefix, suffix


def _repair_kwargs(profile_dir: Path, preferences: Path) -> dict[str, int | str]:
    inspection = inspect_preferences(profile_dir, preferences, _sha256(preferences))
    return {
        "expected_preferences_bytes": inspection.preferences_bytes,
        "expected_extension_location": inspection.extension_location or 0,
        "expected_extension_path_fingerprint": (
            inspection.extension_path_fingerprint or "0" * 64
        ),
        "expected_description_start": inspection.target.description_start,
        "expected_description_end": inspection.target.description_end,
        "expected_description_payload_bytes": (
            inspection.target.description_payload_bytes
        ),
        "expected_source_manifest_sha256": (
            inspection.source_manifest_sha256 or "0" * 64
        ),
        "expected_source_description_fingerprint": (
            inspection.source_description_fingerprint or "0" * 64
        ),
    }


def test_inspection_fingerprints_extension_and_proves_installed_manifest_description(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)

    inspection = inspect_preferences(profile_dir, preferences, _sha256(preferences))
    _print_inspection(inspection)
    output = capsys.readouterr().out

    assert inspection.target.extension_fingerprint == EXTENSION_FINGERPRINT
    assert inspection.extension_location == 1
    assert inspection.extension_location_label == "internal"
    assert inspection.source_manifest_exists is True
    assert inspection.source_manifest_trusted is True
    assert inspection.source_description_token == SOURCE_DESCRIPTION_TOKEN
    assert inspection.source_description_characters == 32
    assert inspection.source_description_proven_clean is True
    assert EXTENSION_ID.decode("ascii") not in output
    assert SOURCE_DESCRIPTION_TOKEN.decode("ascii").strip('"') not in output
    assert f"extension_id_sha256={EXTENSION_FINGERPRINT}" in output


def test_repair_changes_only_description_and_preserves_profile_artifacts(tmp_path: Path) -> None:
    user_data, profile_dir, preferences, prefix, suffix = _profile_with_source(tmp_path)
    local_state = user_data / "Local State"
    cookies = profile_dir / "Cookies"
    site_storage = profile_dir / "Local Storage" / "leveldb" / "000003.log"
    local_state.write_bytes(b"local-state-preserved")
    cookies.write_bytes(b"cookies-preserved")
    site_storage.parent.mkdir(parents=True)
    site_storage.write_bytes(b"site-storage-preserved")
    preserved = {
        path: (_sha256(path), path.stat().st_size)
        for path in (local_state, cookies, site_storage, _write_source_manifest(profile_dir))
    }
    artifact_snapshot = fingerprint_preserved_profile_artifacts(profile_dir)
    source_bytes = preferences.read_bytes()
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    backup = profile_dir / f"Preferences.pre-repair.{source_sha256}.bak"

    result = repair_preferences(
        profile_dir,
        preferences,
        source_sha256,
        EXTENSION_FINGERPRINT,
        backup,
        **_repair_kwargs(profile_dir, preferences),
    )

    assert backup.read_bytes() == source_bytes
    assert preferences.read_bytes() == prefix[:-1] + SOURCE_DESCRIPTION_TOKEN + suffix[1:]
    assert result.backup_sha256 == source_sha256
    assert result.repaired_sha256 == _sha256(preferences)
    assert result.removed_bytes == len(source_bytes) - preferences.stat().st_size
    validation = validate_repaired_preferences(
        preferences,
        result.repaired_sha256,
        result.repaired_bytes,
        EXTENSION_FINGERPRINT,
        result.replacement_description_sha256,
    )
    assert validation.pathological_description_count == 0
    assert validation.replacement_description_sha256 == hashlib.sha256(
        SOURCE_DESCRIPTION_TOKEN
    ).hexdigest()
    for path, expected in preserved.items():
        assert (_sha256(path), path.stat().st_size) == expected
    assert fingerprint_preserved_profile_artifacts(profile_dir) == artifact_snapshot
    assert b'"preserved-mac"' in preferences.read_bytes()
    assert b'"unrelated":"preserved"' in preferences.read_bytes()


def test_wrong_preferences_sha_aborts_before_backup_or_change(tmp_path: Path) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    before = _sha256(preferences)
    backup = profile_dir / "Preferences.backup"

    with pytest.raises(Exception, match="sha256_mismatch"):
        repair_preferences(
            profile_dir,
            preferences,
            "0" * 64,
            EXTENSION_FINGERPRINT,
            backup,
            **_repair_kwargs(profile_dir, preferences),
        )

    assert _sha256(preferences) == before
    assert not backup.exists()


def test_wrong_extension_fingerprint_aborts_before_backup(tmp_path: Path) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    backup = profile_dir / "Preferences.backup"

    with pytest.raises(RepairError, match="extension_fingerprint_mismatch"):
        repair_preferences(
            profile_dir,
            preferences,
            _sha256(preferences),
            "f" * 64,
            backup,
            **_repair_kwargs(profile_dir, preferences),
        )

    assert not backup.exists()


@pytest.mark.parametrize(
    ("field", "replacement", "reason"),
    (
        ("expected_preferences_bytes", lambda value: int(value) + 1, "preferences_bytes_mismatch"),
        ("expected_extension_location", lambda value: int(value) + 1, "extension_location_mismatch"),
        ("expected_extension_path_fingerprint", lambda _value: "f" * 64, "extension_path_fingerprint_mismatch"),
        ("expected_description_start", lambda value: int(value) + 1, "description_start_mismatch"),
        ("expected_description_end", lambda value: int(value) + 1, "description_end_mismatch"),
        ("expected_description_payload_bytes", lambda value: int(value) + 1, "description_payload_bytes_mismatch"),
        ("expected_source_manifest_sha256", lambda _value: "f" * 64, "source_manifest_sha256_mismatch"),
        ("expected_source_description_fingerprint", lambda _value: "f" * 64, "source_description_sha256_mismatch"),
    ),
)
def test_wrong_inspected_artifact_metadata_aborts_before_backup(
    tmp_path: Path,
    field: str,
    replacement: object,
    reason: str,
) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    source_sha256 = _sha256(preferences)
    kwargs = _repair_kwargs(profile_dir, preferences)
    kwargs[field] = replacement(kwargs[field])  # type: ignore[operator]
    backup = profile_dir / "Preferences.backup"

    with pytest.raises(RepairError, match=reason):
        repair_preferences(
            profile_dir,
            preferences,
            source_sha256,
            EXTENSION_FINGERPRINT,
            backup,
            **kwargs,
        )

    assert _sha256(preferences) == source_sha256
    assert not backup.exists()


def test_atomic_replace_failure_leaves_source_and_exact_backup(tmp_path: Path) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    source = preferences.read_bytes()
    source_sha256 = hashlib.sha256(source).hexdigest()
    backup = profile_dir / "Preferences.backup"

    def fail_replace(_source: Path, _destination: Path) -> None:
        raise OSError("simulated_atomic_replace_failure")

    with pytest.raises(OSError, match="simulated_atomic_replace_failure"):
        repair_preferences(
            profile_dir,
            preferences,
            source_sha256,
            EXTENSION_FINGERPRINT,
            backup,
            **_repair_kwargs(profile_dir, preferences),
            replace_func=fail_replace,
        )

    assert preferences.read_bytes() == source
    assert backup.read_bytes() == source
    assert list(profile_dir.glob(".Preferences.repair-*.tmp")) == []


def test_exact_rollback_restores_original_preferences(tmp_path: Path) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    source_sha256 = _sha256(preferences)
    backup = profile_dir / "Preferences.backup"
    result = repair_preferences(
        profile_dir,
        preferences,
        source_sha256,
        EXTENSION_FINGERPRINT,
        backup,
        **_repair_kwargs(profile_dir, preferences),
    )

    restored = rollback_preferences(
        preferences,
        result.repaired_sha256,
        backup,
        source_sha256,
    )

    assert restored == source_sha256
    assert _sha256(preferences) == source_sha256


def test_untrusted_installed_manifest_path_fails_closed(tmp_path: Path) -> None:
    _user_data, profile_dir, preferences, _prefix, _suffix = _profile_with_source(tmp_path)
    data = preferences.read_bytes().replace(INSTALL_PATH, b"../outside/1.0.0_0")
    preferences.write_bytes(data)
    backup = profile_dir / "Preferences.backup"

    inspection = inspect_preferences(profile_dir, preferences, _sha256(preferences))
    assert inspection.source_manifest_trusted is False
    with pytest.raises(RepairError, match="clean_source_manifest_description_not_proven"):
        repair_preferences(
            profile_dir,
            preferences,
            _sha256(preferences),
            EXTENSION_FINGERPRINT,
            backup,
            **_repair_kwargs(profile_dir, preferences),
        )
    assert not backup.exists()


def test_128mb_pathological_string_repair_has_bounded_python_heap(tmp_path: Path) -> None:
    profile_dir = tmp_path / "client_42" / "Default"
    preferences, _prefix, _suffix = _write_preferences(
        profile_dir,
        description_bytes=128 * 1024 * 1024 + 31,
    )
    _write_source_manifest(profile_dir)
    expected_sha256 = _sha256(preferences)
    kwargs = _repair_kwargs(profile_dir, preferences)
    backup = profile_dir / "Preferences.backup"

    tracemalloc.start()
    try:
        result = repair_preferences(
            profile_dir,
            preferences,
            expected_sha256,
            EXTENSION_FINGERPRINT,
            backup,
            **kwargs,
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.backup_sha256 == expected_sha256
    assert result.replacement_description_sha256 == hashlib.sha256(
        SOURCE_DESCRIPTION_TOKEN
    ).hexdigest()
    assert preferences.stat().st_size < 64 * 1024
    assert peak < 16 * 1024 * 1024


def test_clean_profile_guard_is_read_only_noop(tmp_path: Path) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    profile_dir.mkdir(parents=True)
    preferences = profile_dir / "Preferences"
    preferences.write_bytes(b'{"extensions":{"settings":{}},"preserved":"yes"}')
    before = (preferences.read_bytes(), preferences.stat().st_mtime_ns)

    first = check_profile_preferences(user_data, "Default")
    second = check_profile_preferences(user_data, "Default")

    assert first.safe is True and first.reason == "preferences_sane"
    assert second == first
    assert (preferences.read_bytes(), preferences.stat().st_mtime_ns) == before


def test_guard_blocks_absurd_description_below_file_size_limit(tmp_path: Path) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    preferences, _prefix, _suffix = _write_preferences(
        profile_dir,
        description_bytes=MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES,
    )
    before = _sha256(preferences)

    result = check_profile_preferences(user_data, "Default")

    assert result.safe is False
    assert result.reason == "extension_description_limit_exceeded"
    assert result.maximum_extension_description_payload_bytes == MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES
    assert _sha256(preferences) == before


def test_guard_does_not_confuse_unrelated_description_with_extension_manifest(tmp_path: Path) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    profile_dir.mkdir(parents=True)
    preferences = profile_dir / "Preferences"
    preferences.write_bytes(
        b'{"description":"' + b"x" * (MAX_EXTENSION_DESCRIPTION_PAYLOAD_BYTES + 1) + b'"}'
    )

    result = check_profile_preferences(user_data, "Default")

    assert result.safe is True
    assert result.maximum_extension_description_payload_bytes == 0


def test_guard_blocks_oversized_preferences_without_reading_contents(tmp_path: Path) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    profile_dir.mkdir(parents=True)
    preferences = profile_dir / "Preferences"
    with preferences.open("wb") as handle:
        handle.seek(MAX_PREFERENCES_BYTES)
        handle.write(b"x")

    result = check_profile_preferences(user_data, "Default")

    assert result.safe is False
    assert result.reason == "preferences_size_limit_exceeded"
    assert result.preferences_bytes == MAX_PREFERENCES_BYTES + 1


def test_persistent_uc_startup_guard_blocks_before_browser_or_lock_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    profile_dir.mkdir(parents=True)
    preferences = profile_dir / "Preferences"
    with preferences.open("wb") as handle:
        handle.seek(MAX_PREFERENCES_BYTES)
        handle.write(b"x")

    monkeypatch.setattr(
        hello_1688,
        "_browser_profile_busy_state",
        lambda *_args: (_ for _ in ()).throw(AssertionError("profile cleanup must not run")),
    )
    monkeypatch.setattr(
        hello_1688,
        "uc",
        object(),
    )

    for _attempt in range(2):
        result = hello_1688._start_uc_driver_with_startup_retry(
            str(user_data),
            headless=False,
            visible_debug=False,
            startup_context="test_recurrence_guard",
        )
        assert result.driver is None
        assert result.failure is not None
        assert result.failure.final_result == "browser_start_failed"
        assert result.failure.reason == "profile_preferences_unsafe"
        assert result.failure.startup_attempts == ()


def test_guard_leaves_auth_and_storage_artifacts_untouched(tmp_path: Path) -> None:
    user_data = tmp_path / "client_42"
    profile_dir = user_data / "Default"
    preferences, _prefix, _suffix = _write_preferences(profile_dir)
    artifacts = {
        user_data / "Local State": b"local-state",
        profile_dir / "Cookies": b"cookies",
        profile_dir / "Local Storage" / "leveldb" / "000003.log": b"site-storage",
    }
    for path, content in artifacts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    before = {path: _sha256(path) for path in (preferences, *artifacts)}

    result = check_profile_preferences(user_data, "Default")

    assert result.safe is False
    assert {path: _sha256(path) for path in before} == before
