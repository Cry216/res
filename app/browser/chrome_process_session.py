from __future__ import annotations

import asyncio
import http.client
from ipaddress import ip_address
import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from os import getenv
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import quote, urlsplit

from websockets.sync.client import connect as _browser_cdp_websocket_connect

from app.browser.profile_identity import BrowserProfileIdentity


INTERACTIVE_1688_LANDING_URL = "https://www.1688.com/"
_DEVTOOLS_ACTIVE_PORT_FILE = "DevToolsActivePort"
_DEFAULT_PROFILE_OWNERSHIP_TIMEOUT_SECONDS = 20.0
_DEFAULT_DEVTOOLS_ACTIVE_PORT_TIMEOUT_SECONDS = 60.0
_DEFAULT_SHUTDOWN_WAIT_SECONDS = 5.0
PROCESS_TERMINATE_SIGNAL = 15
PROCESS_KILL_SIGNAL = 9
_DEVTOOLS_BROWSER_PATH = re.compile(
    r"/devtools/browser/"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_MAX_DEVTOOLS_VERSION_BYTES = 64 * 1024
_MAX_DEVTOOLS_TARGET_BYTES = 256 * 1024
_MAX_DEVTOOLS_TARGETS = 256
_DEVTOOLS_TARGET_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_LANDING_TARGET_READINESS_TIMEOUT_SECONDS = 20.0
_LANDING_TARGET_RETRY_DELAY_SECONDS = 0.25
_LANDING_TARGET_MAX_RETRIES = 80
_LANDING_TARGET_CDP_ACTIVATION_TIMEOUT_SECONDS = 15.0
_MAX_LANDING_TARGET_CDP_MESSAGE_BYTES = 64 * 1024


class ChromeProcessSessionError(RuntimeError):
    """Raised when an externally-owned interactive Chrome session is unsafe."""

    def __init__(
        self,
        reason: str,
        *,
        process_state: str | None = None,
        devtools_file_state: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.process_state = process_state
        self.devtools_file_state = devtools_file_state


class _LandingTargetReadinessError(ChromeProcessSessionError):
    def __init__(
        self,
        reason: str,
        *,
        operation: str,
        retry_count: int,
    ) -> None:
        super().__init__(reason)
        self.operation = operation
        self.retry_count = retry_count


class _LandingTargetReadinessResult(str):
    def __new__(
        cls,
        result: str,
        *,
        operation: str,
        retry_count: int,
        elapsed_bucket: str = "under_1s",
    ) -> _LandingTargetReadinessResult:
        instance = super().__new__(cls, result)
        instance.operation = operation
        instance.retry_count = retry_count
        instance.elapsed_bucket = elapsed_bucket
        return instance


@dataclass(frozen=True, slots=True)
class ChromeProcessRecord:
    process_id: int
    parent_process_id: int
    arguments: tuple[str, ...]
    start_token: str


@dataclass(frozen=True, slots=True)
class OwnedChromeProcess:
    process_id: int
    start_token: str


@dataclass(frozen=True, slots=True)
class DevToolsActivePortSnapshot:
    device: int
    inode: int
    modified_ns: int
    size: int
    mode: int
    content: bytes


@dataclass(frozen=True, slots=True)
class DevToolsEndpoint:
    port: int
    browser_path: str
    websocket_url: str
    file_snapshot: DevToolsActivePortSnapshot


@dataclass(frozen=True, slots=True)
class ChromeProcessShutdownResult:
    browser_close_succeeded: bool
    exact_owned_processes_before: int
    exact_owned_processes_after_graceful_close: int
    root_shutdown_requested: bool = False
    root_shutdown_request_succeeded: bool = False
    terminated_process_ids: tuple[int, ...] = ()
    killed_process_ids: tuple[int, ...] = ()
    remaining_owned_process_ids: tuple[int, ...] = ()
    root_process_reaped: bool = False
    root_process_reap_result_category: str = "unproven"

    @property
    def cleanup_succeeded(self) -> bool:
        return not self.remaining_owned_process_ids and self.root_process_reaped

    def as_diagnostics(self) -> dict[str, Any]:
        forced_ids = set(self.terminated_process_ids) | set(self.killed_process_ids)
        return {
            "driver_quit_succeeded": self.browser_close_succeeded,
            "root_shutdown_requested": self.root_shutdown_requested,
            "root_shutdown_request_succeeded": (
                self.root_shutdown_request_succeeded
            ),
            "exact_profile_processes_before": self.exact_owned_processes_before,
            "exact_profile_processes_after_graceful_quit": (
                self.exact_owned_processes_after_graceful_close
            ),
            "forced_termination_used": bool(forced_ids),
            "forced_terminated_process_count": len(forced_ids),
            "kill_escalation_used": bool(self.killed_process_ids),
            "lock_files_removed": 0,
            "root_popen_reaped": self.root_process_reaped,
            "root_popen_reap_result_category": (
                self.root_process_reap_result_category
            ),
            "cleanup_result_category": (
                "incomplete_cleanup"
                if self.remaining_owned_process_ids or not self.root_process_reaped
                else "forced_cleanup"
                if forced_ids
                else "graceful_cleanup"
            ),
        }


@dataclass(frozen=True, slots=True)
class _RootPopenReapResult:
    reaped: bool
    category: str


ProcessLauncher = Callable[[tuple[str, ...], Mapping[str, str]], Any]
ProcessSnapshotter = Callable[[], tuple[ChromeProcessRecord, ...]]
ProcessSignaler = Callable[[int, int], None]
PlaywrightStarter = Callable[[], Awaitable[Any]]
ListenerOwnershipProver = Callable[[int, set[OwnedChromeProcess]], bool]
JsonVersionFetcher = Callable[[int], Awaitable[Mapping[str, Any]]]
LandingTargetCdpOwnershipProver = Callable[[], None]
LandingTargetEnsurer = Callable[
    [int, str, str, LandingTargetCdpOwnershipProver],
    Awaitable[str],
]
RawChromeStartupObservabilityLogger = Callable[[str, dict[str, str]], None]

_RAW_CHROME_STARTUP_REASON_ALLOWLIST = frozenset(
    {
        "google_chrome_binary_invalid",
        "google_chrome_binary_not_found",
        "interactive_chrome_cdp_context_unavailable",
        "interactive_chrome_devtools_endpoint_timeout",
        "interactive_chrome_devtools_file_changed",
        "interactive_chrome_devtools_file_cleanup_failed",
        "interactive_chrome_display_missing",
        "interactive_chrome_exited_before_cdp_attach",
        "interactive_chrome_exited_before_ownership_proof",
        "interactive_chrome_landing_url_invalid",
        "interactive_chrome_landing_target_protocol_error",
        "interactive_chrome_landing_target_request_failed",
        "interactive_chrome_landing_target_validation_failed",
        "interactive_chrome_listener_ownership_lost",
        "interactive_chrome_listener_ownership_unproven",
        "interactive_chrome_profile_identity_invalid",
        "interactive_chrome_profile_ownership_unproven",
        "interactive_chrome_startup_cleanup_incomplete",
        "interactive_chrome_version_endpoint_invalid",
        "interactive_chrome_version_endpoint_unavailable",
        "interactive_chrome_version_websocket_invalid",
        "interactive_chrome_version_websocket_mismatch",
    }
)
_RAW_CHROME_STAGE_FALLBACK_REASON = {
    "chrome_binary": "raw_chrome_binary_failure",
    "subprocess_launch": "raw_chrome_process_launch_failure",
    "devtools_active_port": "raw_chrome_devtools_active_port_failure",
    "socket_ownership": "raw_chrome_socket_ownership_failure",
    "devtools_version": "raw_chrome_devtools_version_failure",
    "landing_target": "raw_chrome_landing_target_failure",
    "playwright_start": "raw_chrome_playwright_start_failure",
    "cdp_attach": "raw_chrome_cdp_attach_failure",
    "cdp_context": "raw_chrome_cdp_context_failure",
    "controlled_page": "raw_chrome_controlled_page_failure",
}
_DEVTOOLS_TIMEOUT_PROCESS_STATES = frozenset({"alive", "exited", "unknown"})
_DEVTOOLS_TIMEOUT_FILE_STATES = frozenset(
    {"absent_or_unreadable", "stale", "changed_invalid"}
)
_PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS = 150_000


@dataclass(slots=True)
class RawChromeOwnedSession:
    """One validated external Chrome process tree, with an optional controller."""

    identity: BrowserProfileIdentity
    command: tuple[str, ...]
    display: str
    devtools_endpoint: str | None
    process: Any
    _owned_processes: set[OwnedChromeProcess]
    _process_snapshotter: ProcessSnapshotter
    _process_signaler: ProcessSignaler
    _sleep: Callable[[float], Awaitable[None]]
    _clock: Callable[[], float]
    _shutdown_wait_seconds: float
    _observability_logger: RawChromeStartupObservabilityLogger | None = None
    human_verification_only: bool = False
    playwright: Any | None = None
    browser: Any | None = None
    page: Any | None = None
    _pending_playwright: Any | None = None
    _controller_attempt: object | None = None
    _close_result: ChromeProcessShutdownResult | None = None
    _close_task: asyncio.Task[ChromeProcessShutdownResult] | None = None

    async def screenshot(self) -> bytes | None:
        if self.page is None:
            raise ChromeProcessSessionError(
                "interactive_chrome_controller_unavailable"
            )
        value = await self.page.screenshot(type="png")
        return bytes(value) if value else None

    async def detach_controller(self) -> bool:
        """Disconnect a failed observer without closing the owned Chrome tree."""

        playwrights = _unique_controller_resources(
            self.playwright,
            self._pending_playwright,
        )
        self.page = None
        self.browser = None
        self.playwright = None
        self._pending_playwright = None
        self._controller_attempt = None
        detached = True
        for playwright in playwrights:
            detached = (
                await _run_optional_controller_cleanup(
                    playwright.stop(),
                    timeout_seconds=self._shutdown_wait_seconds,
                )
                and detached
            )
        return detached

    async def close(self) -> ChromeProcessShutdownResult:
        if self._close_result is not None and self._close_result.cleanup_succeeded:
            return self._close_result
        if self._close_task is None or self._close_task.done():
            self._close_task = asyncio.create_task(self._close_impl())

        cancelled = False
        while True:
            try:
                result = await asyncio.shield(self._close_task)
                break
            except asyncio.CancelledError:
                if self._close_task.done():
                    if self._close_task.cancelled():
                        raise
                    result = self._close_task.result()
                    cancelled = True
                    break
                # Finish exact owned-tree cleanup before honoring any number of
                # repeated cancellation requests from the broker/runtime.
                cancelled = True
                continue
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _close_impl(self) -> ChromeProcessShutdownResult:
        if self._close_result is not None and self._close_result.cleanup_succeeded:
            return self._close_result

        before_snapshot = self._process_snapshotter()
        self._owned_processes.update(
            _owned_process_tree(before_snapshot, int(self.process.pid))
        )
        before = _live_owned_processes(before_snapshot, self._owned_processes)
        browser = self.browser
        playwrights = _unique_controller_resources(
            self.playwright,
            self._pending_playwright,
        )
        self.page = None
        self.browser = None
        self.playwright = None
        self._pending_playwright = None
        self._controller_attempt = None
        browser_close_succeeded = False
        root_shutdown_requested = False
        root_shutdown_request_succeeded = False
        if browser is not None:
            browser_close_succeeded = await _run_optional_controller_cleanup(
                browser.close(),
                timeout_seconds=self._shutdown_wait_seconds,
            )
        elif self.human_verification_only and before:
            # The manual-login browser deliberately has no Playwright/CDP
            # controller. Ask Chrome's root process to shut down first so it
            # can coordinate child exit and flush its persistent profile.
            # Exact-tree TERM/KILL below remains a bounded safety fallback.
            root_shutdown_requested = True
            try:
                self.process.terminate()
                root_shutdown_request_succeeded = True
            except ProcessLookupError:
                root_shutdown_request_succeeded = True
            except (OSError, PermissionError):
                root_shutdown_request_succeeded = False
        for playwright in playwrights:
            await _run_optional_controller_cleanup(
                playwright.stop(),
                timeout_seconds=self._shutdown_wait_seconds,
            )

        remaining = await self._wait_for_owned_exit(self._shutdown_wait_seconds)
        after_graceful = len(remaining)
        terminated = self._signal_owned(remaining, PROCESS_TERMINATE_SIGNAL)
        if terminated:
            remaining = await self._wait_for_owned_exit(self._shutdown_wait_seconds)
        killed = self._signal_owned(remaining, PROCESS_KILL_SIGNAL)
        if killed:
            remaining = await self._wait_for_owned_exit(self._shutdown_wait_seconds)

        root_reap = await _reap_root_popen(
            self.process,
            wait_seconds=self._shutdown_wait_seconds,
            sleep=self._sleep,
            clock=self._clock,
        )
        _emit_root_popen_reap_observability(
            self._observability_logger,
            root_reap,
        )

        self._close_result = ChromeProcessShutdownResult(
            browser_close_succeeded=browser_close_succeeded,
            exact_owned_processes_before=len(before),
            exact_owned_processes_after_graceful_close=after_graceful,
            root_shutdown_requested=root_shutdown_requested,
            root_shutdown_request_succeeded=root_shutdown_request_succeeded,
            terminated_process_ids=terminated,
            killed_process_ids=killed,
            remaining_owned_process_ids=tuple(
                sorted(item.process_id for item in remaining)
            ),
            root_process_reaped=root_reap.reaped,
            root_process_reap_result_category=root_reap.category,
        )
        return self._close_result

    async def _wait_for_owned_exit(
        self,
        wait_seconds: float,
    ) -> set[OwnedChromeProcess]:
        deadline = self._clock() + max(0.0, float(wait_seconds))
        while True:
            remaining = _live_owned_processes(
                self._process_snapshotter(),
                self._owned_processes,
            )
            if not remaining or self._clock() >= deadline:
                return remaining
            await self._sleep(min(0.05, max(0.0, deadline - self._clock())))

    def _signal_owned(
        self,
        processes: set[OwnedChromeProcess],
        requested_signal: int,
    ) -> tuple[int, ...]:
        if not processes:
            return ()
        live = _live_owned_processes(
            self._process_snapshotter(),
            processes,
        )
        signaled: list[int] = []
        for owned in sorted(live, key=lambda item: item.process_id, reverse=True):
            try:
                self._process_signaler(owned.process_id, requested_signal)
            except ProcessLookupError:
                continue
            except (OSError, PermissionError):
                continue
            signaled.append(owned.process_id)
        return tuple(signaled)


# Import compatibility for the existing owner and external callers. New code
# should use the name that reflects the pre-controller readiness boundary.
ChromeProcessSession = RawChromeOwnedSession


def _consume_background_task(task: asyncio.Task[Any]) -> None:
    if not task.done():
        return
    try:
        task.result()
    except BaseException:
        pass


def _unique_controller_resources(*resources: Any | None) -> tuple[Any, ...]:
    unique: list[Any] = []
    seen: set[int] = set()
    for resource in resources:
        if resource is None or id(resource) in seen:
            continue
        seen.add(id(resource))
        unique.append(resource)
    return tuple(unique)


async def _run_optional_controller_cleanup(
    awaitable: Awaitable[Any],
    *,
    timeout_seconds: float,
) -> bool:
    """Bound optional Playwright cleanup without delaying Chrome ownership."""

    task = asyncio.create_task(awaitable)
    try:
        done, _pending = await asyncio.wait(
            {task},
            timeout=max(0.0, float(timeout_seconds)),
        )
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(_consume_background_task)
        raise
    if task in done:
        try:
            task.result()
        except BaseException:
            return False
        return True
    task.cancel()
    task.add_done_callback(_consume_background_task)
    return False


class ChromeProcessSessionFactory:
    """Launch validated external Chrome, then optionally attach Playwright."""

    def __init__(
        self,
        *,
        chrome_binary: str | Path | None = None,
        process_launcher: ProcessLauncher | None = None,
        process_snapshotter: ProcessSnapshotter | None = None,
        process_signaler: ProcessSignaler | None = None,
        playwright_starter: PlaywrightStarter | None = None,
        listener_ownership_prover: ListenerOwnershipProver | None = None,
        json_version_fetcher: JsonVersionFetcher | None = None,
        landing_target_ensurer: LandingTargetEnsurer | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        startup_timeout_seconds: float | None = None,
        devtools_active_port_timeout_seconds: float | None = None,
        shutdown_wait_seconds: float | None = None,
    ) -> None:
        self._chrome_binary = Path(chrome_binary).expanduser() if chrome_binary else None
        self._process_launcher = process_launcher or _launch_chrome_process
        self._process_snapshotter = process_snapshotter or _system_process_snapshot
        self._process_signaler = process_signaler or _signal_process
        self._playwright_starter = playwright_starter or _start_playwright
        self._listener_ownership_prover = (
            listener_ownership_prover or _linux_loopback_listener_owned_by
        )
        self._json_version_fetcher = json_version_fetcher or _fetch_json_version
        self._landing_target_ensurer = (
            landing_target_ensurer or _ensure_landing_target
        )
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._startup_timeout_seconds = _bounded_positive_seconds(
            startup_timeout_seconds,
            configured_name="SUPPLIER_1688_INTERACTIVE_CHROME_STARTUP_SECONDS",
            default=_DEFAULT_PROFILE_OWNERSHIP_TIMEOUT_SECONDS,
            maximum=60.0,
        )
        self._devtools_active_port_timeout_seconds = _bounded_positive_seconds(
            devtools_active_port_timeout_seconds,
            configured_name="SUPPLIER_1688_INTERACTIVE_CHROME_DEVTOOLS_ACTIVE_PORT_SECONDS",
            default=_DEFAULT_DEVTOOLS_ACTIVE_PORT_TIMEOUT_SECONDS,
            maximum=60.0,
        )
        self._shutdown_wait_seconds = _bounded_positive_seconds(
            shutdown_wait_seconds,
            configured_name="SUPPLIER_1688_INTERACTIVE_CLOSE_WAIT_SECONDS",
            default=_DEFAULT_SHUTDOWN_WAIT_SECONDS,
            maximum=30.0,
        )

    async def open(
        self,
        identity: BrowserProfileIdentity,
        *,
        display: str,
        landing_url: str,
        human_verification_only: bool = False,
        observability_logger: RawChromeStartupObservabilityLogger | None = None,
    ) -> RawChromeOwnedSession:
        startup_stage = "chrome_binary"
        process = None
        owned_processes: set[OwnedChromeProcess] = set()
        _emit_raw_chrome_startup_observability(
            observability_logger,
            "raw_chrome_start_begin",
        )
        try:
            _validate_interactive_identity(identity)
            if str(landing_url) != INTERACTIVE_1688_LANDING_URL:
                raise ChromeProcessSessionError("interactive_chrome_landing_url_invalid")
            target_display = str(display or "").strip()
            if not target_display:
                raise ChromeProcessSessionError("interactive_chrome_display_missing")

            binary = _resolve_google_chrome_binary(identity, self._chrome_binary)
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "raw_chrome_binary_resolved",
            )

            startup_stage = "subprocess_launch"
            identity.user_data_dir.mkdir(parents=True, exist_ok=True)
            devtools_file = identity.user_data_dir / _DEVTOOLS_ACTIVE_PORT_FILE
            prelaunch_devtools = _snapshot_devtools_active_port(devtools_file)
            try:
                devtools_file.unlink(missing_ok=True)
            except OSError as exc:
                raise ChromeProcessSessionError(
                    "interactive_chrome_devtools_file_cleanup_failed"
                ) from exc

            command = build_interactive_chrome_command(
                binary,
                identity,
                enable_remote_debugging=not human_verification_only,
            )
            environment = dict(os.environ)
            environment["DISPLAY"] = target_display
            process = self._process_launcher(command, environment)
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "raw_chrome_process_spawned",
            )

            startup_stage = "socket_ownership"
            owned_processes = await self._discover_owned_processes(
                process,
                identity,
            )
            if human_verification_only:
                startup_stage = "socket_ownership"
                snapshot = self._process_snapshotter()
                owned_processes.update(
                    _owned_process_tree(snapshot, int(process.pid))
                )
                if (
                    process.poll() is not None
                    or not _live_owned_processes(snapshot, owned_processes)
                    or not _owned_tree_uses_profile(
                        snapshot,
                        owned_processes,
                        identity.user_data_dir,
                    )
                ):
                    raise ChromeProcessSessionError(
                        "interactive_chrome_profile_ownership_unproven"
                    )
                _emit_raw_chrome_startup_observability(
                    observability_logger,
                    "manual_chrome_owned_ready",
                )
                return RawChromeOwnedSession(
                    identity=identity,
                    command=command,
                    display=target_display,
                    devtools_endpoint=None,
                    process=process,
                    _owned_processes=set(owned_processes),
                    _process_snapshotter=self._process_snapshotter,
                    _process_signaler=self._process_signaler,
                    _sleep=self._sleep,
                    _clock=self._clock,
                    _shutdown_wait_seconds=self._shutdown_wait_seconds,
                    _observability_logger=observability_logger,
                    human_verification_only=True,
                )
            startup_stage = "devtools_active_port"
            endpoint = await self._discover_devtools_endpoint(
                process,
                devtools_file,
                prelaunch_devtools,
            )
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "devtools_active_port_seen",
            )

            startup_stage = "socket_ownership"
            snapshot = self._process_snapshotter()
            owned_processes.update(_owned_process_tree(snapshot, int(process.pid)))
            if not owned_processes or not _owned_tree_uses_profile(
                snapshot,
                owned_processes,
                identity.user_data_dir,
            ):
                raise ChromeProcessSessionError(
                    "interactive_chrome_profile_ownership_unproven"
                )
            if not self._listener_ownership_prover(endpoint.port, owned_processes):
                raise ChromeProcessSessionError(
                    "interactive_chrome_listener_ownership_unproven"
                )
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "devtools_socket_owned",
            )

            startup_stage = "devtools_version"
            version = await self._json_version_fetcher(endpoint.port)
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "devtools_version_candidate_checked",
                **_devtools_version_candidate_diagnostics(version, endpoint),
            )
            websocket_url = _validated_version_websocket_url(version, endpoint)
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "devtools_version_verified",
            )

            def prove_landing_cdp_ownership() -> None:
                current_snapshot = _snapshot_devtools_active_port(devtools_file)
                if current_snapshot != endpoint.file_snapshot:
                    raise ChromeProcessSessionError(
                        "interactive_chrome_devtools_file_changed"
                    )
                current_processes = self._process_snapshotter()
                owned_processes.update(
                    _owned_process_tree(current_processes, int(process.pid))
                )
                if (
                    process.poll() is not None
                    or not owned_processes
                    or not _owned_tree_uses_profile(
                        current_processes,
                        owned_processes,
                        identity.user_data_dir,
                    )
                    or not self._listener_ownership_prover(
                        endpoint.port,
                        owned_processes,
                    )
                ):
                    raise ChromeProcessSessionError(
                        "interactive_chrome_listener_ownership_lost"
                    )

            startup_stage = "landing_target"
            try:
                landing_result = await self._landing_target_ensurer(
                    endpoint.port,
                    websocket_url,
                    str(landing_url),
                    prove_landing_cdp_ownership,
                )
                if landing_result not in {"reused", "created_and_activated"}:
                    raise ChromeProcessSessionError(
                        "interactive_chrome_landing_target_validation_failed"
                    )
            except BaseException as landing_error:
                if not isinstance(landing_error, asyncio.CancelledError):
                    _emit_raw_chrome_startup_observability(
                        observability_logger,
                        "raw_chrome_landing_target_failed",
                        **_landing_target_failure_fields(landing_error),
                    )
                raise
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "raw_chrome_landing_target_ready",
                **_landing_target_ready_fields(landing_result),
            )

            startup_stage = "socket_ownership"
            current_snapshot = _snapshot_devtools_active_port(devtools_file)
            if current_snapshot != endpoint.file_snapshot:
                raise ChromeProcessSessionError(
                    "interactive_chrome_devtools_file_changed"
                )
            snapshot = self._process_snapshotter()
            owned_processes.update(_owned_process_tree(snapshot, int(process.pid)))
            if (
                process.poll() is not None
                or not _live_owned_processes(snapshot, owned_processes)
                or not self._listener_ownership_prover(endpoint.port, owned_processes)
            ):
                raise ChromeProcessSessionError(
                    "interactive_chrome_listener_ownership_lost"
                )

            _emit_raw_chrome_startup_observability(
                observability_logger,
                "raw_chrome_owned_ready",
            )
            return RawChromeOwnedSession(
                identity=identity,
                command=command,
                display=target_display,
                devtools_endpoint=websocket_url,
                process=process,
                _owned_processes=set(owned_processes),
                _process_snapshotter=self._process_snapshotter,
                _process_signaler=self._process_signaler,
                _sleep=self._sleep,
                _clock=self._clock,
                _shutdown_wait_seconds=self._shutdown_wait_seconds,
                _observability_logger=observability_logger,
            )
        except BaseException as startup_error:
            cleanup_result = "not_required"
            cleanup_error: BaseException | None = None
            remaining: set[OwnedChromeProcess] = set()
            if process is not None:
                cleanup_task = asyncio.create_task(
                    self._cleanup_failed_open(
                        process=process,
                        browser=None,
                        playwright=None,
                        owned_processes=owned_processes,
                        observability_logger=observability_logger,
                    )
                )
                try:
                    while True:
                        try:
                            remaining = await asyncio.shield(cleanup_task)
                            break
                        except asyncio.CancelledError:
                            continue
                    cleanup_result = (
                        "cleanup_incomplete" if remaining else "cleanup_succeeded"
                    )
                except BaseException as exc:
                    cleanup_result = "cleanup_failed"
                    cleanup_error = exc

            if not isinstance(startup_error, asyncio.CancelledError):
                _emit_raw_chrome_startup_failure(
                    observability_logger,
                    stage=startup_stage,
                    error=startup_error,
                    cleanup_result=cleanup_result,
                )
            if cleanup_error is not None:
                raise cleanup_error from startup_error
            if remaining:
                raise ChromeProcessSessionError(
                    "interactive_chrome_startup_cleanup_incomplete"
                ) from startup_error
            raise

    async def attach_controller(
        self,
        session: RawChromeOwnedSession,
        *,
        observability_logger: RawChromeStartupObservabilityLogger | None = None,
    ) -> None:
        """Attach the existing Playwright observer after viewer authorization."""

        if session.human_verification_only or not session.devtools_endpoint:
            raise ChromeProcessSessionError(
                "interactive_chrome_controller_forbidden_for_human_verification"
            )

        if (
            session.playwright is not None
            or session.browser is not None
            or session.page is not None
            or session._pending_playwright is not None
            or session._controller_attempt is not None
        ):
            raise ChromeProcessSessionError(
                "interactive_chrome_controller_already_attached"
            )

        startup_stage = "playwright_start"
        controller_attempt = object()
        session._controller_attempt = controller_attempt
        playwright = None
        try:
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "playwright_start_begin",
            )
            playwright = await self._playwright_starter()
            if session._controller_attempt is not controller_attempt:
                raise ChromeProcessSessionError(
                    "interactive_chrome_controller_attempt_superseded"
                )
            session._pending_playwright = playwright
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "playwright_start_success",
            )

            startup_stage = "cdp_attach"
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "cdp_attach_begin",
            )
            browser = await playwright.chromium.connect_over_cdp(
                session.devtools_endpoint,
                timeout=_PLAYWRIGHT_CDP_ATTACH_TIMEOUT_MS,
            )
            if session._controller_attempt is not controller_attempt:
                raise ChromeProcessSessionError(
                    "interactive_chrome_controller_attempt_superseded"
                )
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "cdp_attach_success",
            )

            startup_stage = "cdp_context"
            contexts = tuple(browser.contexts)
            if len(contexts) != 1:
                raise ChromeProcessSessionError(
                    "interactive_chrome_cdp_context_unavailable"
                )

            startup_stage = "controlled_page"
            page = await contexts[0].new_page()
            await page.goto(
                INTERACTIVE_1688_LANDING_URL,
                wait_until="commit",
                timeout=10_000,
            )
            if session._controller_attempt is not controller_attempt:
                raise ChromeProcessSessionError(
                    "interactive_chrome_controller_attempt_superseded"
                )
            session.playwright = playwright
            session.browser = browser
            session.page = page
            session._pending_playwright = None
            session._controller_attempt = None
            _emit_raw_chrome_startup_observability(
                observability_logger,
                "controlled_page_ready",
            )
        except BaseException as attach_error:
            if not isinstance(attach_error, asyncio.CancelledError):
                _emit_raw_chrome_startup_failure(
                    observability_logger,
                    stage=startup_stage,
                    error=attach_error,
                    cleanup_result="owner_cleanup_pending",
                )
            if session._controller_attempt is controller_attempt:
                session._controller_attempt = None
            if session._pending_playwright is playwright:
                session._pending_playwright = None
            if playwright is not None and session.playwright is not playwright:
                await _run_optional_controller_cleanup(
                    playwright.stop(),
                    timeout_seconds=session._shutdown_wait_seconds,
                )
            raise

    async def _discover_owned_processes(
        self,
        process: Any,
        identity: BrowserProfileIdentity,
    ) -> set[OwnedChromeProcess]:
        deadline = self._clock() + self._startup_timeout_seconds
        while self._clock() < deadline:
            if process.poll() is not None:
                raise ChromeProcessSessionError(
                    "interactive_chrome_exited_before_ownership_proof"
                )
            snapshot = self._process_snapshotter()
            owned = _owned_process_tree(snapshot, int(process.pid))
            if owned and _owned_tree_uses_profile(
                snapshot,
                owned,
                identity.user_data_dir,
            ):
                return owned
            await self._sleep(min(0.05, max(0.0, deadline - self._clock())))
        raise ChromeProcessSessionError("interactive_chrome_profile_ownership_unproven")

    async def _cleanup_failed_open(
        self,
        *,
        process: Any,
        browser: Any | None,
        playwright: Any | None,
        owned_processes: set[OwnedChromeProcess],
        observability_logger: RawChromeStartupObservabilityLogger | None,
    ) -> set[OwnedChromeProcess]:
        if browser is not None:
            try:
                await asyncio.wait_for(
                    browser.close(),
                    timeout=self._shutdown_wait_seconds,
                )
            except Exception:
                pass
        if playwright is not None:
            try:
                await asyncio.wait_for(
                    playwright.stop(),
                    timeout=self._shutdown_wait_seconds,
                )
            except Exception:
                pass
        snapshot = self._process_snapshotter()
        owned_processes.update(_owned_process_tree(snapshot, int(process.pid)))
        if not owned_processes:
            root_reap = await _stop_unattached_process(
                process,
                sleep=self._sleep,
                clock=self._clock,
                wait_seconds=self._shutdown_wait_seconds,
            )
            _emit_root_popen_reap_observability(
                observability_logger,
                root_reap,
            )
            # With no PID/start-token proof, descendants cannot safely be
            # targeted or declared absent. Let the owner quarantine its locks.
            return {
                OwnedChromeProcess(int(process.pid), "ownership-unproven")
            }
        remaining = await _stop_owned_processes(
            owned_processes,
            snapshotter=self._process_snapshotter,
            signaler=self._process_signaler,
            sleep=self._sleep,
        )
        root_reap = await _reap_root_popen(
            process,
            wait_seconds=self._shutdown_wait_seconds,
            sleep=self._sleep,
            clock=self._clock,
        )
        _emit_root_popen_reap_observability(
            observability_logger,
            root_reap,
        )
        if not root_reap.reaped:
            remaining.add(
                OwnedChromeProcess(int(process.pid), "root-popen-unreaped")
            )
        return remaining

    async def _discover_devtools_endpoint(
        self,
        process: Any,
        devtools_file: Path,
        prelaunch_snapshot: DevToolsActivePortSnapshot | None,
    ) -> DevToolsEndpoint:
        deadline = self._clock() + self._devtools_active_port_timeout_seconds
        devtools_file_state = "absent_or_unreadable"
        while self._clock() < deadline:
            if process.poll() is not None:
                raise ChromeProcessSessionError(
                    "interactive_chrome_exited_before_cdp_attach"
                )
            snapshot = _snapshot_devtools_active_port(devtools_file)
            if snapshot is None:
                devtools_file_state = "absent_or_unreadable"
            elif snapshot == prelaunch_snapshot:
                devtools_file_state = "stale"
            else:
                endpoint = _parse_devtools_endpoint(snapshot)
                if endpoint is not None:
                    return endpoint
                devtools_file_state = "changed_invalid"
            await self._sleep(min(0.05, max(0.0, deadline - self._clock())))
        try:
            final_return_code = process.poll()
        except Exception:
            process_state = "unknown"
        else:
            process_state = "alive" if final_return_code is None else "exited"
        raise ChromeProcessSessionError(
            "interactive_chrome_devtools_endpoint_timeout",
            process_state=process_state,
            devtools_file_state=devtools_file_state,
        )


