from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request

import app.api.routes.auth_1688 as auth_route
from app.core.config import (
    Public1688AuthBaseUrlConfigurationError,
    require_public_1688_auth_base_url,
)


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_AUTH_BASE = "https://techno1688.duckdns.org/auth/1688"
PUBLIC_ORIGIN = "https://techno1688.duckdns.org"


def _nginx_server_block(config: str, listen_directive: str) -> str:
    marker = f"server {{\n    {listen_directive}\n"
    start = config.index(marker)
    end = config.find("\nserver {", start + len(marker))
    return config[start:] if end == -1 else config[start:end]


def _nginx_location_block(config: str, location_directive: str) -> str:
    marker = f"    {location_directive} {{\n"
    start = config.index(marker)
    end = config.find("\n    location", start + len(marker))
    return config[start:] if end == -1 else config[start:end]


class _FakeWebSocket:
    def __init__(self, *, origin: str | None) -> None:
        self.headers = {} if origin is None else {"origin": origin}
        self.closed_codes: list[int] = []

    async def close(self, *, code: int) -> None:
        self.closed_codes.append(code)


@pytest.mark.parametrize("raw_token", ["synthetic-invalid", "synthetic-expired"])
def test_novnc_http_authorization_normalizes_inaccessible_tokens_to_403(
    monkeypatch: pytest.MonkeyPatch,
    raw_token: str,
) -> None:
    async def inaccessible(_raw_token: str):
        return None

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", inaccessible)

    async def scenario() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await auth_route.authorize_1688_novnc_session(raw_token)
        assert exc_info.value.status_code == 403
        assert exc_info.value.headers == {"Cache-Control": "no-store"}
        assert exc_info.value.detail["code"] == "interactive_browser_not_authorized"

    asyncio.run(scenario())


def test_novnc_authorization_rejects_wrong_runtime_session_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def accessible(_raw_token: str):
        return SimpleNamespace(
            id=501,
            telegram_user_id=42,
            profile_dir="C:/profiles/client_42",
        )

    async def wrong_runtime(_session):
        return SimpleNamespace(
            auth_session_id=502,
            connect_engine="raw_chrome",
            runtime_active=True,
            interactive_display=":99",
            interactive_access_authorized=True,
            telegram_user_id=42,
            profile_dir="C:/profiles/client_42",
        )

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", accessible)
    monkeypatch.setattr(auth_route, "_get_runtime_state", wrong_runtime)

    async def scenario() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await auth_route.authorize_1688_novnc_session("synthetic-session")
        assert exc_info.value.status_code == 403
        assert exc_info.value.headers == {"Cache-Control": "no-store"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "original_uri",
    [
        "/auth/1688/token_501/desktop/vnc.html?autoconnect=1",
        "/auth/1688/token_501/desktop/app/styles/base.css?cache=0",
        "/auth/1688/token_501/novnc-websocket",
    ],
)
def test_internal_novnc_authorization_strictly_extracts_protected_uri(
    monkeypatch: pytest.MonkeyPatch,
    original_uri: str,
) -> None:
    seen_tokens: list[str] = []

    async def authorized(raw_token: str):
        seen_tokens.append(raw_token)
        return SimpleNamespace(id=501), SimpleNamespace(auth_session_id=501)

    monkeypatch.setattr(auth_route, "_require_authorized_novnc_runtime", authorized)

    async def scenario() -> None:
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": "/_internal/authorize-1688-novnc",
                "raw_path": b"/_internal/authorize-1688-novnc",
                "query_string": b"",
                "client": ("127.0.0.1", 41000),
                "headers": [(b"x-original-uri", original_uri.encode("ascii"))],
            }
        )
        response = await auth_route.authorize_internal_1688_novnc_session(request)
        assert response.status_code == 204
        assert response.headers["cache-control"] == "no-store"

    asyncio.run(scenario())
    assert seen_tokens == ["token_501"]


@pytest.mark.parametrize(
    "original_uri",
    [
        "",
        "https://attacker.example/auth/1688/token/novnc-websocket",
        "/auth/1688/token/status",
        "/auth/1688/token/desktop/../secrets",
        "/auth/1688/token/desktop/%252e%252e/secrets",
        "/auth/1688/token/desktop/app//base.css",
    ],
)
def test_internal_novnc_authorization_rejects_unapproved_original_uri(
    monkeypatch: pytest.MonkeyPatch,
    original_uri: str,
) -> None:
    async def must_not_authorize(_raw_token: str):
        raise AssertionError("invalid original URI must not resolve a capability")

    monkeypatch.setattr(
        auth_route,
        "_require_authorized_novnc_runtime",
        must_not_authorize,
    )
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/_internal/authorize-1688-novnc",
            "raw_path": b"/_internal/authorize-1688-novnc",
            "query_string": b"",
            "client": ("127.0.0.1", 41000),
            "headers": [(b"x-original-uri", original_uri.encode("ascii"))],
        }
    )

    async def scenario() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await auth_route.authorize_internal_1688_novnc_session(request)
        assert exc_info.value.status_code == 403
        assert exc_info.value.headers == {"Cache-Control": "no-store"}

    asyncio.run(scenario())


