"""Phase burn-in-hf2 guardrail: auth-link statuses stay human Russian.

Before burn-in-hf2 the /1688_status auth-link statuses were double-encoded
(mojibake, e.g. "РёС" sequences).  Keeps mojibake markers out of the
negotiation module and pins the fixed human-Russian status literals.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MOJIBAKE_MARKERS = (
    "РёС",
    "РѕС‚РѕР·РІР°РЅР°",
    "РѕС€РёР±РєР°",
    "РёСЃРїРѕР»СЊР·РѕРІР°РЅР°",
)

FIXED_STATUS_LABELS = (
    '"истекла"',
    '"отозвана"',
    '"ошибка"',
    '"использована"',
    'f"активна до {expires_at}"',
    '"активна"',
)


def test_negotiation_1688_has_no_mojibake_markers() -> None:
    source = (ROOT / "app/bot/negotiation_1688.py").read_text(encoding="utf-8")
    for marker in MOJIBAKE_MARKERS:
        assert marker not in source, f"mojibake marker leaked: {marker!r}"


def test_auth_link_statuses_are_human_russian() -> None:
    source = (ROOT / "app/bot/negotiation_1688.py").read_text(encoding="utf-8")
    for label in FIXED_STATUS_LABELS:
        assert label in source, f"fixed status label missing: {label!r}"
