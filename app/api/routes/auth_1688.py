from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.websockets import WebSocketDisconnect

from app.core.config import require_public_1688_auth_base_url
from app.services.interactive_connect_access import (
    PROTECTED_1688_NOVNC_DISPLAY,
    interactive_connect_access_registry,
)
from app.services.user_1688_auth_browser_service import (
    AuthBrowserEmailOtpError,
    AuthBrowserQrRefreshError,
    log_automatic_warm_relaunch_suppressed,
    user_1688_auth_browser_broker,
)
from app.services.user_1688_session_service import (
    User1688AuthSessionConsumeStatus,
    consume_user_1688_auth_session_token,
    get_accessible_auth_session_by_token,
    get_auth_session_by_token,
    mark_auth_session_expired,
)


router = APIRouter(tags=["1688-auth"])

_HTML_MEDIA_TYPE = "text/html; charset=utf-8"
_EXPIRED_LINK_MESSAGE = (
    "This login link expired. Go back to Telegram and run /connect_1688 again."
)
_SECURITY_VERIFICATION_MESSAGE = (
    "Taobao requires additional security verification. This verification method "
    "must be completed manually."
)
_EMAIL_VERIFICATION_MESSAGE = "Taobao requires an email verification code."
_PHONE_BINDING_REQUIRED_MESSAGE = (
    "Alibaba requires you to bind a mobile phone before login can finish. "
    "Complete this manually in the open browser, then click Check login now."
)
_PHONE_BINDING_AMBIGUOUS_MESSAGE = (
    "Alibaba requires manual security verification, but the phone-binding page "
    "structure could not be identified safely. Continue only in the open browser; "
    "no automatic action was taken."
)
_EMAIL_OTP_ACTION_HEADER = "x-1688-auth-action"
_EMAIL_OTP_ACTION_HEADER_VALUE = "email-otp"
_FRESH_QR_ACTION_HEADER_VALUE = "fresh-qr"
_EMAIL_OTP_PATTERN = re.compile(r"[0-9]{6}")
_NOVNC_UPSTREAM_WEBSOCKET = "ws://127.0.0.1:6080/websockify"
_PROTECTED_NOVNC_ORIGINAL_PATH = re.compile(
    r"^/auth/1688/(?P<raw_token>[A-Za-z0-9_-]{1,128})/"
    r"(?:novnc-websocket|desktop/(?P<asset>[A-Za-z0-9._~/-]+))$"
)

AUTH_1688_SUCCESS_TITLE = "Подключение 1688"
AUTH_1688_SUCCESS_LINES = (
    "Ссылка активна.",
    "Ваш личный профиль 1688 подготовлен.",
    "На следующем этапе здесь откроется серверный браузер для входа в 1688.",
    "Не вводите пароль в Telegram. Вход будет выполняться только на этой защищенной странице.",
    "Пока удаленный браузер еще не подключен.",
)

_FAILURE_PAGES: dict[User1688AuthSessionConsumeStatus, tuple[str, str]] = {
    User1688AuthSessionConsumeStatus.INVALID: (
        "Ссылка недействительна.",
        "Ссылка недействительна. Вернитесь в Telegram и нажмите «Подключить 1688» еще раз.",
    ),
    User1688AuthSessionConsumeStatus.EXPIRED: (
        "Ссылка истекла.",
        "Ссылка истекла. Вернитесь в Telegram и создайте новую ссылку.",
    ),
    User1688AuthSessionConsumeStatus.REVOKED: (
        "Ссылка отозвана.",
        "Ссылка отозвана. Вернитесь в Telegram и создайте новую ссылку.",
    ),
    User1688AuthSessionConsumeStatus.ALREADY_USED: (
        "Ссылка уже была открыта.",
        "Ссылка уже была открыта. Вернитесь в Telegram и создайте новую ссылку, если нужно повторить вход.",
    ),
}


@router.get("/auth/1688/{raw_token}/status")
async def get_1688_auth_status(raw_token: str) -> JSONResponse:
    session = await _require_reconcilable_auth_session(raw_token)
    status = await _get_runtime_state(session)
    if status.status == "connected":
        return JSONResponse(_status_payload(status), headers={"Cache-Control": "no-store"})
    if session.is_expired or str(session.status) == "expired":
        if str(session.status) != "expired":
            await mark_auth_session_expired(session.id)
        raise _expired_auth_token_error()
    if _automatic_warm_relaunch_is_suppressed(status):
        log_automatic_warm_relaunch_suppressed(session, status)
    elif not status.runtime_active and status.status not in {"connected", "failed", "stale_runtime"}:
        status = await user_1688_auth_browser_broker.start(session)
    return JSONResponse(
        _status_payload(status),
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/auth/1688/{raw_token}/novnc-authorize",
    include_in_schema=False,
)
async def authorize_1688_novnc_session(raw_token: str) -> Response:
    """Authorization subrequest for the externally managed noVNC proxy."""

    await _require_authorized_novnc_runtime(raw_token)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/_internal/authorize-1688-novnc", include_in_schema=False)
async def authorize_internal_1688_novnc_session(request: Request) -> Response:
    """Authorize only a protected URI supplied by the loopback Nginx edge."""

    if not _request_client_is_loopback(request):
        raise _novnc_authorization_error()
    raw_token = _protected_novnc_token_from_original_uri(
        request.headers.get("x-original-uri", "")
    )
    if raw_token is None:
        raise _novnc_authorization_error()
    await _require_authorized_novnc_runtime(raw_token)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.websocket("/auth/1688/{raw_token}/novnc-websocket")
async def proxy_1688_novnc_websocket(
    websocket: WebSocket,
    raw_token: str,
) -> None:
    if not _websocket_origin_is_allowed(websocket):
        await websocket.close(code=1008)
        return

    try:
        session, _status = await _require_authorized_novnc_runtime(raw_token)
    except HTTPException:
        await websocket.close(code=1008)
        return
    access_lease = await interactive_connect_access_registry.register_connection(
        session.id
    )
    if access_lease is None:
        await websocket.close(code=1008)
        return

    requested_protocols = {
        item.strip().casefold()
        for item in str(websocket.headers.get("sec-websocket-protocol", "")).split(",")
        if item.strip()
    }
    subprotocol = "binary" if "binary" in requested_protocols else None
    accepted = False
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                _NOVNC_UPSTREAM_WEBSOCKET,
                protocols=("binary",),
                autoping=True,
            ) as upstream:
                await websocket.accept(subprotocol=subprotocol)
                accepted = True
                await _relay_revocable_novnc_websocket(
                    websocket,
                    upstream,
                    revoked=access_lease.revoked,
                )
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        raise
    except Exception:
        if not accepted:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
    finally:
        await access_lease.release()


async def _require_authorized_novnc_runtime(raw_token: str):
    """Return the exact active interactive runtime for this capability session."""

    session = await get_accessible_auth_session_by_token(raw_token)
    if session is None:
        raise _novnc_authorization_error()

    status = await _get_runtime_state(session)
    try:
        runtime_session_id = int(getattr(status, "auth_session_id", 0) or 0)
        token_session_id = int(session.id)
        runtime_user_id = int(getattr(status, "telegram_user_id", 0) or 0)
        token_user_id = int(session.telegram_user_id)
        runtime_profile = Path(
            str(getattr(status, "profile_dir", "") or "")
        ).expanduser().resolve(strict=False)
        token_profile = Path(str(session.profile_dir)).expanduser().resolve(strict=False)
    except (AttributeError, TypeError, ValueError):
        raise _novnc_authorization_error() from None

    authorized = bool(
        runtime_session_id == token_session_id
        and runtime_user_id == token_user_id
        and runtime_profile == token_profile
        and getattr(status, "runtime_active", False)
        and getattr(status, "interactive_access_authorized", False)
        and getattr(status, "interactive_display", None)
        == PROTECTED_1688_NOVNC_DISPLAY
    )
    if not authorized:
        raise _novnc_authorization_error()
    return session, status