def test_internal_novnc_authorization_rejects_non_loopback_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def must_not_authorize(_raw_token: str):
        raise AssertionError("non-loopback caller must not resolve a capability")

    monkeypatch.setattr(
        auth_route,
        "_require_authorized_novnc_runtime",
        must_not_authorize,
    )
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/_internal/authorize-1688-novnc",
            "raw_path": b"/_internal/authorize-1688-novnc",
            "query_string": b"",
            "client": ("203.0.113.10", 41000),
            "headers": [
                (b"x-original-uri", b"/auth/1688/token/novnc-websocket")
            ],
        }
    )

    async def scenario() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await auth_route.authorize_internal_1688_novnc_session(request)
        assert exc_info.value.status_code == 403

    asyncio.run(scenario())


def test_novnc_websocket_rejects_wrong_origin_before_token_or_backend_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", PUBLIC_AUTH_BASE)

    async def must_not_resolve(_raw_token: str):
        raise AssertionError("wrong-Origin request must not resolve a capability")

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", must_not_resolve)
    websocket = _FakeWebSocket(origin="https://attacker.example")

    asyncio.run(auth_route.proxy_1688_novnc_websocket(websocket, "synthetic-token"))
    assert websocket.closed_codes == [1008]


def test_novnc_websocket_inaccessible_token_cannot_reach_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", PUBLIC_AUTH_BASE)

    async def inaccessible(_raw_token: str):
        return None

    def upstream_must_not_open(*_args, **_kwargs):
        raise AssertionError("unauthorized WebSocket must not open the noVNC upstream")

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", inaccessible)
    monkeypatch.setattr(auth_route.aiohttp, "ClientSession", upstream_must_not_open)
    websocket = _FakeWebSocket(origin=PUBLIC_ORIGIN)

    asyncio.run(auth_route.proxy_1688_novnc_websocket(websocket, "synthetic-token"))
    assert websocket.closed_codes == [1008]


@pytest.mark.parametrize("interactive_display", [":98", ":100", "", " :99 "])
def test_novnc_websocket_rejects_every_runtime_display_except_exact_99(
    monkeypatch: pytest.MonkeyPatch,
    interactive_display: str,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", PUBLIC_AUTH_BASE)

    async def accessible(_raw_token: str):
        return SimpleNamespace(
            id=501,
            telegram_user_id=42,
            profile_dir="C:/profiles/client_42",
        )

    async def wrong_display(_session):
        return SimpleNamespace(
            auth_session_id=501,
            connect_engine="raw_chrome",
            runtime_active=True,
            interactive_display=interactive_display,
            interactive_access_authorized=True,
            telegram_user_id=42,
            profile_dir="C:/profiles/client_42",
        )

    def upstream_must_not_open(*_args, **_kwargs):
        raise AssertionError("wrong-display WebSocket must not open the noVNC upstream")

    monkeypatch.setattr(auth_route, "get_accessible_auth_session_by_token", accessible)
    monkeypatch.setattr(auth_route, "_get_runtime_state", wrong_display)
    monkeypatch.setattr(auth_route.aiohttp, "ClientSession", upstream_must_not_open)
    websocket = _FakeWebSocket(origin=PUBLIC_ORIGIN)

    asyncio.run(auth_route.proxy_1688_novnc_websocket(websocket, "synthetic-token"))
    assert websocket.closed_codes == [1008]


def test_novnc_websocket_rejects_missing_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", PUBLIC_AUTH_BASE)
    websocket = _FakeWebSocket(origin=None)

    asyncio.run(auth_route.proxy_1688_novnc_websocket(websocket, "synthetic-token"))
    assert websocket.closed_codes == [1008]


def _action_request(*, host: str, origin: str, forwarded_host: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/auth/1688/synthetic/start-fresh-qr",
            "raw_path": b"/auth/1688/synthetic/start-fresh-qr",
            "query_string": b"",
            "headers": [
                (b"host", host.encode("ascii")),
                (b"origin", origin.encode("ascii")),
                (b"x-forwarded-host", forwarded_host.encode("ascii")),
                (b"x-1688-auth-action", b"fresh-qr"),
                (b"sec-fetch-site", b"same-origin"),
            ],
        }
    )