def _emit_raw_chrome_startup_observability(
    observability_logger: RawChromeStartupObservabilityLogger | None,
    event: str,
    **fields: str,
) -> None:
    if observability_logger is None:
        return
    try:
        observability_logger(str(event), dict(fields))
    except Exception:
        # Diagnostics must never change browser startup behavior.
        pass


def _emit_root_popen_reap_observability(
    observability_logger: RawChromeStartupObservabilityLogger | None,
    result: _RootPopenReapResult,
) -> None:
    _emit_raw_chrome_startup_observability(
        observability_logger,
        "root_popen_reap_finished",
        result_category=(
            result.category
            if result.category
            in {
                "reaped",
                "already_reaped",
                "timeout",
                "poll_failed",
                "wait_failed",
            }
            else "unproven"
        ),
    )


def _emit_raw_chrome_startup_failure(
    observability_logger: RawChromeStartupObservabilityLogger | None,
    *,
    stage: str,
    error: BaseException,
    cleanup_result: str,
) -> None:
    reason = None
    if isinstance(error, ChromeProcessSessionError):
        candidate = str(error)
        if candidate in _RAW_CHROME_STARTUP_REASON_ALLOWLIST:
            reason = candidate
    fields = {
        "stage": (
            stage
            if stage in _RAW_CHROME_STAGE_FALLBACK_REASON
            else "chrome_binary"
        ),
        "exception_type": _safe_exception_type_name(error),
        "sanitized_reason": (
            reason
            or _RAW_CHROME_STAGE_FALLBACK_REASON.get(
                stage,
                _RAW_CHROME_STAGE_FALLBACK_REASON["chrome_binary"],
            )
        ),
        "cleanup_result": (
            cleanup_result
            if cleanup_result
            in {
                "not_required",
                "cleanup_succeeded",
                "cleanup_incomplete",
                "cleanup_failed",
                "owner_cleanup_pending",
            }
            else "cleanup_failed"
        ),
    }
    if (
        stage == "devtools_active_port"
        and reason == "interactive_chrome_devtools_endpoint_timeout"
    ):
        process_state = getattr(error, "process_state", None)
        devtools_file_state = getattr(error, "devtools_file_state", None)
        fields["process_state"] = (
            process_state
            if process_state in _DEVTOOLS_TIMEOUT_PROCESS_STATES
            else "unknown"
        )
        fields["devtools_file_state"] = (
            devtools_file_state
            if devtools_file_state in _DEVTOOLS_TIMEOUT_FILE_STATES
            else "absent_or_unreadable"
        )
    _emit_raw_chrome_startup_observability(
        observability_logger,
        "raw_chrome_start_failed",
        **fields,
    )


