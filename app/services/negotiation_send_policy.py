from __future__ import annotations

from dataclasses import dataclass


MANUAL = "manual"
ASSISTED = "assisted"
AUTOPILOT = "autopilot"
VALID_AUTONOMY_MODES = frozenset({MANUAL, ASSISTED, AUTOPILOT})


@dataclass(frozen=True, slots=True)
class AutonomyModeResolution:
    mode: str
    source: str
    fell_back_to_manual: bool = False


@dataclass(frozen=True, slots=True)
class SendPolicyDecision:
    status: str
    effective_mode: str
    approval_required: bool
    auto_authorized: bool
    reason: str


def normalize_autonomy_mode(value: object) -> str:
    normalized = str(value or "").strip().casefold()
    return normalized if normalized in VALID_AUTONOMY_MODES else MANUAL


def resolve_effective_autonomy_mode(
    *,
    user_default_mode: object,
    task_override_mode: object | None,
) -> AutonomyModeResolution:
    override_text = str(task_override_mode or "").strip().casefold()
    if override_text in VALID_AUTONOMY_MODES:
        return AutonomyModeResolution(mode=override_text, source="task_override")
    if task_override_mode not in (None, ""):
        return AutonomyModeResolution(mode=MANUAL, source="invalid_task_override", fell_back_to_manual=True)

    user_text = str(user_default_mode or "").strip().casefold()
    if user_text in VALID_AUTONOMY_MODES:
        return AutonomyModeResolution(mode=user_text, source="user_default")
    return AutonomyModeResolution(mode=MANUAL, source="default", fell_back_to_manual=True)


def evaluate_1688_send_policy(
    *,
    user_default_mode: object,
    task_override_mode: object | None,
    is_auto_send: bool,
) -> SendPolicyDecision:
    resolution = resolve_effective_autonomy_mode(
        user_default_mode=user_default_mode,
        task_override_mode=task_override_mode,
    )
    if is_auto_send:
        return SendPolicyDecision(
            status="approval_required",
            effective_mode=resolution.mode,
            approval_required=True,
            auto_authorized=False,
            reason="automatic sending is disabled until a tested risk policy is available",
        )
    return SendPolicyDecision(
        status="approval_required",
        effective_mode=resolution.mode,
        approval_required=True,
        auto_authorized=False,
        reason="an explicit approval bound to the current draft is required",
    )