def test_action_origin_uses_fixed_host_and_ignores_forwarded_host() -> None:
    request = _action_request(
        host="techno1688.duckdns.org",
        origin=PUBLIC_ORIGIN,
        forwarded_host="attacker.example",
    )
    auth_route._require_auth_action_request(request, "fresh-qr")

    forged = _action_request(
        host="techno1688.duckdns.org",
        origin="https://attacker.example",
        forwarded_host="attacker.example",
    )
    with pytest.raises(HTTPException) as exc_info:
        auth_route._require_auth_action_request(forged, "fresh-qr")
    assert exc_info.value.status_code == 403


@pytest.mark.parametrize(
    "invalid_base",
    [
        "http://93.170.73.239:8000/auth/1688",
        "https://techno1688.duckdns.org:444/auth/1688",
        "https://techno1688.duckdns.org/not-auth",
        "https://user:pass@techno1688.duckdns.org/auth/1688",
        "https://techno1688.duckdns.org/auth/1688?token=bad",
    ],
)
def test_public_auth_base_requires_canonical_trusted_https(
    monkeypatch: pytest.MonkeyPatch,
    invalid_base: str,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", invalid_base)
    with pytest.raises(Public1688AuthBaseUrlConfigurationError):
        require_public_1688_auth_base_url()


def test_public_auth_base_accepts_reviewed_https_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", PUBLIC_AUTH_BASE)
    assert require_public_1688_auth_base_url() == PUBLIC_AUTH_BASE


def test_repository_nginx_contract_is_fixed_fail_closed_and_token_private() -> None:
    final_config = (ROOT / "deploy/nginx/techno1688.conf").read_text(encoding="utf-8")
    bootstrap = (ROOT / "deploy/nginx/techno1688-http-bootstrap.conf").read_text(
        encoding="utf-8"
    )

    assert "server_name techno1688.duckdns.org;" in final_config
    assert "ssl_reject_handshake" not in final_config
    assert "server 127.0.0.1:8000;" in final_config
    assert "server 127.0.0.1:6080;" in final_config
    assert "0.0.0.0" not in final_config
    assert "listen [::]" not in final_config
    assert final_config.count("auth_request /_internal/authorize-1688-novnc;") == 2
    assert "location = /_internal/authorize-1688-novnc" in final_config
    assert "        internal;" in final_config
    assert "proxy_set_header X-Original-URI $request_uri;" in final_config
    assert "proxy_pass http://techno1688_api/_internal/authorize-1688-novnc;" in final_config
    assert "$connect_token" not in final_config
    assert "proxy_pass http://techno1688_novnc;" in final_config
    assert "proxy_set_header Upgrade $http_upgrade;" in final_config
    assert "proxy_set_header Connection \"upgrade\";" in final_config
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in final_config
    assert "$proxy_add_x_forwarded_for" not in final_config
    assert "access_log off;" in final_config
    assert "Cache-Control \"no-store\" always" in final_config
    assert "frame-ancestors 'self'" in final_config
    assert "X-Frame-Options \"DENY\"" in final_config
    assert "/etc/letsencrypt/live/techno1688.duckdns.org/fullchain.pem" in final_config
    assert "BEGIN PRIVATE KEY" not in final_config

    assert "ssl_certificate" not in bootstrap
    assert "location ^~ /.well-known/acme-challenge/" in bootstrap
    assert "access_log off;" in bootstrap
    assert "return 503;" in bootstrap


def test_internal_nginx_auth_subrequest_preserves_loopback_peer_for_uvicorn() -> None:
    final_config = (ROOT / "deploy/nginx/techno1688.conf").read_text(encoding="utf-8")
    internal_authorizer = _nginx_location_block(
        final_config,
        "location = /_internal/authorize-1688-novnc",
    )

    assert 'proxy_set_header X-Forwarded-For "";' in internal_authorizer
    assert "proxy_set_header X-Forwarded-For $remote_addr;" not in internal_authorizer
    assert "proxy_set_header X-Original-URI $request_uri;" in internal_authorizer
    assert "proxy_pass http://techno1688_api/_internal/authorize-1688-novnc;" in (
        internal_authorizer
    )


def test_repository_nginx_118_tls_routing_requires_canonical_sni_and_host() -> None:
    final_config = (ROOT / "deploy/nginx/techno1688.conf").read_text(encoding="utf-8")
    default_http = _nginx_server_block(final_config, "listen 80 default_server;")
    default_tls = _nginx_server_block(final_config, "listen 443 ssl default_server;")
    application_tls = _nginx_server_block(final_config, "listen 443 ssl;")
    application_preamble = application_tls.split("\n    location", maxsplit=1)[0]

    assert "server_name _;" in default_http
    assert "access_log off;" in default_http
    assert "error_log /var/log/nginx/techno1688_error.log crit;" in default_http
    assert "return 444;" in default_http
    assert "proxy_pass" not in default_http

    certificate = "/etc/letsencrypt/live/techno1688.duckdns.org/fullchain.pem"
    certificate_key = "/etc/letsencrypt/live/techno1688.duckdns.org/privkey.pem"
    assert f"ssl_certificate {certificate};" in default_tls
    assert f"ssl_certificate_key {certificate_key};" in default_tls
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in default_tls
    assert "server_name _;" in default_tls
    assert "access_log off;" in default_tls
    assert "error_log /var/log/nginx/techno1688_error.log crit;" in default_tls
    assert "return 444;" in default_tls
    assert "ssl_reject_handshake" not in default_tls
    assert "proxy_pass" not in default_tls
    assert "auth_request" not in default_tls
    assert "techno1688_api" not in default_tls
    assert "techno1688_novnc" not in default_tls

    assert "server_name techno1688.duckdns.org;" in application_tls
    assert (
        'if ($ssl_server_name != "techno1688.duckdns.org") { return 444; }'
        in application_tls
    )
    assert (
        'if ($http_host !~* "^techno1688\\.duckdns\\.org(?::443)?$") '
        "{ return 444; }" in application_preamble
    )
    host_guard = re.search(
        r'if \(\$http_host !~\* "(?P<pattern>[^"]+)"\) \{ return 444; \}',
        application_preamble,
    )
    assert host_guard is not None
    canonical_host_pattern = re.compile(host_guard.group("pattern"), re.IGNORECASE)
    for allowed_host in (
        "techno1688.duckdns.org",
        "TECHNO1688.DUCKDNS.ORG",
        "techno1688.duckdns.org:443",
    ):
        assert canonical_host_pattern.fullmatch(allowed_host) is not None
    for rejected_host in (
        "",
        "attacker.example",
        "93.170.73.239",
        "techno1688.duckdns.org.attacker.example",
        "techno1688.duckdns.org:80",
        "techno1688.duckdns.org.",
        "techno1688.duckdns.org:443@attacker.example",
    ):
        assert canonical_host_pattern.fullmatch(rejected_host) is None
    assert "access_log off;" in application_preamble
    assert "error_log /var/log/nginx/techno1688_error.log crit;" in application_preamble
    assert "proxy_pass http://techno1688_api;" in application_tls
    assert "proxy_pass http://techno1688_novnc;" in application_tls
    assert application_tls.count("auth_request /_internal/authorize-1688-novnc;") == 2
    assert "access_log off;" in application_tls


def test_api_launcher_and_systemd_edge_contract_are_loopback_scoped() -> None:
    launcher = (ROOT / "scripts/commercial/run_api_vps.sh").read_text(encoding="utf-8")
    api_dropin = (
        ROOT
        / "deploy/systemd/techno1688-api-recovery.service.d/secure-edge.conf"
    ).read_text(encoding="utf-8")
    bot_dropin = (
        ROOT
        / "deploy/systemd/techno1688-bot-recovery.service.d/secure-edge.conf"
    ).read_text(encoding="utf-8")
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    renewal_hook = (
        ROOT / "deploy/certbot/renewal-hooks/deploy/techno1688-nginx-reload"
    ).read_text(encoding="utf-8")

    assert 'API_HOST="127.0.0.1"' in launcher
    assert 'API_HOST="${API_HOST:-0.0.0.0}"' not in launcher
    assert "--proxy-headers" in launcher
    assert '--forwarded-allow-ips "127.0.0.1"' in launcher
    assert "https://techno1688.duckdns.org/auth/1688" in api_dropin
    assert "https://techno1688.duckdns.org/auth/1688" in bot_dropin
    assert "After=nginx.service" in api_dropin
    assert "After=nginx.service techno1688-api-recovery.service" in bot_dropin
    assert "websockets==16.0" in requirements.splitlines()
    assert "websockets==15.0.1" not in requirements
    assert renewal_hook.startswith("#!/bin/sh\nset -eu\n")
    assert "/usr/sbin/nginx -t" in renewal_hook
    assert "/usr/bin/systemctl reload nginx.service" in renewal_hook