def _safe_exception_type_name(error: BaseException) -> str:
    name = str(error.__class__.__name__ or "")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) is None:
        return "Exception"
    return name


def build_interactive_chrome_command(
    chrome_binary: str | Path,
    identity: BrowserProfileIdentity,
    *,
    enable_remote_debugging: bool = True,
) -> tuple[str, ...]:
    _validate_interactive_identity(identity)
    command = [
        str(chrome_binary),
        f"--user-data-dir={identity.user_data_dir}",
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if enable_remote_debugging:
        command.extend(
            (
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
            )
        )
    command.append(INTERACTIVE_1688_LANDING_URL)
    return tuple(command)


def _validate_interactive_identity(identity: BrowserProfileIdentity) -> None:
    if (
        not identity.commercial
        or identity.telegram_user_id is None
        or identity.telegram_user_id <= 0
        or identity.profile_directory != "Default"
        or identity.user_data_dir.name != f"client_{identity.telegram_user_id}"
    ):
        raise ChromeProcessSessionError("interactive_chrome_profile_identity_invalid")


def _resolve_google_chrome_binary(
    identity: BrowserProfileIdentity,
    override: Path | None,
) -> Path:
    configured = override or identity.browser_binary
    if configured is None:
        raw = (
            getenv("GOOGLE_CHROME_BIN", "").strip()
            or getenv("CHROME_BINARY", "").strip()
        )
        configured = Path(raw).expanduser() if raw else None
    if configured is None:
        for candidate in ("google-chrome", "google-chrome-stable", "chrome"):
            resolved = shutil.which(candidate)
            if resolved:
                configured = Path(resolved)
                break
    if configured is None:
        raise ChromeProcessSessionError("google_chrome_binary_not_found")
    resolved = configured.expanduser().resolve(strict=False)
    name = resolved.name.casefold()
    if "chrome" not in name or "chromium" in name or "chromedriver" in name:
        raise ChromeProcessSessionError("google_chrome_binary_invalid")
    if not resolved.is_file():
        raise ChromeProcessSessionError("google_chrome_binary_not_found")
    return resolved


def _launch_chrome_process(
    command: tuple[str, ...],
    environment: Mapping[str, str],
) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "env": dict(environment),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(list(command), **kwargs)


async def _start_playwright() -> Any:
    from playwright.async_api import async_playwright
    return await async_playwright().start()


def _snapshot_devtools_active_port(
    path: Path,
) -> DevToolsActivePortSnapshot | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return None
    content = b""
    if stat.S_ISREG(metadata.st_mode):
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)),
            )
            try:
                opened = os.fstat(descriptor)
                if (
                    opened.st_dev != metadata.st_dev
                    or opened.st_ino != metadata.st_ino
                    or not stat.S_ISREG(opened.st_mode)
                    or opened.st_size > 4096
                ):
                    return None
                content = os.read(descriptor, 4097)
            finally:
                os.close(descriptor)
        except OSError:
            return None
    return DevToolsActivePortSnapshot(
        device=int(metadata.st_dev),
        inode=int(metadata.st_ino),
        modified_ns=int(metadata.st_mtime_ns),
        size=int(metadata.st_size),
        mode=int(metadata.st_mode),
        content=content,
    )


