from __future__ import annotations

import json
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.services.user_1688_auth_browser_service import user_1688_auth_browser_broker
from app.services.user_1688_session_service import (
    User1688AuthSessionConsumeStatus,
    consume_user_1688_auth_session_token,
    get_accessible_auth_session_by_token,
)


router = APIRouter(tags=["1688-auth"])

_HTML_MEDIA_TYPE = "text/html; charset=utf-8"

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
    session = await _require_accessible_auth_session(raw_token)
    status = await user_1688_auth_browser_broker.get_status(session)
    return JSONResponse(
        {
            "status": status.status,
            "screenshot_available": status.screenshot_available,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/auth/1688/{raw_token}/screenshot")
async def get_1688_auth_screenshot(raw_token: str) -> Response:
    session = await _require_accessible_auth_session(raw_token)
    screenshot = await user_1688_auth_browser_broker.get_screenshot(session)
    if not screenshot:
        raise HTTPException(status_code=404, detail="Screenshot is not available yet")
    return Response(
        content=screenshot,
        media_type="image/png",
        headers={"Cache-Control": "no-store, max-age=0"},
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
        ),
        media_type=_HTML_MEDIA_TYPE,
        headers={"Cache-Control": "no-store"},
    )


def _render_auth_1688_page(status: User1688AuthSessionConsumeStatus) -> str:
    if status == User1688AuthSessionConsumeStatus.VALID:
        return _html_page(AUTH_1688_SUCCESS_TITLE, AUTH_1688_SUCCESS_LINES)
    title, body = _FAILURE_PAGES.get(status, _FAILURE_PAGES[User1688AuthSessionConsumeStatus.INVALID])
    return _html_page(title, (body,))


async def _require_accessible_auth_session(raw_token: str):
    session = await get_accessible_auth_session_by_token(raw_token)
    if session is None:
        raise HTTPException(status_code=404, detail="Invalid or expired auth token")
    return session


def _auth_browser_page(
    *,
    raw_token: str,
    masked_profile: str,
    initial_status: str,
    screenshot_available: bool,
) -> str:
    encoded_token = quote(str(raw_token), safe="")
    status_path = f"/auth/1688/{encoded_token}/status"
    screenshot_path = f"/auth/1688/{encoded_token}/screenshot"
    initial_status_json = json.dumps(str(initial_status))
    initial_display = escape(str(initial_status))
    image_style = "" if screenshot_available else "display:none"
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "    <title>Connect 1688</title>\n"
        "    <style>body{font-family:system-ui,sans-serif;max-width:820px;margin:32px auto;padding:0 16px;color:#172033}"
        ".card{border:1px solid #d8dee9;border-radius:12px;padding:20px;box-shadow:0 4px 20px #17203312}"
        "img{width:100%;height:auto;border:1px solid #d8dee9;border-radius:8px;margin-top:16px}"
        "button{padding:10px 16px;border:0;border-radius:8px;background:#ff6a00;color:white;font-weight:600;cursor:pointer}"
        ".warning{color:#9a3412;font-weight:600}.muted{color:#5b6475}</style>\n"
        "  </head>\n"
        "  <body>\n"
        '    <main class="card">\n'
        "      <h1>Connect 1688</h1>\n"
        f"      <p class=\"muted\">Profile: {escape(masked_profile)}</p>\n"
        f"      <p>Status: <strong id=\"auth-status\">{initial_display}</strong></p>\n"
        "      <p>Scan the QR code with 1688/Taobao app.</p>\n"
        "      <p class=\"warning\">Do not share this link.</p>\n"
        '      <button id="refresh" type="button">Refresh</button>\n'
        f'      <img id="auth-shot" alt="VPS Chrome 1688 login QR screenshot" src="{escape(screenshot_path)}" style="{image_style}">\n'
        "    </main>\n"
        "    <script>\n"
        f"      const initialStatus = {initial_status_json};\n"
        f"      const statusUrl = {json.dumps(status_path)};\n"
        f"      const screenshotUrl = {json.dumps(screenshot_path)};\n"
        "      const statusNode = document.getElementById('auth-status');\n"
        "      const shot = document.getElementById('auth-shot');\n"
        "      async function refreshAuth(){\n"
        "        try {\n"
        "          const response = await fetch(statusUrl, {cache:'no-store'});\n"
        "          if(!response.ok){statusNode.textContent='failed';return;}\n"
        "          const data = await response.json();\n"
        "          statusNode.textContent = data.status || initialStatus;\n"
        "          if(data.screenshot_available){shot.style.display='block';shot.src=screenshotUrl+'?v='+Date.now();}\n"
        "          if(data.status==='connected' || data.status==='failed'){clearInterval(timer);}\n"
        "        } catch (_error) { statusNode.textContent='failed'; }\n"
        "      }\n"
        "      document.getElementById('refresh').addEventListener('click', refreshAuth);\n"
        "      shot.addEventListener('error', () => { shot.style.display='none'; });\n"
        "      const timer = setInterval(refreshAuth, 4000);\n"
        "      refreshAuth();\n"
        "    </script>\n"
        "  </body>\n"
        "</html>\n"
    )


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
