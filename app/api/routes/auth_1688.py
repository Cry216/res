from __future__ import annotations

from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.services.user_1688_session_service import (
    User1688AuthSessionConsumeStatus,
    consume_user_1688_auth_session_token,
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


@router.get("/auth/1688/{raw_token:path}", response_class=HTMLResponse)
async def open_1688_auth_link(raw_token: str) -> HTMLResponse:
    result = await consume_user_1688_auth_session_token(raw_token)
    return HTMLResponse(content=_render_auth_1688_page(result.status), media_type=_HTML_MEDIA_TYPE)


def _render_auth_1688_page(status: User1688AuthSessionConsumeStatus) -> str:
    if status == User1688AuthSessionConsumeStatus.VALID:
        return _html_page(AUTH_1688_SUCCESS_TITLE, AUTH_1688_SUCCESS_LINES)
    title, body = _FAILURE_PAGES.get(status, _FAILURE_PAGES[User1688AuthSessionConsumeStatus.INVALID])
    return _html_page(title, (body,))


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