def _parse_devtools_endpoint(
    snapshot: DevToolsActivePortSnapshot,
) -> DevToolsEndpoint | None:
    if not stat.S_ISREG(snapshot.mode) or not snapshot.content:
        return None
    try:
        lines = snapshot.content.decode("ascii").splitlines()
    except UnicodeError:
        return None
    if len(lines) != 2 or not lines[0].isdigit():
        return None
    port = int(lines[0])
    browser_path = lines[1]
    if not 1 <= port <= 65535 or _DEVTOOLS_BROWSER_PATH.fullmatch(browser_path) is None:
        return None
    return DevToolsEndpoint(
        port=port,
        browser_path=browser_path,
        websocket_url=f"ws://127.0.0.1:{port}{browser_path}",
        file_snapshot=snapshot,
    )


async def _fetch_json_version(port: int) -> Mapping[str, Any]:
    return await asyncio.to_thread(_fetch_json_version_sync, int(port))


async def _ensure_landing_target(
    port: int,
    browser_websocket_url: str,
    landing_url: str,
    cdp_ownership_prover: LandingTargetCdpOwnershipProver,
) -> str:
    return await asyncio.to_thread(
        _ensure_landing_target_sync,
        int(port),
        str(browser_websocket_url),
        str(landing_url),
        cdp_ownership_prover,
    )


