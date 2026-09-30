from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

from scripts.commercial.inspect_chrome_preferences_pathology import (
    REQUIRED_PREFERENCES_SHA256,
    InspectionError,
    _verify_exact_production_artifact,
    inspect_preferences,
    print_inspection,
)
from scripts.commercial.scan_chrome_preferences_raw import (
    PATHOLOGICAL_DESCRIPTION_BYTES,
)


EXTENSION_ID = b"abcdefghijklmnopabcdefghijklmnop"
EXTENSION_FINGERPRINT = hashlib.sha256(EXTENSION_ID).hexdigest()
SOURCE_DESCRIPTION = b'"A clean installed description"'


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _profile(tmp_path: Path, *, source_manifest: bool = True) -> tuple[Path, Path]:
    profile = tmp_path / "browser_profiles" / "client_42" / "Default"
    profile.mkdir(parents=True)
    extension_path = EXTENSION_ID + b"/1.0.0_0"
    preferences = profile / "Preferences"
    with preferences.open("wb") as handle:
        handle.write(
            b'{"extensions":{"settings":{"'
            + EXTENSION_ID
            + b'":{"location":1,"path":"'
            + extension_path
            + b'","manifest":{"description":"'
        )
        handle.write(b"x" * PATHOLOGICAL_DESCRIPTION_BYTES)
        handle.write(
            b'","name":"Fixture"}}}},"protection":{"macs":'
            b'{"extensions":{"settings":{"'
            + EXTENSION_ID
            + b'":"do-not-print-or-change"}}}}}'
        )
    if source_manifest:
        manifest = profile / "Extensions" / EXTENSION_ID.decode() / "1.0.0_0" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(
            b'{"name":"Fixture","manifest_version":3,"version":"1.0.0",'
            b'"description":' + SOURCE_DESCRIPTION + b"}"
        )
    return profile, preferences


def test_inspect_only_output_is_bounded_and_redacted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    profile, preferences = _profile(tmp_path)

    inspection = inspect_preferences(profile, preferences, _sha256(preferences))
    print_inspection(inspection)
    output = capsys.readouterr().out

    keys = {line.split("=", 1)[0] for line in output.splitlines()}
    assert keys == {
        "INSPECTION_COMPLETE",
        "extension_id_sha256",
        "extension_location_type",
        "extension_location_code",
        "extension_path_sha256",
        "source_manifest_exists",
        "source_manifest_trusted",
        "source_manifest_bytes",
        "source_manifest_sha256",
        "source_description_payload_bytes",
        "source_description_characters",
        "source_description_sha256",
        "source_description_proven_clean",
        "pathological_description_start",
        "pathological_description_end",
        "pathological_description_span_bytes",
        "pathological_description_payload_bytes",
    }
    assert f"extension_id_sha256={EXTENSION_FINGERPRINT}" in output
    assert "extension_location_type=internal" in output
    assert "source_manifest_exists=true" in output
    assert "source_manifest_trusted=true" in output
    assert "source_description_proven_clean=true" in output
    assert EXTENSION_ID.decode() not in output
    assert SOURCE_DESCRIPTION.decode().strip('"') not in output
    assert "do-not-print-or-change" not in output


def test_inspect_only_missing_source_manifest_reports_no_clean_replacement(
    tmp_path: Path,
) -> None:
    profile, preferences = _profile(tmp_path, source_manifest=False)

    inspection = inspect_preferences(profile, preferences, _sha256(preferences))

    assert inspection.source_manifest_exists is False
    assert inspection.source_manifest_sha256 is None
    assert inspection.source_description_proven_clean is False


def test_production_entrypoint_aborts_before_scan_on_wrong_sha_or_size(tmp_path: Path) -> None:
    preferences = tmp_path / "Preferences"
    preferences.write_bytes(b"{}")

    with pytest.raises(InspectionError, match="sha256_not_allowlisted"):
        _verify_exact_production_artifact(preferences, "0" * 64)
    with pytest.raises(InspectionError, match="preferences_size_mismatch"):
        _verify_exact_production_artifact(preferences, REQUIRED_PREFERENCES_SHA256)


def test_two_file_staged_bundle_has_no_application_or_repair_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_root = Path(__file__).resolve().parents[1] / "scripts" / "commercial"
    stage = tmp_path / "staged-inspect-only"
    stage.mkdir()
    names = (
        "scan_chrome_preferences_raw.py",
        "inspect_chrome_preferences_pathology.py",
    )
    for name in names:
        shutil.copy2(source_root / name, stage / name)
    inspector_source = (stage / names[1]).read_text(encoding="utf-8")
    scanner_source = (stage / names[0]).read_text(encoding="utf-8")
    combined = inspector_source + scanner_source

    assert "app." not in combined
    assert "repair_chrome_preferences" not in combined
    assert "os.O_WRONLY" not in combined
    assert "os.replace" not in combined
    assert ".unlink(" not in combined

    monkeypatch.syspath_prepend(str(stage))
    sys.modules.pop("scan_chrome_preferences_raw", None)
    spec = importlib.util.spec_from_file_location("staged_inspector", stage / names[1])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        assert callable(module.inspect_preferences)
    finally:
        sys.modules.pop(spec.name, None)


def test_two_file_staged_repair_bundle_imports_without_application_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_root = Path(__file__).resolve().parents[1] / "scripts" / "commercial"
    stage = tmp_path / "staged-repair"
    stage.mkdir()
    names = (
        "scan_chrome_preferences_raw.py",
        "repair_chrome_preferences_description.py",
    )
    for name in names:
        shutil.copy2(source_root / name, stage / name)
    combined = "".join(
        (stage / name).read_text(encoding="utf-8") for name in names
    )

    assert "from app." not in combined
    monkeypatch.syspath_prepend(str(stage))
    sys.modules.pop("scan_chrome_preferences_raw", None)
    spec = importlib.util.spec_from_file_location("staged_repair", stage / names[1])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        assert callable(module.repair_preferences)
        assert callable(module.validate_repaired_preferences)
        assert callable(module.rollback_preferences)
    finally:
        sys.modules.pop(spec.name, None)
        sys.modules.pop("scan_chrome_preferences_raw", None)