def _novnc_authorization_error() -> HTTPException:
    # Nginx auth_request accepts only 2xx, 401, or 403. Normalize every invalid,
    # expired, revoked, mismatched, and inactive capability to the same 403.
    return HTTPException(
        status_code=403,
        detail={
            "code": "interactive_browser_not_authorized",
            "message": "This Connect session does not own the interactive browser.",
        },
        headers={"Cache-Control": "no-store"},
    )


def _protected_novnc_token_from_original_uri(value: str) -> str | None:
    parsed = urlsplit(str(value or "").strip())
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return None
    match = _PROTECTED_NOVNC_ORIGINAL_PATH.fullmatch(parsed.path)
    if match is None:
        return None
    asset = match.group("asset")
    if asset is not None and any(
        segment in {"", ".", ".."} for segment in asset.split("/")
    ):
        return None
    return match.group("raw_token")


def _request_client_is_loopback(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    try:
        return ipaddress.ip_address(str(client.host)).is_loopback
    except ValueError:
        return False


def _websocket_origin_is_allowed(websocket: WebSocket) -> bool:
    origin = str(websocket.headers.get("origin", "")).strip()
    if not origin:
        return False
    try:
        expected = _normalized_public_origin(require_public_1688_auth_base_url())
        supplied = _normalized_websocket_origin(origin)
    except Exception:
        return False
    return supplied == expected


def _normalized_public_origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(str(value or "").strip())
    return _normalized_origin_parts(parsed, require_origin_only=False)


def _normalized_websocket_origin(value: str) -> tuple[str, str, int]:
    parsed = urlsplit(str(value or "").strip())
    return _normalized_origin_parts(parsed, require_origin_only=True)


def _normalized_origin_parts(parsed, *, require_origin_only: bool) -> tuple[str, str, int]:
    scheme = str(parsed.scheme or "").casefold()
    host = str(parsed.hostname or "").rstrip(".").casefold()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("invalid public origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("credentials are not allowed in public origins")
    if require_origin_only and (
        parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        raise ValueError("WebSocket Origin must contain only scheme and authority")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("invalid public origin port") from None
    return scheme, host, int(port or (443 if scheme == "https" else 80))


async def _relay_revocable_novnc_websocket(
    websocket: WebSocket,
    upstream: aiohttp.ClientWebSocketResponse,
    *,
    revoked: asyncio.Event,
) -> None:
    async def client_to_upstream() -> None:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            payload_bytes = message.get("bytes")
            payload_text = message.get("text")
            if payload_bytes is not None:
                await upstream.send_bytes(payload_bytes)
            elif payload_text is not None:
                await upstream.send_str(payload_text)

    async def upstream_to_client() -> None:
        async for message in upstream:
            if message.type == aiohttp.WSMsgType.BINARY:
                await websocket.send_bytes(bytes(message.data))
            elif message.type == aiohttp.WSMsgType.TEXT:
                await websocket.send_text(str(message.data))
            elif message.type in {
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            }:
                return

    client_task = asyncio.create_task(client_to_upstream())
    upstream_task = asyncio.create_task(upstream_to_client())
    revoke_task = asyncio.create_task(revoked.wait())
    tasks = (client_task, upstream_task, revoke_task)
    try:
        done, _pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if revoke_task in done and revoked.is_set():
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
        elif upstream_task in done:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await upstream.close()


def _automatic_warm_relaunch_is_suppressed(status) -> bool:
    return bool(
        not status.runtime_active
        and status.status
        in {
            "workspace_verification_pending",
            "login_required",
            "phone_binding_required",
            "security_verification_required",
            "verification_in_progress",
            "verification_still_required",
            "email_verification_required",
        }
    )


@router.post("/auth/1688/{raw_token}/check-login")
async def check_1688_login(raw_token: str) -> JSONResponse:
    session = await _require_reconcilable_auth_session(raw_token)
    status = await _check_login_state(session)
    if status.status != "connected" and (session.is_expired or str(session.status) == "expired"):
        if str(session.status) != "expired":
            await mark_auth_session_expired(session.id)
        raise _expired_auth_token_error()
    return JSONResponse(
        {"ok": True, **_status_payload(status)},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/1688/{raw_token}/check-workspace")
async def check_1688_workspace(raw_token: str) -> JSONResponse:
    session = await _require_accessible_auth_session(raw_token)
    status = await user_1688_auth_browser_broker.check_workspace_for_session(
        session
    )
    return JSONResponse(
        {"ok": True, **_status_payload(status)},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/1688/{raw_token}/email-verification/request-code")
async def request_1688_email_verification_code(
    raw_token: str,
    request: Request,
) -> JSONResponse:
    _require_email_otp_action_request(request)
    session = await _require_accessible_auth_session(raw_token)
    try:
        status = await user_1688_auth_browser_broker.request_email_verification_code_for_session(
            session
        )
    except AuthBrowserEmailOtpError as exc:
        return _email_otp_error_response(exc)
    return JSONResponse(
        {
            "ok": True,
            **_status_payload(status),
            "message": "Verification code requested. Check your email.",
            "retry_after_seconds": max(
                1,
                int(status.email_code_request_cooldown_seconds or 0),
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/1688/{raw_token}/email-verification/submit-code")
async def submit_1688_email_verification_code(
    raw_token: str,
    request: Request,
) -> JSONResponse:
    _require_email_otp_action_request(request)
    session = await _require_accessible_auth_session(raw_token)
    otp_code = await _read_email_otp_code(request)
    try:
        status = await user_1688_auth_browser_broker.submit_email_verification_code_for_session(
            session,
            otp_code,
        )
    except AuthBrowserEmailOtpError as exc:
        return _email_otp_error_response(exc)
    finally:
        otp_code = ""
    payload = _status_payload(status)
    return JSONResponse(
        {
            "ok": True,
            **payload,
            "result": "email_otp_submitted_confirmed",
            "message": payload.get("message")
            or "Verification submitted. Authentication is still being checked.",
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/auth/1688/{raw_token}/screenshot")
async def get_1688_auth_screenshot(raw_token: str) -> Response:
    session = await _require_accessible_auth_session(raw_token)
    status = await _get_runtime_state(session)
    if status.status in {"security_verification_required", "email_verification_required"}:
        return JSONResponse(
            {
                "ok": False,
                **_status_payload(status),
                "error": "screenshot_unavailable_during_verification",
                "message": "The browser screenshot is hidden during security verification.",
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    screenshot = await user_1688_auth_browser_broker.get_screenshot(session)
    if not screenshot:
        if status.status == "failed":
            return JSONResponse(
                {
                    "ok": False,
                    **_status_payload(status),
                    "error": "auth_browser_failed",
                    "message": _operation_error_message("auth_browser_failed"),
                },
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        if not status.runtime_active and status.status not in {"connected", "failed", "stale_runtime"}:
            status = await user_1688_auth_browser_broker.start(session)
        code = 202 if status.status == "browser_starting" or status.runtime_active else 409
        stale_runtime = status.status == "stale_runtime"
        return JSONResponse(
            {
                "ok": False,
                **_status_payload(status),
                "error": (
                    "auth_browser_starting"
                    if code == 202
                    else "auth_runtime_missing_profile_busy"
                    if stale_runtime
                    else "screenshot_unavailable"
                ),
                "message": (
                    "Auth browser is starting; retry soon."
                    if code == 202
                    else _operation_error_message("auth_runtime_missing_profile_busy")
                    if stale_runtime
                    else "No screenshot is available for the current auth state."
                ),
            },
            status_code=code,
            headers={"Cache-Control": "no-store"},
        )
    return Response(
        content=screenshot,
        media_type="image/png",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.post("/auth/1688/{raw_token}/refresh-qr")
async def refresh_1688_qr(raw_token: str) -> JSONResponse:
    session = await _require_accessible_auth_session(raw_token)
    try:
        refresh_method = getattr(
            user_1688_auth_browser_broker,
            "refresh_qr_for_session",
            user_1688_auth_browser_broker.refresh_qr,
        )
        status = await refresh_method(session)
    except AuthBrowserQrRefreshError as exc:
        return JSONResponse(
            {
                "ok": False,
                "error": exc.code,
                "status": exc.status,
                "recoverable": exc.recoverable,
                "message": _operation_error_message(exc.code),
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"ok": True, **_status_payload(status)},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/1688/{raw_token}/start-fresh-qr")
async def start_fresh_1688_qr_login(
    raw_token: str,
    request: Request,
) -> JSONResponse:
    _require_auth_action_request(request, _FRESH_QR_ACTION_HEADER_VALUE)
    session = await _require_accessible_auth_session(raw_token)
    try:
        status = (
            await user_1688_auth_browser_broker.start_fresh_qr_login_for_session(
                session
            )
        )
    except AuthBrowserQrRefreshError as exc:
        return JSONResponse(
            {
                "ok": False,
                "error": exc.code,
                "status": exc.status,
                "recoverable": exc.recoverable,
                "message": _operation_error_message(exc.code),
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"ok": True, "fresh_qr_started": True, **_status_payload(status)},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/1688/{raw_token}/restart")
async def restart_1688_auth_browser(raw_token: str) -> JSONResponse:
    session = await _require_accessible_auth_session(raw_token)
    try:
        status = await user_1688_auth_browser_broker.restart_runtime_for_session(session)
    except AuthBrowserQrRefreshError as exc:
        return JSONResponse(
            {
                "ok": False,
                "error": exc.code,
                "status": exc.status,
                "recoverable": exc.recoverable,
                "message": _operation_error_message(exc.code),
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"ok": True, "restarted": True, **_status_payload(status)},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/auth/1688/{raw_token:path}", response_class=HTMLResponse)
async def open_1688_auth_link(raw_token: str) -> HTMLResponse:
    result = await consume_user_1688_auth_session_token(raw_token)
    session = result.session
    if result.status == User1688AuthSessionConsumeStatus.ALREADY_USED:
        session = await get_accessible_auth_session_by_token(raw_token)

    if session is None:
        return HTMLResponse(
            content=_render_auth_1688_page(result.status),
            media_type=_HTML_MEDIA_TYPE,
            status_code=_failure_http_status(result.status),
            headers={"Cache-Control": "no-store"},
        )

    if str(session.status) == "connected":
        return HTMLResponse(
            content=_html_page("Login link expired", (_EXPIRED_LINK_MESSAGE,)),
            media_type=_HTML_MEDIA_TYPE,
            status_code=410,
            headers={"Cache-Control": "no-store"},
        )

    try:
        broker_status = await user_1688_auth_browser_broker.start(session)
    except ValueError:
        return HTMLResponse(
            content=_html_page("1688 auth failed", ("The configured browser profile is invalid.",)),
            media_type=_HTML_MEDIA_TYPE,
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )

    return HTMLResponse(
        content=_auth_browser_page(
            raw_token=raw_token,
            masked_profile=_masked_profile_id(session.telegram_user_id),
            initial_status=broker_status.status,
            screenshot_available=broker_status.screenshot_available,
            qr_expired=broker_status.qr_expired,
            qr_scanned=broker_status.qr_scanned,
            phone_confirmation_pending=broker_status.phone_confirmation_pending,
            masked_email=broker_status.masked_email,
            email_code_request_cooldown_seconds=(
                broker_status.email_code_request_cooldown_seconds
            ),
            post_otp_reason_code=broker_status.post_otp_reason_code,
            initial_error_code=broker_status.last_error,
            connect_engine=getattr(broker_status, "connect_engine", "playwright"),
            interactive_display=getattr(broker_status, "interactive_display", None),
            interactive_access_authorized=getattr(
                broker_status,
                "interactive_access_authorized",
                False,
            ),
        ),
        media_type=_HTML_MEDIA_TYPE,
        headers={"Cache-Control": "no-store"},
    )


def _render_auth_1688_page(status: User1688AuthSessionConsumeStatus) -> str:
    if status == User1688AuthSessionConsumeStatus.VALID:
        return _html_page(AUTH_1688_SUCCESS_TITLE, AUTH_1688_SUCCESS_LINES)
    title, body = _FAILURE_PAGES.get(status, _FAILURE_PAGES[User1688AuthSessionConsumeStatus.INVALID])
    return _html_page(title, (body, _EXPIRED_LINK_MESSAGE))


async def _require_accessible_auth_session(raw_token: str):
    session = await get_accessible_auth_session_by_token(raw_token)
    if session is not None:
        return session

    result = await consume_user_1688_auth_session_token(raw_token)
    status = result.status
    code = "auth_token_invalid"
    http_status = 404
    if status == User1688AuthSessionConsumeStatus.EXPIRED:
        code = "auth_token_expired"
        http_status = 410
    elif status == User1688AuthSessionConsumeStatus.REVOKED:
        code = "auth_token_revoked"
        http_status = 403
    raise HTTPException(
        status_code=http_status,
        detail={"code": code, "message": _EXPIRED_LINK_MESSAGE},
    )


async def _require_reconcilable_auth_session(raw_token: str):
    session = await get_auth_session_by_token(raw_token)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "auth_token_invalid", "message": _EXPIRED_LINK_MESSAGE},
        )
    if str(session.status) == "revoked":
        raise HTTPException(
            status_code=403,
            detail={"code": "auth_token_revoked", "message": _EXPIRED_LINK_MESSAGE},
        )
    return session


def _expired_auth_token_error() -> HTTPException:
    return HTTPException(
        status_code=410,
        detail={"code": "auth_token_expired", "message": _EXPIRED_LINK_MESSAGE},
    )


def _require_email_otp_action_request(request: Request) -> None:
    _require_auth_action_request(request, _EMAIL_OTP_ACTION_HEADER_VALUE)


def _require_auth_action_request(request: Request, expected_action: str) -> None:
    if request.headers.get(_EMAIL_OTP_ACTION_HEADER, "") != expected_action:
        raise HTTPException(
            status_code=403,
            detail={"code": "csrf_check_failed", "message": "This action request is not allowed."},
        )
    fetch_site = request.headers.get("sec-fetch-site", "").strip().casefold()
    if fetch_site in {"cross-site", "none"}:
        raise HTTPException(
            status_code=403,
            detail={"code": "csrf_check_failed", "message": "This action request is not allowed."},
        )
    origin = request.headers.get("origin", "").strip()
    if origin:
        # Never trust a client-supplied X-Forwarded-Host here. Nginx replaces
        # Host with the configured public hostname, and Uvicorn accepts the
        # forwarded scheme only from the loopback proxy.
        request_host = (request.headers.get("host") or request.url.netloc).strip()
        try:
            supplied_origin = _normalized_websocket_origin(origin)
            request_origin = _normalized_websocket_origin(
                f"{request.url.scheme}://{request_host}"
            )
        except (TypeError, ValueError):
            supplied_origin = None
            request_origin = None
        if supplied_origin is None or supplied_origin != request_origin:
            raise HTTPException(
                status_code=403,
                detail={"code": "csrf_check_failed", "message": "This action request is not allowed."},
            )


async def _read_email_otp_code(request: Request) -> str:
    try:
        payload = await request.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail={"code": "email_otp_invalid", "message": "Enter exactly six digits."},
        )
    candidate = payload.pop("code", None)
    payload.clear()
    if not isinstance(candidate, str) or _EMAIL_OTP_PATTERN.fullmatch(candidate) is None:
        candidate = ""
        raise HTTPException(
            status_code=422,
            detail={"code": "email_otp_invalid", "message": "Enter exactly six digits."},
        )
    return candidate


def _email_otp_error_response(exc: AuthBrowserEmailOtpError) -> JSONResponse:
    status_code = 409
    if exc.code in {"email_code_request_cooldown", "email_code_cooldown_active"}:
        status_code = 429
    elif exc.code == "email_otp_invalid":
        status_code = 422
    retry_after = max(0, int(exc.retry_after_seconds))
    payload: dict[str, object] = {
        "ok": False,
        "error": exc.code,
        "message": _email_otp_error_message(exc.code),
    }
    if exc.status is not None:
        payload["status"] = exc.status
    if retry_after:
        payload["retry_after_seconds"] = retry_after
    headers = {"Cache-Control": "no-store"}
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _email_otp_error_message(code: str) -> str:
    messages = {
        "email_otp_invalid": "Enter exactly six digits.",
        "email_code_request_cooldown": "Please wait before requesting another code.",
        "email_code_cooldown_active": "Please wait before requesting another code.",
        "email_code_challenge_not_current": (
            "The email challenge is no longer current. Refresh login status and retry only if it is shown again."
        ),
        "email_code_runtime_mismatch": (
            "The login browser changed or stopped. Create a new login link and retry."
        ),
        "email_code_session_not_current": _EXPIRED_LINK_MESSAGE,
        "email_code_profile_mismatch": "The personal login profile could not be verified.",
        "email_code_control_not_found": (
            "Taobao's request-code control was not found on the active email challenge."
        ),
        "email_code_control_ambiguous": (
            "Taobao showed more than one request-code control, so nothing was clicked."
        ),
        "email_code_control_not_visible": (
            "Taobao's request-code control is not visible, so nothing was clicked."
        ),
        "email_code_control_disabled": (
            "Taobao's request-code control is disabled. Wait for the page to allow another request."
        ),
        "email_code_frame_detached": (
            "Taobao refreshed the verification frame before the request could finish. Refresh status and retry."
        ),
        "email_code_click_failed": "Taobao's request-code control could not be clicked safely.",
        "email_code_click_not_confirmed": (
            "Taobao did not confirm that a verification code was requested. No success was assumed."
        ),
        "email_code_captcha_detected": (
            "Taobao requires a CAPTCHA. Complete it manually in the secure browser."
        ),
        "email_code_request_failed": "The verification code could not be requested. Retry once.",
        "email_otp_challenge_not_current": (
            "The email challenge is no longer current. Refresh login status before retrying."
        ),
        "email_otp_runtime_mismatch": (
            "The login browser changed or stopped. Create a new login link and retry."
        ),
        "email_otp_session_not_current": _EXPIRED_LINK_MESSAGE,
        "email_otp_profile_mismatch": "The personal login profile could not be verified.",
        "email_otp_captcha_detected": (
            "Taobao requires a CAPTCHA. Complete it manually in the secure browser."
        ),
        "email_otp_surface_not_found": (
            "Taobao changed the email verification page. Manual verification is required."
        ),
        "email_otp_surface_ambiguous": (
            "Taobao showed more than one email verification form, so nothing was submitted."
        ),
        "email_otp_input_not_found": (
            "Taobao's verification-code field was not found. Manual verification is required."
        ),
        "email_otp_input_ambiguous": (
            "Taobao showed more than one verification-code field, so nothing was submitted."
        ),
        "email_otp_input_not_visible": (
            "Taobao's verification-code field is not visible. Refresh login status and retry."
        ),
        "email_otp_input_disabled": (
            "Taobao's verification-code field is unavailable. Refresh login status and retry."
        ),
        "email_otp_confirm_not_found": (
            "Taobao's confirmation control was not found. Manual verification is required."
        ),
        "email_otp_confirm_ambiguous": (
            "Taobao showed more than one confirmation control, so nothing was clicked."
        ),
        "email_otp_confirm_not_visible": (
            "Taobao's confirmation control is not visible. Refresh login status and retry."
        ),
        "email_otp_confirm_disabled": (
            "Taobao's confirmation control is disabled. Refresh login status and retry."
        ),
        "email_otp_frame_detached": (
            "Taobao refreshed the verification frame. Refresh login status and retry."
        ),
        "email_otp_fill_failed": "The verification code could not be entered safely. Retry once.",
        "email_otp_confirm_click_failed": (
            "Taobao's confirmation control could not be clicked safely. Retry once."
        ),
        "email_otp_submit_not_confirmed": (
            "Taobao did not confirm the verification code. Check the page and retry once."
        ),
        "email_otp_rejected": "The verification code was rejected. Check the code and try again.",
        "email_otp_expired": "The verification code expired. Request a new code.",
        "email_otp_requested_again_required": "Taobao requires a new verification code. Request one.",
        "email_otp_submitted_confirmed": "Verification accepted. Checking login status.",
        "email_otp_submit_failed": "The verification code could not be submitted. Retry once.",
        "auth_browser_runtime_not_active": "The login browser is no longer active. Create a new login link.",
        "auth_session_not_current": _EXPIRED_LINK_MESSAGE,
        "auth_session_profile_mismatch": "The personal login profile could not be verified.",
        "manual_verification_required": (
            "Taobao requires manual verification. The current challenge cannot be handled safely here."
        ),
    }
    return messages.get(str(code), "The verification action could not be completed safely.")


def _auth_browser_page(
    *,
    raw_token: str,
    masked_profile: str,
    initial_status: str,
    screenshot_available: bool,
    qr_expired: bool = False,
    runtime_active: bool = False,
    qr_scanned: bool = False,
    phone_confirmation_pending: bool = False,
    masked_email: str | None = None,
    email_code_request_cooldown_seconds: int = 0,
    post_otp_reason_code: str | None = None,
    initial_error_code: str | None = None,
    connect_engine: str = "playwright",
    interactive_display: str | None = None,
    interactive_access_authorized: bool = False,
) -> str:
    del raw_token  # The capability stays in the request URL, never in returned HTML.
    initial_status_json = json.dumps(str(initial_status))
    initial_display = escape(
        _status_display_label(
            "authenticated" if str(initial_status) == "connected" else str(initial_status)
        )
    )
    initial_qr_expired_json = json.dumps(bool(qr_expired))
    initial_screenshot_json = json.dumps(bool(screenshot_available))
    initial_qr_scanned_json = json.dumps(bool(qr_scanned))
    initial_phone_pending_json = json.dumps(bool(phone_confirmation_pending))
    initial_masked_email_json = json.dumps(_public_masked_email(masked_email) or "")
    initial_cooldown_json = json.dumps(
        max(0, int(email_code_request_cooldown_seconds or 0))
    )
    initial_post_otp_reason_json = json.dumps(str(post_otp_reason_code or ""))
    initial_connect_engine_json = json.dumps(
        "raw_chrome" if str(connect_engine) == "raw_chrome" else "playwright"
    )
    initial_interactive_access_json = json.dumps(
        bool(interactive_access_authorized)
    )
    interactive_connect = str(connect_engine) == "raw_chrome"
    initial_message_json = json.dumps(
        _public_status_message(
            initial_status,
            post_otp_reason_code,
            initial_error_code,
        )
        or ""
    )
    initial_challenge = initial_status in {
        "phone_binding_required",
        "security_verification_required",
        "verification_in_progress",
        "verification_still_required",
        "email_verification_required",
    }
    check_login_label = escape(_check_login_button_label(initial_status))
    image_style = "" if screenshot_available and not initial_challenge else "display:none"
    image_src = ""
    restart_style = (
        ""
        if initial_status in {"failed", "stale_runtime", "verification_still_required"}
        else "display:none"
    )
    fresh_qr_style = (
        "" if initial_status == "workspace_verification_pending" else "display:none"
    )
    refresh_qr_style = (
        "display:none"
        if interactive_connect or initial_challenge or initial_status == "workspace_verification_pending"
        else ""
    )
    if interactive_connect:
        fresh_qr_style = "display:none"
    screenshot_link_style = "display:none" if initial_challenge else ""
    email_style = (
        ""
        if initial_status == "email_verification_required" and not interactive_connect
        else "display:none"
    )
    interactive_style = "" if interactive_connect else "display:none"
    interactive_paragraph = (
        f'      <p class="warning" id="interactive-browser" style="{interactive_style}">'
        'Ниже — живой экран настоящего браузера на нашем сервере. Это не картинка: '
        'можно нажимать и вводить. Бот не видит и не хранит твой пароль.</p>\n'
        if interactive_connect
        else ""
    )
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "    <title>Подключение 1688</title>\n"
        "    <style>body{font-family:system-ui,sans-serif;max-width:920px;margin:24px auto;padding:0 16px;color:#172033}"
        ".card{border:1px solid #d8dee9;border-radius:12px;padding:20px;box-shadow:0 4px 20px #17203312}"
        "img{display:block;width:100%;height:auto;border:1px solid #d8dee9;border-radius:8px;margin-top:16px}"
        ".actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:16px 0}"
        "button{padding:12px 18px;border:0;border-radius:8px;background:#ff6a00;color:white;font-weight:700;cursor:pointer}"
        "button.secondary{background:#334155}button:disabled{opacity:.55;cursor:wait}"
        "input{box-sizing:border-box;width:100%;max-width:280px;padding:12px;border:1px solid #94a3b8;border-radius:8px;font-size:18px;letter-spacing:.15em}"
        ".otp-panel{margin:18px 0;padding:16px;border:1px solid #fdba74;border-radius:10px;background:#fff7ed}"
        ".full-link{font-weight:650;color:#b54708}"
        ".warning{color:#9a3412;font-weight:600}.muted{color:#5b6475}"
        ".success{color:#166534;font-weight:700}</style>\n"
        "    <style>.remote-desktop{display:none;width:100%;height:640px;border:1px solid #d8dee9;border-radius:8px;background:#0f172a}</style>\n"
        "  </head>\n"
        "  <body>\n"
        '    <main class="card">\n'
        "      <h1>Подключение 1688</h1>\n"
        f"      <p class=\"muted\">Профиль клиента {escape(str(masked_profile).replace('client_', '').replace('****', '••••'))}</p>\n"
        f"{interactive_paragraph}"
        '      <iframe class="remote-desktop" id="remote-desktop" title="Protected interactive 1688 browser" referrerpolicy="no-referrer" sandbox="allow-scripts allow-same-origin allow-forms allow-pointer-lock"></iframe>\n'
        f"      <p>Статус: <strong id=\"auth-status\">{initial_display}</strong></p>\n"
        '      <p id="result-message"></p>\n'
        "      <p>Отсканируй QR-код приложением 1688 или Taobao на телефоне.</p>\n"
        "      <p class=\"warning\">Никому не передавай эту ссылку.</p>\n"
        f'      <section class="otp-panel" id="email-verification" style="{email_style}">\n'
        f"        <p><strong>{escape(_EMAIL_VERIFICATION_MESSAGE)}</strong></p>\n"
        '        <p class="muted" id="masked-email"></p>\n'
        '        <div class="actions">\n'
        '          <button id="request-email-code" type="button">Request verification code</button>\n'
        '          <span class="muted" id="request-cooldown"></span>\n'
        '        </div>\n'
        '        <label for="email-code">Enter 6-digit code</label><br>\n'
        '        <input id="email-code" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="6" pattern="[0-9]{6}" aria-label="Enter 6-digit code">\n'
        '        <div class="actions"><button id="submit-email-code" type="button">Confirm code</button></div>\n'
        "      </section>\n"
        '      <div class="actions">\n'
        '        <button class="secondary" id="refresh-status" type="button">Обновить</button>\n'
        f'        <button id="refresh-qr" type="button" style="{refresh_qr_style}">Refresh 1688 QR</button>\n'
        f'        <button class="secondary" id="check-login" type="button">{check_login_label}</button>\n'
        f'        <button id="start-fresh-qr" type="button" style="{fresh_qr_style}">Start fresh QR login</button>\n'
        f'        <button class="secondary" id="restart-browser" type="button" style="{restart_style}">Retry with the same profile (Restart auth browser)</button>\n'
        f'        <a class="full-link" id="full-screenshot" href="" target="_blank" rel="noopener" style="{screenshot_link_style}">Открыть на весь экран</a>\n'
        "      </div>\n"
        f'      <img id="auth-shot" alt="VPS Chrome 1688 login QR screenshot" src="{escape(image_src)}" style="{image_style}">\n'
        "    </main>\n"
        "    <script>\n"
        f"      const initialStatus = {initial_status_json};\n"
        f"      let currentState = {{status:initialStatus,qr_expired:{initial_qr_expired_json},screenshot_available:{initial_screenshot_json},qr_scanned:{initial_qr_scanned_json},phone_confirmation_pending:{initial_phone_pending_json},masked_email:{initial_masked_email_json},email_code_request_cooldown_seconds:{initial_cooldown_json},post_otp_reason_code:{initial_post_otp_reason_json},connect_engine:{initial_connect_engine_json},interactive_access_authorized:{initial_interactive_access_json},message:{initial_message_json}}};\n"
        "      const authBasePath=window.location.pathname.replace(/\\/+$/,'');\n"
        "      const desktopWebsocketPath=authBasePath.replace(/^\\//,'')+'/novnc-websocket';\n"
        "      const desktopUrl=authBasePath+'/desktop/vnc.html?autoconnect=1&resize=scale&path='+encodeURIComponent(desktopWebsocketPath);\n"
        "      const statusUrl=authBasePath+'/status';\n"
        "      const screenshotUrl=authBasePath+'/screenshot';\n"
        "      const refreshQrUrl=authBasePath+'/refresh-qr';\n"
        "      const freshQrUrl=authBasePath+'/start-fresh-qr';\n"
        "      const restartUrl=authBasePath+'/restart';\n"
        "      const checkLoginUrl=authBasePath+'/check-login';\n"
        "      const checkWorkspaceUrl=authBasePath+'/check-workspace';\n"
        "      const requestEmailCodeUrl=authBasePath+'/email-verification/request-code';\n"
        "      const submitEmailCodeUrl=authBasePath+'/email-verification/submit-code';\n"
        "      const statusNode = document.getElementById('auth-status');\n"
        "      const messageNode = document.getElementById('result-message');\n"
        "      const shot = document.getElementById('auth-shot');\n"
        "      const fullScreenshotLink = document.getElementById('full-screenshot');\n"
        "      fullScreenshotLink.href=screenshotUrl;\n"
        "      const remoteDesktop = document.getElementById('remote-desktop');\n"
        "      const refreshQrButton = document.getElementById('refresh-qr');\n"
        "      const freshQrButton = document.getElementById('start-fresh-qr');\n"
        "      const checkLoginButton = document.getElementById('check-login');\n"
        "      const restartButton = document.getElementById('restart-browser');\n"
        "      const emailPanel = document.getElementById('email-verification');\n"
        "      const maskedEmailNode = document.getElementById('masked-email');\n"
        "      const requestEmailButton = document.getElementById('request-email-code');\n"
        "      const submitEmailButton = document.getElementById('submit-email-code');\n"
        "      const otpInput = document.getElementById('email-code');\n"
        "      const cooldownNode = document.getElementById('request-cooldown');\n"
        "      let timer=null;\n"
        "      let cooldownTimer=null;let cooldownUntil=0;let otpBusy=false;let otpActionError='';let actionError='';\n"
        "      function stopPolling(message){if(timer!==null){clearInterval(timer);timer=null;}if(message){messageNode.textContent=message;messageNode.className='warning';}}\n"
        f"      const securityVerificationMessage = {json.dumps(_SECURITY_VERIFICATION_MESSAGE)};\n"
        f"      const emailVerificationMessage = {json.dumps(_EMAIL_VERIFICATION_MESSAGE)};\n"
        f"      const phoneBindingRequiredMessage = {json.dumps(_PHONE_BINDING_REQUIRED_MESSAGE)};\n"
        "      function publicState(status){if(status==='connected'){return 'authenticated';}return status||initialStatus;}\n"
        "      function statusDisplay(value){const labels={authenticated:'вход выполнен',connected:'вход выполнен',browser_starting:'запускаю браузер',waiting_for_login:'ждём входа в 1688',waiting_for_scan:'ждём сканирования QR',login_required:'нужно войти в 1688',email_verification_required:'нужно подтвердить почту',phone_binding_required:'нужно привязать телефон',waiting_for_phone_confirm:'подтверди вход на телефоне',security_verification_required:'нужна проверка безопасности',verification_in_progress:'проверяю безопасность',verification_still_required:'проверка ещё не пройдена',workspace_verification_pending:'проверяю вход в кабинет',stale_runtime:'браузер входа недоступен',failed:'ошибка входа',expired:'сессия истекла',revoked:'сессия отозвана'};return labels[value]||value;}\n"
        "      function checkLoginLabel(status){if(status==='workspace_verification_pending'){return 'Check workspace again';}if(status==='waiting_for_phone_confirm'){return 'I confirmed login on my phone / Check login now';}if(status==='phone_binding_required'){return 'I completed phone binding / Check login now';}if(status==='security_verification_required'){return 'Check verification status';}if(status==='verification_still_required'){return 'I completed manual verification / Check safely';}if(status==='verification_in_progress'){return 'Verification check in progress';}if(status==='login_required'){return 'Я вошёл — проверить';}return 'Check login now';}\n"
        "      function updateCooldown(){const remaining=Math.max(0,Math.ceil((cooldownUntil-Date.now())/1000));cooldownNode.textContent=remaining>0?'Request another code in '+remaining+'s':'';requestEmailButton.disabled=otpBusy||remaining>0;if(remaining<=0&&cooldownTimer!==null){clearInterval(cooldownTimer);cooldownTimer=null;}}\n"
        "      function startCooldown(seconds){const value=Math.max(0,Number(seconds)||0);if(value<=0){updateCooldown();return;}cooldownUntil=Math.max(cooldownUntil,Date.now()+value*1000);if(cooldownTimer===null){cooldownTimer=setInterval(updateCooldown,250);}updateCooldown();}\n"
        "      function setOtpBusy(value){otpBusy=Boolean(value);submitEmailButton.disabled=otpBusy;otpInput.disabled=otpBusy;updateCooldown();}\n"
        "      function render(data){const previousStatus=currentState.status;currentState={...currentState,...data};if(actionError&&data.status&&data.status!==previousStatus){actionError='';}const uc=currentState.connect_engine==='raw_chrome';const interactive=uc&&currentState.interactive_access_authorized===true;const email=currentState.status==='email_verification_required'&&!uc;const phoneBinding=currentState.status==='phone_binding_required';const workspacePending=currentState.status==='workspace_verification_pending';const manualChecking=currentState.status==='verification_in_progress';const stillRequired=currentState.status==='verification_still_required';const challenge=email||phoneBinding||currentState.status==='security_verification_required'||manualChecking||stillRequired;statusNode.textContent=statusDisplay(publicState(currentState.status));checkLoginButton.textContent=checkLoginLabel(currentState.status);checkLoginButton.disabled=manualChecking;emailPanel.style.display=email?'block':'none';maskedEmailNode.textContent=currentState.masked_email?'Email: '+currentState.masked_email:'';restartButton.style.display=(currentState.status==='failed'||currentState.status==='stale_runtime'||stillRequired)?'inline-block':'none';refreshQrButton.style.display=(uc||challenge||workspacePending)?'none':'inline-block';freshQrButton.style.display=(!uc&&workspacePending)?'inline-block':'none';fullScreenshotLink.style.display=challenge?'none':'inline';if(interactive){remoteDesktop.style.display='block';if(!remoteDesktop.getAttribute('src')){remoteDesktop.src=desktopUrl;}}else{remoteDesktop.style.display='none';remoteDesktop.removeAttribute('src');}if(currentState.email_code_request_cooldown_seconds&&!uc){startCooldown(currentState.email_code_request_cooldown_seconds);}if(currentState.screenshot_available&&!challenge){shot.style.display='block';shot.src=screenshotUrl+'?v='+Date.now();}else{shot.style.display='none';shot.removeAttribute('src');}if(currentState.status==='connected'){otpActionError='';actionError='';emailPanel.style.display='none';messageNode.textContent='Authenticated after an explicit post-login production verification. Return to Telegram and run /browser_status_1688.';messageNode.className='success';stopPolling();}else if(actionError){messageNode.textContent=actionError;messageNode.className='warning';}else if(manualChecking){messageNode.textContent=currentState.message||'The human-controlled Chrome is closing only because you explicitly requested this check. No automation is operating the verification page.';messageNode.className='warning';}else if(stillRequired){messageNode.textContent=currentState.message||'1688 still requires security verification. Retry in the same persistent profile; no CAPTCHA bypass will be attempted.';messageNode.className='warning';}else if(workspacePending){messageNode.textContent=currentState.message||'Manual authentication evidence was found; the browser must close cleanly and a fresh production verification must still succeed.';messageNode.className='warning';}else if(email){messageNode.textContent=otpActionError||emailVerificationMessage;messageNode.className='warning';}else if(phoneBinding){messageNode.textContent=otpActionError||currentState.message||phoneBindingRequiredMessage;messageNode.className='warning';}else if(currentState.status==='security_verification_required'){messageNode.textContent=otpActionError||securityVerificationMessage;if(!otpActionError&&currentState.message){messageNode.textContent=currentState.message;}messageNode.className='warning';}else if(currentState.status==='login_required'){messageNode.textContent=currentState.message||'Войди в 1688 прямо в этом окне. Если 1688 попросит проверку безопасности — пройди её руками, потом нажми «Я вошёл — проверить».';messageNode.className='warning';}else if(currentState.status==='waiting_for_phone_confirm'){messageNode.textContent=otpActionError||'QR scanned. Confirm login on your phone.';if(!otpActionError&&currentState.message){messageNode.textContent=currentState.message;}messageNode.className='warning';}else if(currentState.status==='stale_runtime'){stopPolling(otpActionError||currentState.message||'The login browser is unavailable. Use Retry with the same profile.');}else if(currentState.status==='failed'){stopPolling(otpActionError||currentState.message||'The auth browser failed. Use Retry with the same profile.');}else if(currentState.message){messageNode.textContent=currentState.message;messageNode.className='warning';}}\n"
        "      function errorDetail(data){const detail=data&&data.detail;if(detail&&typeof detail==='object'){return detail.message||detail.code;}return detail||data.message||data.error||'Request failed';}\n"
        "      async function refreshAuth(){\n"
        "        try {\n"
        "          const response = await fetch(statusUrl, {cache:'no-store'});\n"
        "          const data = await response.json();\n"
        "          if(!response.ok){statusNode.textContent=statusDisplay('expired');stopPolling(errorDetail(data));return;}\n"
        "          render(data);\n"
        "        } catch (_error) { messageNode.textContent=actionError||'Status request failed. Retry once.';messageNode.className='warning'; }\n"
        "      }\n"
        "      async function postAction(url,button,actionHeader=''){\n"
        "        button.disabled=true;\n"
        "        try {\n"
        "          const headers=actionHeader?{'X-1688-Auth-Action':actionHeader}:{};\n"
        "          const response=await fetch(url,{method:'POST',cache:'no-store',credentials:'same-origin',headers});\n"
        "          const data=await response.json();\n"
        "          if(!response.ok){if(data.status){render(data);}actionError=errorDetail(data);messageNode.textContent=actionError;messageNode.className='warning';return;}\n"
        "          actionError='';messageNode.textContent=data.restarted?'Auth browser restarted. Waiting for a new screenshot.':(data.fresh_qr_started?'Fresh QR login started.':(url===checkWorkspaceUrl?'Workspace checked.':(url===checkLoginUrl?'Login state checked.':'1688 QR refreshed.')));messageNode.className='success';render(data);if(timer===null&&data.status!=='connected'&&data.status!=='failed'){timer=setInterval(refreshAuth,4000);}\n"
        "        } catch (_error) { actionError='Request failed. Retry once.';messageNode.textContent=actionError;messageNode.className='warning'; }\n"
        "        finally { button.disabled=currentState.status==='verification_in_progress'; }\n"
        "      }\n"
        "      async function requestEmailCode(){otpActionError='';setOtpBusy(true);try{const response=await fetch(requestEmailCodeUrl,{method:'POST',cache:'no-store',credentials:'same-origin',headers:{'X-1688-Auth-Action':'email-otp'}});const data=await response.json();if(data.retry_after_seconds){startCooldown(data.retry_after_seconds);}if(!response.ok){if(data.status){render(data);}otpActionError=errorDetail(data);messageNode.textContent=otpActionError;messageNode.className='warning';return;}render(data);messageNode.textContent=data.message||'Verification code requested. Check your email.';messageNode.className='success';}catch(_error){otpActionError='Request failed. Retry once.';messageNode.textContent=otpActionError;messageNode.className='warning';}finally{setOtpBusy(false);}}\n"
        "      async function submitEmailCode(){let code=otpInput.value;if(!/^[0-9]{6}$/.test(code)){messageNode.textContent='Enter exactly six digits.';messageNode.className='warning';return;}otpActionError='';setOtpBusy(true);try{const response=await fetch(submitEmailCodeUrl,{method:'POST',cache:'no-store',credentials:'same-origin',headers:{'Content-Type':'application/json','X-1688-Auth-Action':'email-otp'},body:JSON.stringify({code})});const data=await response.json();if(!response.ok){if(data.status){render(data);}otpActionError=errorDetail(data);messageNode.textContent=otpActionError;messageNode.className='warning';return;}render(data);messageNode.textContent=data.message||'Verification submitted. Checking login status.';messageNode.className='success';if(timer===null&&data.status!=='connected'&&data.status!=='failed'){timer=setInterval(refreshAuth,4000);}await refreshAuth();}catch(_error){otpActionError='Submission failed. Retry once.';messageNode.textContent=otpActionError;messageNode.className='warning';}finally{code='';otpInput.value='';setOtpBusy(false);}}\n"
        "      document.getElementById('refresh-status').addEventListener('click', refreshAuth);\n"
        "      refreshQrButton.addEventListener('click',()=>postAction(refreshQrUrl,refreshQrButton));\n"
        "      checkLoginButton.addEventListener('click',()=>postAction(checkLoginUrl,checkLoginButton));\n"
        "      freshQrButton.addEventListener('click',()=>postAction(freshQrUrl,freshQrButton,'fresh-qr'));\n"
        "      restartButton.addEventListener('click',()=>postAction(restartUrl,restartButton));\n"
        "      requestEmailButton.addEventListener('click',requestEmailCode);\n"
        "      submitEmailButton.addEventListener('click',submitEmailCode);\n"
        "      otpInput.addEventListener('input',()=>{otpInput.value=otpInput.value.replace(/[^0-9]/g,'').slice(0,6);});\n"
        "      shot.addEventListener('error', () => { shot.style.display='none'; });\n"
        "      render(currentState);\n"
        "      if(currentState.status!=='connected'&&currentState.status!=='failed'){timer=setInterval(refreshAuth,4000);}\n"
        "      refreshAuth();\n"
        "    </script>\n"
        "  </body>\n"
        "</html>\n"
    )


async def _get_runtime_state(session):
    method = getattr(user_1688_auth_browser_broker, "get_runtime_state", None)
    if method is not None:
        return await method(session)
    return await user_1688_auth_browser_broker.get_status(session)


async def _check_login_state(session):
    method = getattr(user_1688_auth_browser_broker, "check_login_for_session", None)
    if method is not None:
        return await method(session)
    return await _get_runtime_state(session)


def _status_payload(status) -> dict[str, object]:
    post_otp_reason_code = getattr(status, "post_otp_reason_code", None)
    failure_reason = getattr(status, "last_error", None)
    payload = {
        "status": status.status,
        "screenshot_available": bool(status.screenshot_available),
        "qr_expired": bool(status.qr_expired),
        "qr_scanned": bool(status.qr_scanned),
        "phone_confirmation_pending": bool(status.phone_confirmation_pending),
        "masked_email": _public_masked_email(getattr(status, "masked_email", None)),
        "email_code_request_cooldown_seconds": max(
            0,
            int(getattr(status, "email_code_request_cooldown_seconds", 0) or 0),
        ),
        "message": _public_status_message(
            status.status,
            post_otp_reason_code,
            failure_reason,
        ),
    }
    if bool(getattr(status, "interactive_display", None)):
        payload.update(
            {
                "connect_engine": str(
                    getattr(status, "connect_engine", "raw_chrome")
                ),
                "interactive_browser": bool(
                    getattr(status, "interactive_access_authorized", False)
                ),
                "interactive_access_authorized": bool(
                    getattr(status, "interactive_access_authorized", False)
                ),
                "remote_desktop_mode": "external_protected_novnc",
            }
        )
    if post_otp_reason_code:
        payload["post_otp_reason_code"] = post_otp_reason_code
    return payload


def _public_masked_email(value: object) -> str | None:
    text = re.sub(r"\s+", "", str(value or ""))[:160]
    if not text or "@" not in text or "*" not in text:
        return None
    if re.fullmatch(r"[A-Za-z0-9._+*-]+@[A-Za-z0-9.*-]+", text) is None:
        return None
    return text


_AUTH_STATUS_LABELS_RU = {
    "authenticated": "вход выполнен",
    "connected": "вход выполнен",
    "browser_starting": "запускаю браузер",
    "waiting_for_login": "ждём входа в 1688",
    "waiting_for_scan": "ждём сканирования QR",
    "login_required": "нужно войти в 1688",
    "email_verification_required": "нужно подтвердить почту",
    "phone_binding_required": "нужно привязать телефон",
    "waiting_for_phone_confirm": "подтверди вход на телефоне",
    "security_verification_required": "нужна проверка безопасности",
    "verification_in_progress": "проверяю безопасность",
    "verification_still_required": "проверка ещё не пройдена",
    "workspace_verification_pending": "проверяю вход в кабинет",
    "stale_runtime": "браузер входа недоступен",
    "failed": "ошибка входа",
    "expired": "сессия истекла",
    "revoked": "сессия отозвана",
}


def _status_display_label(value: object) -> str:
    text = str(value or "")
    return _AUTH_STATUS_LABELS_RU.get(text, text)


def _check_login_button_label(status: object) -> str:
    value = str(status or "")
    if value == "workspace_verification_pending":
        return "Check workspace again"
    if value == "waiting_for_phone_confirm":
        return "I confirmed login on my phone / Check login now"
    if value == "phone_binding_required":
        return "I completed phone binding / Check login now"
    if value == "security_verification_required":
        return "Check verification status"
    if value == "verification_in_progress":
        return "Verification check in progress"
    if value == "verification_still_required":
        return "I completed manual verification / Check safely"
    if value == "login_required":
        return "Я вошёл — проверить"
    return "Check login now"


def _public_status_message(
    status: object,
    post_otp_reason_code: object = None,
    failure_reason: object = None,
) -> str | None:
    value = str(status or "")
    post_otp_messages = {
        "email_otp_post_submit_waiting": (
            "Verification submitted. Authentication is still being checked."
        ),
        "email_otp_post_submit_warm_authenticated": (
            "Authentication evidence was found. Completing secure verification."
        ),
        "email_otp_post_submit_phone_confirmation": (
            "Additional Taobao phone confirmation is required. Complete it in the same browser session."
        ),
        "email_otp_post_submit_phone_binding_required": (
            _PHONE_BINDING_REQUIRED_MESSAGE
        ),
        "email_otp_post_submit_phone_binding_ambiguous": (
            _PHONE_BINDING_AMBIGUOUS_MESSAGE
        ),
        "email_otp_post_submit_captcha": (
            "Additional Taobao CAPTCHA verification is required in the same browser session."
        ),
        "email_otp_post_submit_slider": (
            "Additional Taobao slider verification is required in the same browser session."
        ),
        "email_otp_post_submit_unusual_login": (
            "Taobao requires unusual-login verification in the same browser session."
        ),
        "email_otp_post_submit_account_selection": (
            "Taobao requires account selection in the same browser session."
        ),
        "email_otp_post_submit_consent": (
            "Taobao requires consent in the same browser session."
        ),
        "email_otp_post_submit_login_page": (
            "The login page returned after code submission. Authentication was not confirmed."
        ),
        "email_otp_post_submit_qr_returned": (
            "The QR login page returned after code submission. Authentication was not confirmed."
        ),
        "email_otp_post_submit_unknown_state": (
            "Taobao requires additional verification that must be completed manually in the same browser session."
        ),
        "email_otp_post_submit_timeout": (
            "Verification was submitted, but authentication was not confirmed. The browser remains open for diagnosis."
        ),
        "email_otp_post_submit_warm_evidence_not_confirmed": (
            "Authentication hints appeared, but strong evidence was not confirmed. The browser remains open."
        ),
        "email_otp_post_submit_runtime_mismatch": (
            "The login runtime changed while authentication was checked. Authentication was not confirmed."
        ),
        "email_otp_post_submit_session_not_current": (
            "This login session is no longer current. Authentication was not confirmed."
        ),
    }
    post_otp_message = post_otp_messages.get(str(post_otp_reason_code or ""))
    if post_otp_message is not None:
        return post_otp_message
    if value == "email_verification_required":
        return _EMAIL_VERIFICATION_MESSAGE
    if value == "phone_binding_required":
        return _PHONE_BINDING_REQUIRED_MESSAGE
    if value == "security_verification_required":
        return _SECURITY_VERIFICATION_MESSAGE
    if value == "verification_in_progress":
        return (
            "The explicit post-login check is in progress. The manual Chrome was "
            "not controlled or replaced before this request."
        )
    if value == "verification_still_required":
        return (
            "1688 still requires manual security verification. Retry with the same "
            "persistent profile; no CAPTCHA bypass will be attempted."
        )
    if value == "login_required":
        return (
            "Войди в 1688 прямо в этом окне. Если 1688 попросит "
            "проверку безопасности — пройди её руками, потом нажми «Я вошёл — проверить»."
        )
    if value == "workspace_verification_pending":
        return (
            "1688 opened the Buyer Workspace, but login could not yet be confirmed "
            "because the page did not finish loading or the authenticated controls "
            "were unavailable."
        )
    if value == "failed":
        if str(failure_reason or "") == "auth_browser_display_unavailable":
            return (
                "The authentication browser display is unavailable. "
                "Please retry after the service is restored."
            )
        return "The auth browser failed. Use Restart auth browser or create a new login link."
    if value == "stale_runtime":
        return "The login browser is unavailable. Use Restart auth browser."
    return None


def _operation_error_message(code: str) -> str:
    messages = {
        "auth_browser_display_unavailable": (
            "The authentication browser display is unavailable. "
            "Please retry after the service is restored."
        ),
        "auth_browser_failed": "The auth browser failed. Restart it or create a new login link.",
        "auth_session_connected": "This auth session is already connected.",
        "auth_session_not_restartable": _EXPIRED_LINK_MESSAGE,
        "browser_profile_cleanup_failed": "The exact browser profile is still busy. Retry the restart.",
        "auth_runtime_missing_profile_busy": (
            "The auth runtime is unavailable while the exact-profile browser is still running. "
            "Use Restart auth browser to recover it."
        ),
        "qr_refresh_control_not_found": "The 1688 QR refresh control was not found. Refresh status or restart the auth browser.",
        "qr_refresh_failed": "The 1688 QR refresh failed. Restart the auth browser and retry.",
        "fresh_qr_runtime_not_active": (
            "The current login browser is no longer active. Start a new login session."
        ),
        "fresh_qr_login_entry_not_approved": (
            "The configured QR login entry is not approved for safe navigation."
        ),
        "auth_session_not_current": _EXPIRED_LINK_MESSAGE,
        "auth_session_profile_mismatch": (
            "The current login session does not own the expected browser profile."
        ),
        "fresh_qr_navigation_in_progress": (
            "A fresh QR request is already running. Wait for it to finish."
        ),
        "fresh_qr_rate_limited": (
            "A fresh QR request was just made. Wait briefly before retrying."
        ),
        "fresh_qr_navigation_failed": (
            "The existing login page could not open the approved QR entry. Retry once."
        ),
        "fresh_qr_runtime_changed": (
            "The login runtime changed during navigation. Start a new login session."
        ),
        "security_verification_in_progress": _SECURITY_VERIFICATION_MESSAGE,
        "manual_interaction_required": (
            "Use the existing protected noVNC browser session for this manual action."
        ),
    }
    return messages.get(str(code), "The auth browser request could not be completed.")


def _masked_profile_id(telegram_user_id: int) -> str:
    user_text = str(int(telegram_user_id))
    return f"client_****{user_text[-4:]}"


def _failure_http_status(status: User1688AuthSessionConsumeStatus) -> int:
    if status == User1688AuthSessionConsumeStatus.EXPIRED:
        return 410
    if status == User1688AuthSessionConsumeStatus.REVOKED:
        return 403
    return 404


def _html_page(title: str, lines: tuple[str, ...]) -> str:
    paragraphs = "\n".join(f"      <p>{escape(line)}</p>" for line in lines)
    return (
        "<!doctype html>\n"
        '<html lang="ru">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        f"    <title>{escape(title)}</title>\n"
        "  </head>\n"
        "  <body>\n"
        "    <main>\n"
        f"      <h1>{escape(title)}</h1>\n"
        f"{paragraphs}\n"
        "    </main>\n"
        "  </body>\n"
        "</html>\n"
    )