def _ensure_landing_target_sync(
    port: int,
    browser_websocket_url: str,
    landing_url: str,
    cdp_ownership_prover: LandingTargetCdpOwnershipProver,
) -> str:
    if str(landing_url) != INTERACTIVE_1688_LANDING_URL:
        raise _LandingTargetReadinessError(
            "interactive_chrome_landing_target_validation_failed",
            operation="list",
            retry_count=0,
        )

    deadline = time.monotonic() + _LANDING_TARGET_READINESS_TIMEOUT_SECONDS
    retry_count = 0
    ambiguous_create_recovery = False
    encoded_landing_url = quote(INTERACTIVE_1688_LANDING_URL, safe="")

    while True:
        try:
            targets = _devtools_json_request_sync(
                int(port),
                "GET",
                "/json/list",
                timeout_seconds=_landing_target_http_timeout_seconds(deadline),
            )
            target_id = _canonical_landing_target_id(targets)
        except ChromeProcessSessionError as exc:
            if _is_landing_target_request_failure(exc):
                retry_count = _retry_landing_target_request(
                    error=exc,
                    operation=(
                        "create"
                        if ambiguous_create_recovery
                        else "list"
                    ),
                    retry_count=retry_count,
                    deadline=deadline,
                )
                continue
            raise _landing_target_readiness_error(
                exc,
                operation="list",
                retry_count=retry_count,
            ) from exc

        if target_id is not None:
            ambiguous_create_recovery = False
            try:
                elapsed_bucket = _activate_devtools_target_via_browser_cdp_sync(
                    int(port),
                    browser_websocket_url,
                    target_id,
                    deadline=deadline,
                    cdp_ownership_prover=cdp_ownership_prover,
                )
            except ChromeProcessSessionError as exc:
                raise _landing_target_readiness_error(
                    exc,
                    operation="activate",
                    retry_count=retry_count,
                ) from exc
            return _LandingTargetReadinessResult(
                "reused",
                operation="activate",
                retry_count=retry_count,
                elapsed_bucket=elapsed_bucket,
            )

        if ambiguous_create_recovery:
            # A timed-out PUT may succeed after the client stops waiting. Keep
            # this attempt list-only so it can never create a duplicate target.
            retry_count = _retry_landing_target_request(
                error=ChromeProcessSessionError(
                    "interactive_chrome_landing_target_request_failed"
                ),
                operation="create",
                retry_count=retry_count,
                deadline=deadline,
            )
            continue

        try:
            created = _devtools_json_request_sync(
                int(port),
                "PUT",
                f"/json/new?{encoded_landing_url}",
                timeout_seconds=_landing_target_http_timeout_seconds(deadline),
            )
            if not _is_approved_1688_page_target(created):
                raise ChromeProcessSessionError(
                    "interactive_chrome_landing_target_validation_failed"
                )
            target_id = _validated_devtools_target_id(created)
        except ChromeProcessSessionError as exc:
            if _is_landing_target_request_failure(exc):
                # The PUT may have created a target despite the response failure.
                # This attempt must remain list-only to avoid duplicate tabs.
                ambiguous_create_recovery = True
                retry_count = _retry_landing_target_request(
                    error=exc,
                    operation="create",
                    retry_count=retry_count,
                    deadline=deadline,
                )
                continue
            raise _landing_target_readiness_error(
                exc,
                operation="create",
                retry_count=retry_count,
            ) from exc

        try:
            elapsed_bucket = _activate_devtools_target_via_browser_cdp_sync(
                int(port),
                browser_websocket_url,
                target_id,
                deadline=deadline,
                cdp_ownership_prover=cdp_ownership_prover,
            )
        except ChromeProcessSessionError as exc:
            raise _landing_target_readiness_error(
                exc,
                operation="activate",
                retry_count=retry_count,
            ) from exc
        return _LandingTargetReadinessResult(
            "created_and_activated",
            operation="activate",
            retry_count=retry_count,
            elapsed_bucket=elapsed_bucket,
        )


