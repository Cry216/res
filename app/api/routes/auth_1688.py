from __future__ import annotations

import json
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.services.user_1688_auth_browser_service import (
    AuthBrowserQrRefreshError,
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
    "Taobao requires additional security verification. Open the live VPS browser "
    "through noVNC and complete the email verification manually."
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
    if not status.runtime_active and status.status not in {"connected", "failed", "stale_runtime"}:
        status = await user_1688_auth_browser_broker.start(session)
    return JSONResponse(
        _status_payload(status),
        headers={"Cache-Control": "no-store"},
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


@router.get("/auth/1688/{raw_token}/screenshot")
async def get_1688_auth_screenshot(raw_token: str) -> Response:
    session = await _require_accessible_auth_session(raw_token)
    screenshot = await user_1688_auth_browser_broker.get_screenshot(session)
    if not screenshot:
        status = await _get_runtime_state(session)
        if status.status == "failed":
            return JSONResponse(
                {
                    "ok": False,
                    **_status_payload(status),
                    "error": "auth_browser_failed",
                    "message": status.last_error or "The auth browser failed.",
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
                "last_error": exc.last_error,
                "recoverable": exc.recoverable,
                "message": exc.last_error or _operation_error_message(exc.code),
            },
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"ok": True, **_status_payload(status)},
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
                "last_error": exc.last_error,
                "recoverable": exc.recoverable,
                "message": exc.last_error or _operation_error_message(exc.code),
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
            runtime_active=broker_status.runtime_active,
            last_error=broker_status.last_error,
            browser_process_ids=broker_status.browser_process_ids,
            current_url=broker_status.current_url,
            qr_scanned=broker_status.qr_scanned,
            phone_confirmation_pending=broker_status.phone_confirmation_pending,
            login_detection_reason=broker_status.login_detection_reason,
            pages_count=broker_status.pages_count,
            qr_state_text=broker_status.qr_state_text,
            security_challenge_detected=broker_status.security_challenge_detected,
            email_challenge_detected=broker_status.email_challenge_detected,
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


def _auth_browser_page(
    *,
    raw_token: str,
    masked_profile: str,
    initial_status: str,
    screenshot_available: bool,
    qr_expired: bool = False,
    runtime_active: bool = False,
    last_error: str | None = None,
    browser_process_ids: tuple[int, ...] = (),
    current_url: str | None = None,
    qr_scanned: bool = False,
    phone_confirmation_pending: bool = False,
    login_detection_reason: str | None = None,
    pages_count: int = 0,
    qr_state_text: str | None = None,
    security_challenge_detected: bool = False,
    email_challenge_detected: bool = False,
) -> str:
    encoded_token = quote(str(raw_token), safe="")
    status_path = f"/auth/1688/{encoded_token}/status"
    screenshot_path = f"/auth/1688/{encoded_token}/screenshot"
    refresh_qr_path = f"/auth/1688/{encoded_token}/refresh-qr"
    restart_path = f"/auth/1688/{encoded_token}/restart"
    check_login_path = f"/auth/1688/{encoded_token}/check-login"
    initial_status_json = json.dumps(str(initial_status))
    initial_display = escape(str(initial_status))
    initial_qr_expired_json = json.dumps(bool(qr_expired))
    initial_qr_expired_display = "Yes" if qr_expired else "No"
    initial_screenshot_json = json.dumps(bool(screenshot_available))
    initial_runtime_json = json.dumps(bool(runtime_active))
    initial_error_json = json.dumps(str(last_error or ""))
    initial_processes_json = json.dumps([int(item) for item in browser_process_ids])
    initial_url_json = json.dumps(str(current_url or ""))
    initial_qr_scanned_json = json.dumps(bool(qr_scanned))
    initial_phone_pending_json = json.dumps(bool(phone_confirmation_pending))
    initial_reason_json = json.dumps(str(login_detection_reason or ""))
    initial_pages_count_json = json.dumps(max(0, int(pages_count)))
    initial_qr_state_text_json = json.dumps(str(qr_state_text or ""))
    initial_security_challenge_json = json.dumps(bool(security_challenge_detected))
    initial_email_challenge_json = json.dumps(bool(email_challenge_detected))
    initial_error_display = escape(str(last_error or "None"))
    initial_processes_display = escape(", ".join(str(item) for item in browser_process_ids) or "None")
    image_style = "" if screenshot_available else "display:none"
    image_src = screenshot_path if screenshot_available else ""
    restart_style = "" if initial_status in {"failed", "stale_runtime"} else "display:none"
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "    <title>Connect 1688</title>\n"
        "    <style>body{font-family:system-ui,sans-serif;max-width:1440px;margin:24px auto;padding:0 16px;color:#172033}"
        ".card{border:1px solid #d8dee9;border-radius:12px;padding:20px;box-shadow:0 4px 20px #17203312}"
        "img{display:block;width:100%;height:auto;border:1px solid #d8dee9;border-radius:8px;margin-top:16px}"
        ".actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:16px 0}"
        "button{padding:12px 18px;border:0;border-radius:8px;background:#ff6a00;color:white;font-weight:700;cursor:pointer}"
        "button.secondary{background:#334155}button:disabled{opacity:.55;cursor:wait}"
        ".full-link{font-weight:650;color:#b54708}"
        ".warning{color:#9a3412;font-weight:600}.muted{color:#5b6475}"
        ".success{color:#166534;font-weight:700}.error{white-space:pre-wrap;color:#991b1b}</style>\n"
        "  </head>\n"
        "  <body>\n"
        '    <main class="card">\n'
        "      <h1>Connect 1688</h1>\n"
        f"      <p class=\"muted\">Profile: {escape(masked_profile)}</p>\n"
        f"      <p>Token/session status: <strong id=\"auth-status\">{initial_display}</strong></p>\n"
        f"      <p>Screenshot available: <strong id=\"screenshot-available\">{'Yes' if screenshot_available else 'No'}</strong></p>\n"
        f"      <p>qr_expired: <strong id=\"qr-expired\">{initial_qr_expired_display}</strong></p>\n"
        f"      <p>runtime_active: <strong id=\"runtime-active\">{'Yes' if runtime_active else 'No'}</strong></p>\n"
        f"      <p>qr_scanned: <strong id=\"qr-scanned\">{'Yes' if qr_scanned else 'No'}</strong></p>\n"
        f"      <p>phone_confirmation_pending: <strong id=\"phone-pending\">{'Yes' if phone_confirmation_pending else 'No'}</strong></p>\n"
        f"      <p>current_url: <code id=\"current-url\">{escape(str(current_url or 'None'))}</code></p>\n"
        f"      <p>login_detection_reason: <code id=\"detection-reason\">{escape(str(login_detection_reason or 'None'))}</code></p>\n"
        f"      <p>pages_count: <strong id=\"pages-count\">{max(0, int(pages_count))}</strong></p>\n"
        f"      <p>qr_state_text: <code id=\"qr-state-text\">{escape(str(qr_state_text or 'None'))}</code></p>\n"
        f"      <p>security_challenge_detected: <strong id=\"security-challenge\">{'Yes' if security_challenge_detected else 'No'}</strong></p>\n"
        f"      <p>email_challenge_detected: <strong id=\"email-challenge\">{'Yes' if email_challenge_detected else 'No'}</strong></p>\n"
        f"      <p>Browser process IDs: <strong id=\"browser-processes\">{initial_processes_display}</strong></p>\n"
        f"      <p>last_error: <code class=\"error\" id=\"last-error\">{initial_error_display}</code></p>\n"
        '      <p id="result-message"></p>\n'
        "      <p>Scan the QR code with 1688/Taobao app.</p>\n"
        "      <p class=\"warning\">Do not share this link.</p>\n"
        '      <div class="actions">\n'
        '        <button class="secondary" id="refresh-status" type="button">Refresh status</button>\n'
        '        <button id="refresh-qr" type="button">Refresh 1688 QR</button>\n'
        '        <button class="secondary" id="check-login" type="button">I confirmed on phone / Check login now</button>\n'
        f'        <button class="secondary" id="restart-browser" type="button" style="{restart_style}">Restart auth browser</button>\n'
        f'        <a class="full-link" id="full-screenshot" href="{escape(screenshot_path)}" target="_blank" rel="noopener">Open full screenshot</a>\n'
        "      </div>\n"
        f'      <img id="auth-shot" alt="VPS Chrome 1688 login QR screenshot" src="{escape(image_src)}" style="{image_style}">\n'
        "    </main>\n"
        "    <script>\n"
        f"      const initialStatus = {initial_status_json};\n"
        f"      let currentState = {{status:initialStatus,qr_expired:{initial_qr_expired_json},screenshot_available:{initial_screenshot_json},runtime_active:{initial_runtime_json},last_error:{initial_error_json},browser_process_ids:{initial_processes_json},current_url:{initial_url_json},qr_scanned:{initial_qr_scanned_json},phone_confirmation_pending:{initial_phone_pending_json},login_detection_reason:{initial_reason_json},pages_count:{initial_pages_count_json},qr_state_text:{initial_qr_state_text_json},security_challenge_detected:{initial_security_challenge_json},email_challenge_detected:{initial_email_challenge_json}}};\n"
        f"      const statusUrl = {json.dumps(status_path)};\n"
        f"      const screenshotUrl = {json.dumps(screenshot_path)};\n"
        f"      const refreshQrUrl = {json.dumps(refresh_qr_path)};\n"
        f"      const restartUrl = {json.dumps(restart_path)};\n"
        f"      const checkLoginUrl = {json.dumps(check_login_path)};\n"
        "      const statusNode = document.getElementById('auth-status');\n"
        "      const screenshotNode = document.getElementById('screenshot-available');\n"
        "      const qrExpiredNode = document.getElementById('qr-expired');\n"
        "      const runtimeNode = document.getElementById('runtime-active');\n"
        "      const qrScannedNode = document.getElementById('qr-scanned');\n"
        "      const phonePendingNode = document.getElementById('phone-pending');\n"
        "      const currentUrlNode = document.getElementById('current-url');\n"
        "      const detectionReasonNode = document.getElementById('detection-reason');\n"
        "      const pagesCountNode = document.getElementById('pages-count');\n"
        "      const qrStateTextNode = document.getElementById('qr-state-text');\n"
        "      const securityChallengeNode = document.getElementById('security-challenge');\n"
        "      const emailChallengeNode = document.getElementById('email-challenge');\n"
        "      const processNode = document.getElementById('browser-processes');\n"
        "      const errorNode = document.getElementById('last-error');\n"
        "      const messageNode = document.getElementById('result-message');\n"
        "      const shot = document.getElementById('auth-shot');\n"
        "      const refreshQrButton = document.getElementById('refresh-qr');\n"
        "      const checkLoginButton = document.getElementById('check-login');\n"
        "      const restartButton = document.getElementById('restart-browser');\n"
        "      let timer=null;\n"
        "      function stopPolling(message){if(timer!==null){clearInterval(timer);timer=null;}if(message){messageNode.textContent=message;messageNode.className='warning';}}\n"
        f"      const securityVerificationMessage = {json.dumps(_SECURITY_VERIFICATION_MESSAGE)};\n"
        "      function render(data){currentState={...currentState,...data};const challenge=currentState.status==='security_verification_required'||currentState.status==='email_verification_required';statusNode.textContent=currentState.status||initialStatus;screenshotNode.textContent=currentState.screenshot_available?'Yes':'No';qrExpiredNode.textContent=currentState.qr_expired?'Yes':'No';runtimeNode.textContent=currentState.runtime_active?'Yes':'No';qrScannedNode.textContent=currentState.qr_scanned?'Yes':'No';phonePendingNode.textContent=currentState.phone_confirmation_pending?'Yes':'No';currentUrlNode.textContent=currentState.current_url||'None';detectionReasonNode.textContent=currentState.login_detection_reason||'None';pagesCountNode.textContent=String(currentState.pages_count||0);qrStateTextNode.textContent=currentState.qr_state_text||'None';securityChallengeNode.textContent=currentState.security_challenge_detected?'Yes':'No';emailChallengeNode.textContent=currentState.email_challenge_detected?'Yes':'No';processNode.textContent=(currentState.browser_process_ids||[]).join(', ')||'None';errorNode.textContent=currentState.last_error||'None';restartButton.style.display=(currentState.status==='failed'||currentState.status==='stale_runtime')?'inline-block':'none';refreshQrButton.style.display=challenge?'none':'inline-block';if(currentState.screenshot_available){shot.style.display='block';shot.src=screenshotUrl+'?v='+Date.now();}else{shot.style.display='none';shot.removeAttribute('src');}if(currentState.status==='connected'){messageNode.textContent='Connected. Return to Telegram and run /browser_status_1688.';messageNode.className='success';stopPolling();}else if(challenge){messageNode.textContent=securityVerificationMessage;messageNode.className='warning';}else if(currentState.status==='waiting_for_phone_confirm'){messageNode.textContent='QR scanned. Confirm login on your phone.';messageNode.className='warning';}else if(currentState.status==='stale_runtime'){stopPolling('The auth runtime is unavailable while the exact-profile browser is still running. Use Restart auth browser.');}else if(currentState.status==='failed'){stopPolling(currentState.last_error||'The auth browser failed. Use Restart auth browser.');}}\n"
        "      function errorDetail(data){const detail=data&&data.detail;if(detail&&typeof detail==='object'){return detail.message||detail.code;}return detail||data.message||data.error||'Request failed';}\n"
        "      async function refreshAuth(){\n"
        "        try {\n"
        "          const response = await fetch(statusUrl, {cache:'no-store'});\n"
        "          const data = await response.json();\n"
        "          if(!response.ok){statusNode.textContent='expired';stopPolling(errorDetail(data));return;}\n"
        "          render(data);\n"
        "        } catch (error) { messageNode.textContent='Status request failed: '+error;messageNode.className='warning'; }\n"
        "      }\n"
        "      async function postAction(url,button){\n"
        "        button.disabled=true;\n"
        "        try {\n"
        "          const response=await fetch(url,{method:'POST',cache:'no-store'});\n"
        "          const data=await response.json();\n"
        "          if(!response.ok){messageNode.textContent=errorDetail(data);messageNode.className='warning';if(data.status||data.last_error){render(data);}return;}\n"
        "          messageNode.textContent=data.restarted?'Auth browser restarted. Waiting for a new screenshot.':(url===checkLoginUrl?'Login state checked.':'1688 QR refreshed.');messageNode.className='success';render(data);if(timer===null&&data.status!=='connected'&&data.status!=='failed'){timer=setInterval(refreshAuth,4000);}\n"
        "        } catch (error) { messageNode.textContent='Request failed: '+error;messageNode.className='warning'; }\n"
        "        finally { button.disabled=false; }\n"
        "      }\n"
        "      document.getElementById('refresh-status').addEventListener('click', refreshAuth);\n"
        "      refreshQrButton.addEventListener('click',()=>postAction(refreshQrUrl,refreshQrButton));\n"
        "      checkLoginButton.addEventListener('click',()=>postAction(checkLoginUrl,checkLoginButton));\n"
        "      restartButton.addEventListener('click',()=>postAction(restartUrl,restartButton));\n"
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
    return {
        "status": status.status,
        "screenshot_available": bool(status.screenshot_available),
        "qr_expired": bool(status.qr_expired),
        "runtime_active": bool(status.runtime_active),
        "browser_process_ids": list(status.browser_process_ids),
        "last_error": status.last_error,
        "current_url": status.current_url,
        "qr_scanned": bool(status.qr_scanned),
        "phone_confirmation_pending": bool(status.phone_confirmation_pending),
        "login_detection_reason": status.login_detection_reason,
        "pages_count": max(0, int(getattr(status, "pages_count", 0) or 0)),
        "qr_state_text": getattr(status, "qr_state_text", None),
        "security_challenge_detected": bool(
            getattr(status, "security_challenge_detected", False)
        ),
        "email_challenge_detected": bool(
            getattr(status, "email_challenge_detected", False)
        ),
    }


def _operation_error_message(code: str) -> str:
    messages = {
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
        "security_verification_in_progress": _SECURITY_VERIFICATION_MESSAGE,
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