def _canonical_landing_target_id(targets: Any) -> str | None:
    if not isinstance(targets, list) or len(targets) > _MAX_DEVTOOLS_TARGETS:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_validation_failed"
        )
    for target in targets:
        if _is_approved_1688_page_target(target):
            return _validated_devtools_target_id(target)
    return None


def _retry_landing_target_request(
    *,
    error: ChromeProcessSessionError,
    operation: str,
    retry_count: int,
    deadline: float,
) -> int:
    if (
        retry_count >= _LANDING_TARGET_MAX_RETRIES
        or time.monotonic() >= deadline
    ):
        raise _landing_target_readiness_error(
            error,
            operation=operation,
            retry_count=retry_count,
        ) from error
    time.sleep(
        min(
            _LANDING_TARGET_RETRY_DELAY_SECONDS,
            max(0.0, deadline - time.monotonic()),
        )
    )
    return retry_count + 1


def _is_landing_target_request_failure(error: ChromeProcessSessionError) -> bool:
    return str(error) == "interactive_chrome_landing_target_request_failed"


def _landing_target_readiness_error(
    error: ChromeProcessSessionError,
    *,
    operation: str,
    retry_count: int,
) -> _LandingTargetReadinessError:
    return _LandingTargetReadinessError(
        str(error),
        operation=operation,
        retry_count=max(0, min(int(retry_count), _LANDING_TARGET_MAX_RETRIES)),
    )


def _landing_target_http_timeout_seconds(deadline: float) -> float:
    remaining_total = deadline - time.monotonic()
    if remaining_total <= 0:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_request_failed"
        )
    return min(2.0, remaining_total)


def _devtools_json_request_sync(
    port: int,
    method: str,
    path: str,
    *,
    timeout_seconds: float = 2.0,
) -> Any:
    payload = _devtools_http_request_sync(
        port,
        method,
        path,
        timeout_seconds=timeout_seconds,
    )
    try:
        return json.loads(payload.decode("utf-8"))
    except Exception as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_validation_failed"
        ) from exc


def _activate_devtools_target_via_browser_cdp_sync(
    port: int,
    browser_websocket_url: str,
    target_id: str,
    *,
    deadline: float,
    cdp_ownership_prover: LandingTargetCdpOwnershipProver,
) -> str:
    _validated_landing_browser_websocket_url(int(port), browser_websocket_url)
    cdp_ownership_prover()
    activation_started = time.monotonic()
    remaining_overall = deadline - activation_started
    if remaining_overall <= 0:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_request_failed"
        )
    activation_deadline = min(
        deadline,
        activation_started + _LANDING_TARGET_CDP_ACTIVATION_TIMEOUT_SECONDS,
    )
    remaining_activation = activation_deadline - activation_started
    command = {
        "id": 1,
        "method": "Target.activateTarget",
        "params": {"targetId": target_id},
    }
    connection: Any | None = None
    activation_succeeded = False
    try:
        connection = _browser_cdp_websocket_connect(
            browser_websocket_url,
            open_timeout=remaining_activation,
            close_timeout=remaining_overall,
            compression=None,
            ping_interval=None,
            proxy=None,
            max_size=_MAX_LANDING_TARGET_CDP_MESSAGE_BYTES,
        )
        if activation_deadline - time.monotonic() <= 0:
            raise TimeoutError("landing target CDP activation timed out")
        connection.send(json.dumps(command, separators=(",", ":")))
        while True:
            remaining_activation = activation_deadline - time.monotonic()
            if remaining_activation <= 0:
                raise TimeoutError("landing target CDP activation timed out")
            raw_message = connection.recv(timeout=remaining_activation)
            if isinstance(raw_message, bytes):
                try:
                    raw_message = raw_message.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ChromeProcessSessionError(
                        "interactive_chrome_landing_target_protocol_error"
                    ) from exc
            if (
                not isinstance(raw_message, str)
                or len(raw_message.encode("utf-8"))
                > _MAX_LANDING_TARGET_CDP_MESSAGE_BYTES
            ):
                raise ChromeProcessSessionError(
                    "interactive_chrome_landing_target_protocol_error"
                )
            try:
                parsed_message = json.loads(raw_message)
            except (TypeError, ValueError) as exc:
                raise ChromeProcessSessionError(
                    "interactive_chrome_landing_target_protocol_error"
                ) from exc
            if not isinstance(parsed_message, Mapping):
                raise ChromeProcessSessionError(
                    "interactive_chrome_landing_target_protocol_error"
                )
            message_id = parsed_message.get("id")
            if message_id != 1 or isinstance(message_id, bool):
                continue
            if (
                "error" in parsed_message
                or not isinstance(parsed_message.get("result"), Mapping)
            ):
                raise ChromeProcessSessionError(
                    "interactive_chrome_landing_target_protocol_error"
                )
            if activation_deadline - time.monotonic() <= 0:
                raise TimeoutError("landing target CDP activation timed out")
            activation_succeeded = True
            return _landing_target_activation_elapsed_bucket(
                time.monotonic() - activation_started
            )
    except ChromeProcessSessionError:
        raise
    except Exception as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_request_failed"
        ) from exc
    finally:
        if connection is not None:
            try:
                _close_landing_target_cdp_connection_sync(connection, deadline)
            except Exception as exc:
                if activation_succeeded:
                    raise ChromeProcessSessionError(
                        "interactive_chrome_landing_target_request_failed"
                    ) from exc


def _close_landing_target_cdp_connection_sync(connection: Any, deadline: float) -> None:
    """Close within the remaining landing-stage budget, never a new allowance."""
    close = getattr(connection, "close", None)
    if not callable(close):
        return
    connection.close_timeout = max(0.0, deadline - time.monotonic())
    close()


def _validated_landing_browser_websocket_url(expected_port: int, value: str) -> None:
    candidate = str(value or "").strip()
    try:
        parsed = urlsplit(candidate)
        candidate_port = parsed.port
    except ValueError as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_version_websocket_invalid"
        ) from exc
    if (
        parsed.scheme.casefold() != "ws"
        or (parsed.hostname or "").casefold() != "127.0.0.1"
        or candidate_port != int(expected_port)
        or _DEVTOOLS_BROWSER_PATH.fullmatch(parsed.path) is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ChromeProcessSessionError(
            "interactive_chrome_version_websocket_mismatch"
        )


def _landing_target_activation_elapsed_bucket(elapsed: float) -> str:
    if elapsed <= 1.0:
        return "under_1s"
    if elapsed <= 5.0:
        return "1_to_5s"
    if elapsed <= 12.0:
        return "5_to_12s"
    return "12_to_15s"


def _devtools_http_request_sync(
    port: int,
    method: str,
    path: str,
    *,
    timeout_seconds: float = 2.0,
) -> bytes:
    connection = http.client.HTTPConnection(
        "127.0.0.1",
        int(port),
        timeout=max(0.0, float(timeout_seconds)),
    )
    try:
        connection.request(
            method,
            path,
            headers={"Host": f"127.0.0.1:{int(port)}"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ChromeProcessSessionError(
                "interactive_chrome_landing_target_request_failed"
            )
        payload = response.read(_MAX_DEVTOOLS_TARGET_BYTES + 1)
        if len(payload) > _MAX_DEVTOOLS_TARGET_BYTES:
            raise ChromeProcessSessionError(
                "interactive_chrome_landing_target_request_failed"
            )
        return payload
    except ChromeProcessSessionError:
        raise
    except Exception as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_request_failed"
        ) from exc
    finally:
        connection.close()


def _is_approved_1688_page_target(value: Any) -> bool:
    if not isinstance(value, Mapping) or value.get("type") != "page":
        return False
    raw_url = value.get("url")
    if not isinstance(raw_url, str) or not raw_url or len(raw_url) > 4096:
        return False
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold()
    return bool(
        parsed.scheme.casefold() == "https"
        and host == "www.1688.com"
        and port in {None, 443}
        and parsed.username is None
        and parsed.password is None
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
    )


def _validated_devtools_target_id(value: Mapping[str, Any]) -> str:
    candidate = value.get("id")
    if (
        not isinstance(candidate, str)
        or _DEVTOOLS_TARGET_ID.fullmatch(candidate) is None
    ):
        raise ChromeProcessSessionError(
            "interactive_chrome_landing_target_validation_failed"
        )
    return candidate


def _landing_target_ready_fields(result: str) -> dict[str, str]:
    retry_count = getattr(result, "retry_count", 0)
    elapsed_bucket = getattr(result, "elapsed_bucket", "under_1s")
    return {
        "transport": "browser_cdp",
        "operation": "activate",
        "result_category": "ready",
        "retry_count": str(
            max(0, min(int(retry_count), _LANDING_TARGET_MAX_RETRIES))
        ),
        "target_result": (
            str(result)
            if str(result) in {"reused", "created_and_activated"}
            else "invalid"
        ),
        "elapsed_bucket": (
            elapsed_bucket
            if elapsed_bucket in {"under_1s", "1_to_5s", "5_to_12s", "12_to_15s"}
            else "under_1s"
        ),
    }


def _landing_target_failure_fields(error: BaseException) -> dict[str, str]:
    operation = getattr(error, "operation", "list")
    retry_count = getattr(error, "retry_count", 0)
    reason = str(error) if isinstance(error, ChromeProcessSessionError) else ""
    return {
        "transport": "browser_cdp" if operation == "activate" else "devtools_http",
        "operation": (
            operation if operation in {"list", "create", "activate"} else "list"
        ),
        "result_category": (
            "validation_failed"
            if reason == "interactive_chrome_landing_target_validation_failed"
            else "protocol_error"
            if reason == "interactive_chrome_landing_target_protocol_error"
            else "request_failed"
        ),
        "retry_count": str(
            max(0, min(int(retry_count), _LANDING_TARGET_MAX_RETRIES))
        ),
    }


def _fetch_json_version_sync(port: int) -> Mapping[str, Any]:
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2.0)
    try:
        connection.request(
            "GET",
            "/json/version",
            headers={"Host": f"127.0.0.1:{int(port)}"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ChromeProcessSessionError("interactive_chrome_version_endpoint_invalid")
        payload = response.read(_MAX_DEVTOOLS_VERSION_BYTES + 1)
        if len(payload) > _MAX_DEVTOOLS_VERSION_BYTES:
            raise ChromeProcessSessionError("interactive_chrome_version_endpoint_invalid")
        parsed = json.loads(payload.decode("utf-8"))
    except ChromeProcessSessionError:
        raise
    except Exception as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_version_endpoint_unavailable"
        ) from exc
    finally:
        connection.close()
    if not isinstance(parsed, dict):
        raise ChromeProcessSessionError("interactive_chrome_version_endpoint_invalid")
    return parsed


def _validated_version_websocket_url(
    version: Mapping[str, Any],
    endpoint: DevToolsEndpoint,
) -> str:
    candidate = str(version.get("webSocketDebuggerUrl") or "").strip()
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError as exc:
        raise ChromeProcessSessionError(
            "interactive_chrome_version_websocket_invalid"
        ) from exc
    if (
        parsed.scheme.casefold() != "ws"
        or (parsed.hostname or "").casefold() != "127.0.0.1"
        or port != endpoint.port
        or parsed.path != endpoint.browser_path
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ChromeProcessSessionError(
            "interactive_chrome_version_websocket_mismatch"
        )
    return candidate


def _devtools_version_candidate_diagnostics(
    version: Mapping[str, Any],
    endpoint: DevToolsEndpoint,
) -> dict[str, str]:
    """Return categorical diagnostics without exposing the CDP endpoint."""

    candidate = str(version.get("webSocketDebuggerUrl") or "").strip()
    fields = {
        "candidate_present": "true" if candidate else "false",
        "scheme_is_ws": "false",
        "host_category": "missing",
        "port_match": "false",
        "path_match": "false",
        "path_shape_valid": "false",
        "credentials_present": "false",
        "query_present": "false",
        "fragment_present": "false",
    }
    if not candidate:
        return fields
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname
    except ValueError:
        fields["host_category"] = "invalid"
        return fields

    fields["scheme_is_ws"] = "true" if parsed.scheme.casefold() == "ws" else "false"
    fields["host_category"] = _devtools_hostname_category(hostname)
    try:
        port = parsed.port
    except ValueError:
        port = None
    fields["port_match"] = "true" if port == endpoint.port else "false"
    fields["path_match"] = "true" if parsed.path == endpoint.browser_path else "false"
    fields["path_shape_valid"] = (
        "true" if _DEVTOOLS_BROWSER_PATH.fullmatch(parsed.path) is not None else "false"
    )
    fields["credentials_present"] = (
        "true"
        if parsed.username is not None or parsed.password is not None
        else "false"
    )
    fields["query_present"] = "true" if parsed.query else "false"
    fields["fragment_present"] = "true" if parsed.fragment else "false"
    return fields


def _devtools_hostname_category(hostname: str | None) -> str:
    if hostname is None:
        return "missing"
    if hostname.casefold() == "localhost":
        return "localhost"
    try:
        address = ip_address(hostname)
    except ValueError:
        return "other"
    if not address.is_loopback:
        return "other"
    return "ipv4_loopback" if address.version == 4 else "ipv6_loopback"


def _linux_loopback_listener_owned_by(
    port: int,
    owned: set[OwnedChromeProcess],
) -> bool:
    if os.name == "nt" or not owned:
        return False
    listener_inodes = _linux_ipv4_loopback_listener_inodes(int(port))
    if not listener_inodes:
        return False
    for process in owned:
        if _linux_process_start_token(process.process_id) != process.start_token:
            continue
        if listener_inodes.intersection(
            _linux_process_socket_inodes(process.process_id)
        ):
            return True
    return False


def _linux_process_socket_inodes(process_id: int) -> set[str]:
    fd_root = Path("/proc") / str(int(process_id)) / "fd"
    try:
        descriptors = tuple(fd_root.iterdir())
    except OSError:
        return set()
    inodes: set[str] = set()
    for descriptor in descriptors:
        try:
            target = os.readlink(descriptor)
        except OSError:
            continue
        match = re.fullmatch(r"socket:\[(\d+)\]", target)
        if match is not None:
            inodes.add(match.group(1))
    return inodes


def _linux_ipv4_loopback_listener_inodes(port: int) -> set[str]:
    try:
        lines = Path("/proc/net/tcp").read_text(encoding="ascii").splitlines()[1:]
    except (OSError, UnicodeError):
        return set()
    expected_port = f"{int(port):04X}"
    inodes: set[str] = set()
    for line in lines:
        fields = line.split()
        if len(fields) <= 9:
            continue
        local_address = fields[1].upper()
        state = fields[3].upper()
        if local_address == f"0100007F:{expected_port}" and state == "0A":
            inode = fields[9]
            if inode.isdigit() and inode != "0":
                inodes.add(inode)
    return inodes


def _linux_process_start_token(process_id: int) -> str | None:
    try:
        raw_stat = (Path("/proc") / str(int(process_id)) / "stat").read_text(
            encoding="utf-8"
        )
        close_paren = raw_stat.rfind(")")
        fields = raw_stat[close_paren + 2 :].split()
        return fields[19]
    except (OSError, ValueError, IndexError):
        return None


def _owned_process_tree(
    snapshot: Sequence[ChromeProcessRecord],
    root_process_id: int,
) -> set[OwnedChromeProcess]:
    by_pid = {item.process_id: item for item in snapshot}
    if root_process_id not in by_pid:
        return set()
    owned_ids = {root_process_id}
    changed = True
    while changed:
        changed = False
        for item in snapshot:
            if item.process_id not in owned_ids and item.parent_process_id in owned_ids:
                owned_ids.add(item.process_id)
                changed = True
    return {
        OwnedChromeProcess(item.process_id, item.start_token)
        for item in snapshot
        if item.process_id in owned_ids
    }


def _live_owned_processes(
    snapshot: Sequence[ChromeProcessRecord],
    owned: set[OwnedChromeProcess],
) -> set[OwnedChromeProcess]:
    live_tokens = {(item.process_id, item.start_token) for item in snapshot}
    return {
        item
        for item in owned
        if (item.process_id, item.start_token) in live_tokens
    }


def _owned_tree_uses_profile(
    snapshot: Sequence[ChromeProcessRecord],
    owned: set[OwnedChromeProcess],
    user_data_dir: Path,
) -> bool:
    owned_tokens = {(item.process_id, item.start_token) for item in owned}
    return any(
        (item.process_id, item.start_token) in owned_tokens
        and _arguments_use_user_data_dir(item.arguments, user_data_dir)
        for item in snapshot
    )


def _arguments_use_user_data_dir(
    arguments: Sequence[str],
    expected: Path,
) -> bool:
    expected_path = _normalized_path_for_compare(expected)
    for index, argument in enumerate(arguments):
        value: str | None = None
        if argument.startswith("--user-data-dir="):
            value = argument.split("=", 1)[1]
        elif argument == "--user-data-dir" and index + 1 < len(arguments):
            value = arguments[index + 1]
        if value and _normalized_path_for_compare(Path(value)) == expected_path:
            return True
    return False


def _normalized_path_for_compare(path: Path) -> str:
    value = str(path.expanduser().resolve(strict=False))
    return os.path.normcase(value)


def _system_process_snapshot() -> tuple[ChromeProcessRecord, ...]:
    return _windows_process_snapshot() if os.name == "nt" else _linux_process_snapshot()


def _linux_process_snapshot() -> tuple[ChromeProcessRecord, ...]:
    records: list[ChromeProcessRecord] = []
    for proc_dir in Path("/proc").glob("[0-9]*"):
        try:
            process_id = int(proc_dir.name)
            raw_stat = (proc_dir / "stat").read_text(encoding="utf-8")
            close_paren = raw_stat.rfind(")")
            stat_fields = raw_stat[close_paren + 2 :].split()
            parent_process_id = int(stat_fields[1])
            start_token = stat_fields[19]
            arguments = tuple(
                part.decode("utf-8", errors="replace")
                for part in (proc_dir / "cmdline").read_bytes().split(b"\x00")
                if part
            )
        except (OSError, ValueError, IndexError):
            continue
        if arguments:
            records.append(
                ChromeProcessRecord(
                    process_id=process_id,
                    parent_process_id=parent_process_id,
                    arguments=arguments,
                    start_token=start_token,
                )
            )
    return tuple(records)


def _windows_process_snapshot() -> tuple[ChromeProcessRecord, ...]:
    script = (
        "$ErrorActionPreference='Stop'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine } | "
        "Select-Object ProcessId,ParentProcessId,CreationDate,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        parsed = json.loads(completed.stdout or "[]") if completed.returncode == 0 else []
    except Exception:
        return ()
    rows = (parsed,) if isinstance(parsed, dict) else tuple(parsed or ())
    records: list[ChromeProcessRecord] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            process_id = int(row.get("ProcessId") or 0)
            parent_process_id = int(row.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            continue
        command_line = str(row.get("CommandLine") or "").strip()
        if process_id <= 0 or not command_line:
            continue
        records.append(
            ChromeProcessRecord(
                process_id=process_id,
                parent_process_id=parent_process_id,
                arguments=_windows_command_arguments(command_line),
                start_token=str(row.get("CreationDate") or "unknown"),
            )
        )
    return tuple(records)


def _windows_command_arguments(command_line: str) -> tuple[str, ...]:
    import re

    return tuple(
        (match.group(1) or match.group(2) or match.group(3) or "").strip()
        for match in re.finditer(r'"([^"]*)"|\'([^\']*)\'|(\S+)', command_line)
    )


def _signal_process(process_id: int, requested_signal: int) -> None:
    if os.name == "nt":
        os.kill(int(process_id), 15)
        return
    os.kill(int(process_id), requested_signal)


async def _stop_unattached_process(
    process: Any,
    *,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
    wait_seconds: float,
) -> _RootPopenReapResult:
    root_reap = await _reap_root_popen(
        process,
        wait_seconds=0.0,
        sleep=sleep,
        clock=clock,
    )
    if root_reap.reaped:
        return root_reap
    try:
        process.terminate()
    except Exception:
        pass
    root_reap = await _reap_root_popen(
        process,
        wait_seconds=wait_seconds,
        sleep=sleep,
        clock=clock,
    )
    if root_reap.reaped:
        return root_reap
    try:
        process.kill()
    except Exception:
        pass
    return await _reap_root_popen(
        process,
        wait_seconds=wait_seconds,
        sleep=sleep,
        clock=clock,
    )


async def _reap_root_popen(
    process: Any,
    *,
    wait_seconds: float,
    sleep: Callable[[float], Awaitable[None]],
    clock: Callable[[], float],
) -> _RootPopenReapResult:
    """Use the original Popen handle to reap its exact child, with a hard bound."""

    already_reaped = getattr(process, "returncode", None) is not None
    loop = asyncio.get_running_loop()
    logical_deadline = clock() + max(0.0, float(wait_seconds))
    wall_deadline = loop.time() + max(0.0, float(wait_seconds))
    while True:
        poll_failed = False
        try:
            return_code = process.poll()
        except Exception:
            poll_failed = True
            return_code = None
        if return_code is not None:
            try:
                process.wait(timeout=0)
            except subprocess.TimeoutExpired:
                pass
            except Exception:
                return _RootPopenReapResult(False, "wait_failed")
            else:
                return _RootPopenReapResult(
                    True,
                    "already_reaped" if already_reaped else "reaped",
                )
        try:
            process.wait(timeout=0)
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return _RootPopenReapResult(False, "wait_failed")
        else:
            return _RootPopenReapResult(
                True,
                "already_reaped" if already_reaped else "reaped",
            )
        remaining = min(
            logical_deadline - clock(),
            wall_deadline - loop.time(),
        )
        if remaining <= 0:
            return _RootPopenReapResult(
                False,
                "poll_failed" if poll_failed else "timeout",
            )
        await sleep(min(0.05, remaining))


async def _stop_owned_processes(
    owned: set[OwnedChromeProcess],
    *,
    snapshotter: ProcessSnapshotter,
    signaler: ProcessSignaler,
    sleep: Callable[[float], Awaitable[None]],
) -> set[OwnedChromeProcess]:
    remaining = _live_owned_processes(snapshotter(), owned)
    for requested_signal in (PROCESS_TERMINATE_SIGNAL, PROCESS_KILL_SIGNAL):
        for item in sorted(remaining, key=lambda value: value.process_id, reverse=True):
            try:
                signaler(item.process_id, requested_signal)
            except (ProcessLookupError, OSError, PermissionError):
                pass
        for _ in range(20):
            remaining = _live_owned_processes(snapshotter(), owned)
            if not remaining:
                return set()
            await sleep(0.05)
    return _live_owned_processes(snapshotter(), owned)


def _bounded_positive_seconds(
    value: float | None,
    *,
    configured_name: str,
    default: float,
    maximum: float,
) -> float:
    raw: float | str | None = value
    if raw is None:
        raw = getenv(configured_name, "").strip() or default
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        parsed = default
    if not 0 < parsed <= maximum:
        return default
    return parsed
