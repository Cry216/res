from __future__ import annotations

import asyncio
import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.api.routes import auth_1688 as auth_1688_route
from app.db.models import Base, User1688AuthSession, User1688AuthSessionStatus, User1688AuthStatus
from app.db.repositories import get_user_1688_session
import app.services.user_1688_auth_browser_service as broker_module
import app.services.user_1688_session_service as session_module
from app.services.user_1688_auth_browser_service import (
    AuthBrowserEmailOtpError,
    AuthPageDetection,
    AuthBrowserQrRefreshError,
    AuthBrowserStatusView,
    User1688AuthBrowserBroker,
    detect_1688_auth_page_state,
    detect_1688_qr_expired,
    inspect_1688_auth_page,
)
from app.services.user_1688_session_service import (
    consume_user_1688_auth_session_token,
    create_user_1688_auth_session,
)


class FakeBodyLocator:
    def __init__(self, text: str) -> None:
        self.text = text

    async def inner_text(self, **_kwargs) -> str:
        return self.text


class FakeVisibilityLocator:
    def __init__(self, visible: bool) -> None:
        self.visible = visible

    @property
    def first(self):
        return self

    async def is_visible(self, **_kwargs) -> bool:
        return self.visible

    async def count(self) -> int:
        return 1 if self.visible else 0

    def nth(self, _index: int):
        return self


class FakeActionLocator:
    def __init__(
        self,
        actions: list[str],
        *,
        action: str,
        text: str = "",
        value: str | None = None,
        visible: bool = True,
        enabled: bool = True,
        editable: bool = True,
        tag: str = "button",
        input_type: str | None = None,
        role: str | None = None,
        aria_label: str | None = None,
        title: str | None = None,
        bounding_box_exists: bool = True,
        on_click=None,
        on_fill=None,
        maxlength: str | None = None,
        inputmode: str | None = None,
        autocomplete: str | None = None,
        placeholder: str | None = None,
        name: str | None = None,
        element_id: str | None = None,
        fill_error: bool = False,
        click_error: bool = False,
        descendant_text: str | None = None,
        form_key: str | None = None,
        container_key: str | None = "challenge",
        clickable_ancestor: bool | None = None,
        candidate_root_tag: str = "div",
        candidate_root_dom_depth: int = 4,
        nearest_common_ancestor_category: str = "generic_container",
        node_sets_overlap: bool = True,
        canonical_heading_count: int = 1,
        canonical_control_count: int = 1,
        href: str | None = None,
        onclick: str | None = None,
        form_action: str | None = None,
        dom_action: str | None = None,
    ) -> None:
        self.actions = actions
        self.action = action
        self.text = text
        self.value = value
        self.visible = visible
        self.enabled = enabled
        self.editable = editable
        self.tag = tag
        self.input_type = input_type
        self.role = role
        self.aria_label = aria_label
        self.title = title
        self.bounding_box_exists = bounding_box_exists
        self.on_click = on_click
        self.on_fill = on_fill
        self.maxlength = maxlength
        self.inputmode = inputmode
        self.autocomplete = autocomplete
        self.placeholder = placeholder
        self.name = name
        self.element_id = element_id
        self.fill_error = fill_error
        self.click_error = click_error
        self.descendant_text = descendant_text
        self.form_key = form_key
        self.container_key = container_key
        self.clickable_ancestor = clickable_ancestor
        self.candidate_root_tag = candidate_root_tag
        self.candidate_root_dom_depth = candidate_root_dom_depth
        self.nearest_common_ancestor_category = nearest_common_ancestor_category
        self.node_sets_overlap = node_sets_overlap
        self.canonical_heading_count = canonical_heading_count
        self.canonical_control_count = canonical_control_count
        self.href = href
        self.onclick = onclick
        self.form_action = form_action
        self.dom_action = dom_action
        self.fill_count = 0
        self.filled_lengths: list[int] = []

    async def is_visible(self, **_kwargs) -> bool:
        return self.visible

    async def is_enabled(self, **_kwargs) -> bool:
        return self.enabled

    async def is_editable(self, **_kwargs) -> bool:
        return self.editable and self.enabled

    async def inner_text(self, **_kwargs) -> str:
        return self.text

    async def count(self) -> int:
        return 1

    async def get_attribute(self, name: str, **_kwargs):
        if name == "value":
            return self.text if self.value is None else self.value
        if name == "type":
            return self.input_type
        if name == "role":
            return self.role
        if name == "aria-label":
            return self.aria_label
        if name == "title":
            return self.title
        if name == "maxlength":
            return self.maxlength
        if name == "inputmode":
            return self.inputmode
        if name == "autocomplete":
            return self.autocomplete
        if name == "placeholder":
            return self.placeholder
        if name == "name":
            return self.name
        if name == "id":
            return self.element_id
        if name == "href":
            return self.href
        if name == "onclick":
            return self.onclick
        if name == "formaction":
            return self.form_action
        if name == "action":
            return self.dom_action
        return None

    async def evaluate(self, expression: str, otp_input=None):
        if "phone_binding_same_container" in expression:
            heading_form_key = getattr(otp_input, "form_key", None)
            same_form = (
                self.form_key is not None
                and self.form_key == heading_form_key
            )
            form_conflict = bool(
                (self.form_key or heading_form_key)
                and (
                    self.form_key is None
                    or heading_form_key is None
                    or self.form_key != heading_form_key
                )
            )
            same_container = (
                self.container_key is not None
                and self.container_key == getattr(otp_input, "container_key", None)
                and self.nearest_common_ancestor_category != "document_root"
                and self.node_sets_overlap
                and self.canonical_heading_count == 1
                and self.canonical_control_count == 1
                and not form_conflict
            )
            return {
                "same_container": same_container,
                "candidate_root_tag": self.candidate_root_tag,
                "candidate_root_dom_depth": self.candidate_root_dom_depth,
                "nearest_common_ancestor_category": (
                    self.nearest_common_ancestor_category
                ),
                "same_form": same_form,
                "form_conflict": form_conflict,
                "node_sets_overlap": self.node_sets_overlap,
                "canonical_heading_count": self.canonical_heading_count,
                "canonical_control_count": self.canonical_control_count,
                "heading_tag": getattr(otp_input, "tag", "none"),
                "heading_role": getattr(otp_input, "role", None) or "none",
                "heading_type": getattr(otp_input, "input_type", None) or "none",
                "control_tag": self.tag,
                "control_role": self.role or "none",
                "control_type": self.input_type or "none",
            }
        if "descendant_label_category" in expression:
            labels = {
                "\u786e\u5b9a": "confirm_definite",
                "\u786e\u8ba4": "confirm_confirm",
                "\u63d0\u4ea4": "confirm_submit",
                "\u9a8c\u8bc1": "confirm_verify",
                "\u4e0b\u4e00\u6b65": "confirm_next",
                "\u5b8c\u6210": "confirm_complete",
            }
            descendant_label = "".join((self.descendant_text or "").split())
            input_type = (self.input_type or "").casefold()
            effective_type = input_type or ("submit" if self.tag == "button" else "")
            submit_capable = (self.tag == "button" and effective_type == "submit") or (
                self.tag == "input" and effective_type == "submit"
            )
            clickable = self.clickable_ancestor
            if clickable is None:
                clickable = (
                    self.tag in {"button", "a"}
                    or (self.role or "").casefold() == "button"
                    or submit_capable
                )
            return {
                "form_associated": self.form_key is not None,
                "otp_form_associated": getattr(otp_input, "form_key", None) is not None,
                "same_form": self.form_key is not None
                and self.form_key == getattr(otp_input, "form_key", None),
                "same_challenge_container": self.container_key is not None
                and self.container_key == getattr(otp_input, "container_key", None),
                "submit_capable": submit_capable,
                "clickable_ancestor": bool(clickable),
                "descendant_label_match": descendant_label in labels,
                "descendant_label_category": labels.get(descendant_label, "none"),
            }
        return self.tag

    async def element_handle(self, **_kwargs):
        return self

    async def bounding_box(self, **_kwargs):
        if not self.visible or not self.bounding_box_exists:
            return None
        return {"x": 1, "y": 1, "width": 10, "height": 10}

    async def click(self, **_kwargs) -> None:
        if self.click_error:
            raise RuntimeError("safe fake click failure")
        self.actions.append(self.action)
        if self.on_click is not None:
            self.on_click()

    async def fill(self, value: str, **_kwargs) -> None:
        if self.fill_error:
            raise RuntimeError("safe fake fill failure")
        self.fill_count += 1
        self.filled_lengths.append(len(value))
        self.actions.append("otp_cleared" if not value else "otp_filled")
        if self.on_fill is not None:
            self.on_fill(value)


class FakeLocatorCollection:
    def __init__(self, locators=()) -> None:
        self.locators = list(locators)

    @property
    def first(self):
        return self.locators[0] if self.locators else FakeVisibilityLocator(False)

    async def count(self) -> int:
        return len(self.locators)

    def nth(self, index: int):
        return self.locators[index]


class FakeAuthFrame:
    def __init__(
        self,
        *,
        url: str = "about:blank",
        body_text: str = "",
        title_text: str = "",
        visible_selectors=(),
        selector_locators=None,
        detached: bool = False,
        ready_state: str = "complete",
        body_child_count: int = 1,
        document_height: int = 900,
        header_present: bool = False,
        main_content_present: bool = False,
    ) -> None:
        self.url = url
        self.body_text = body_text
        self.title_text = title_text
        self.visible_selectors = set(visible_selectors)
        self.selector_locators = dict(selector_locators or {})
        self.detached = detached
        self.ready_state = ready_state
        self.body_child_count = body_child_count
        self.document_height = document_height
        self.header_present = header_present
        self.main_content_present = main_content_present

    def locator(self, selector: str):
        if selector == "body":
            return FakeBodyLocator(self.body_text)
        if selector == "title":
            return FakeBodyLocator(self.title_text)
        if selector in self.selector_locators:
            return FakeLocatorCollection(self.selector_locators[selector])
        return FakeVisibilityLocator(selector in self.visible_selectors)

    def is_detached(self) -> bool:
        return self.detached

    async def evaluate(self, expression: str):
        if "auth_workspace_render_probe" not in expression:
            return None
        return {
            "ready_state": self.ready_state,
            "body_present": True,
            "body_child_count": self.body_child_count,
            "document_height": self.document_height,
            "header_present": self.header_present,
            "main_content_present": self.main_content_present,
        }


class FakeQrButton:
    def __init__(self, page, text: str) -> None:
        self.page = page
        self.text = text

    @property
    def first(self):
        return self

    async def is_visible(self, **_kwargs) -> bool:
        return True

    async def click(self, **_kwargs) -> None:
        self.page.actions.append("qr_click")
        if self.text in {"\u4e8c\u7ef4\u7801\u5df2\u5931\u6548", "\u5237\u65b0\u4e8c\u7ef4\u7801"}:
            self.page.actions.append("qr_refresh_click")
            self.page.body_text = "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u7801\u767b\u5f55"


class FakeCookieContext:
    def __init__(self, cookies=None) -> None:
        self._cookies = list(cookies or [])

    async def cookies(self):
        return list(self._cookies)


class FakeAuthPage:
    def __init__(
        self,
        *,
        body_text: str = "",
        cookies=None,
        title_text: str = "1688",
        visible_selectors=(),
        selector_locators=None,
        frames=(),
        ready_state: str = "complete",
        body_child_count: int = 1,
        document_height: int = 900,
        header_present: bool = False,
        main_content_present: bool = False,
        goto_response_status: int | None = None,
        goto_final_url: str | None = None,
        reload_callback=None,
        reload_error: Exception | None = None,
        reload_available: bool = False,
    ) -> None:
        self.url = "about:blank"
        self.body_text = body_text
        self.title_text = title_text
        self.visible_selectors = set(visible_selectors)
        self.selector_locators = dict(selector_locators or {})
        self.frames = list(frames)
        self.context = FakeCookieContext(cookies)
        self.actions: list[str] = []
        self.closed = False
        self.ready_state = ready_state
        self.body_child_count = body_child_count
        self.document_height = document_height
        self.header_present = header_present
        self.main_content_present = main_content_present
        self.goto_response_status = goto_response_status
        self.goto_final_url = goto_final_url
        self.reload_callback = reload_callback
        self.reload_error = reload_error
        self.reload_kwargs: list[dict[str, object]] = []
        if not (reload_available or reload_callback is not None or reload_error is not None):
            self.reload = None

    async def goto(self, url: str, **_kwargs):
        self.url = self.goto_final_url or url
        self.actions.append(f"goto:{url}")
        if self.goto_response_status is None:
            return None
        return SimpleNamespace(status=self.goto_response_status)

    async def reload(self, **kwargs):
        self.actions.append("reload")
        self.reload_kwargs.append(dict(kwargs))
        if self.reload_error is not None:
            raise self.reload_error
        if self.reload_callback is not None:
            result = self.reload_callback(self)
            if asyncio.iscoroutine(result):
                await result

    def get_by_text(self, text: str, **_kwargs):
        return FakeQrButton(self, text)

    async def screenshot(self, **_kwargs) -> bytes:
        self.actions.append("screenshot")
        return b"fake-auth-png"

    async def title(self) -> str:
        return self.title_text

    def is_closed(self) -> bool:
        return self.closed

    async def close(self, **_kwargs) -> None:
        self.actions.append("close")
        self.closed = True

    async def evaluate(self, expression: str):
        if "auth_workspace_render_probe" not in expression:
            return None
        return {
            "ready_state": self.ready_state,
            "body_present": True,
            "body_child_count": self.body_child_count,
            "document_height": self.document_height,
            "header_present": self.header_present,
            "main_content_present": self.main_content_present,
        }

    def locator(self, selector: str):
        if selector == "body":
            return FakeBodyLocator(self.body_text)
        if selector in self.selector_locators:
            return FakeLocatorCollection(self.selector_locators[selector])
        return FakeVisibilityLocator(selector in self.visible_selectors)


class FakeAuthContext:
    def __init__(self, *pages: FakeAuthPage, probe_pages=()) -> None:
        self.pages = list(pages)
        self._probe_pages = list(probe_pages)
        first_context = getattr(self.pages[0], "context", None) if self.pages else None
        self._cookies = list(getattr(first_context, "_cookies", ()) or ())
        for page in self.pages:
            page.context = self

    async def cookies(self):
        return list(self._cookies)

    async def new_page(self) -> FakeAuthPage:
        page = self._probe_pages.pop(0) if self._probe_pages else FakeAuthPage()
        page.context = self
        self.pages.append(page)
        return page


def _buyer_workspace_page(
    *,
    body_text: str | None = None,
    title_text: str = "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
    url: str = "https://work.1688.com/home",
    cookies=None,
    frames=(),
    goto_response_status: int | None = None,
    goto_final_url: str | None = None,
) -> FakeAuthPage:
    page = FakeAuthPage(
        body_text=body_text
        or (
            "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
            "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
        ),
        title_text=title_text,
        cookies=cookies,
        frames=frames,
        goto_response_status=goto_response_status,
        goto_final_url=goto_final_url,
    )
    page.url = url
    return page


def _finish_strict_shutdown(
    result,
    *,
    context_closed: bool = True,
    playwright_stopped: bool = True,
) -> None:
    if result is None:
        return
    result.context_closed = context_closed
    result.playwright_stopped = playwright_stopped
    if not context_closed:
        result.context_close_error = RuntimeError("context close failed")
    if not playwright_stopped:
        result.playwright_stop_error = RuntimeError("playwright stop failed")


async def _install_active_workspace_runtime(
    broker: User1688AuthBrowserBroker,
    page: FakeAuthPage,
    tmp_path: Path,
    monkeypatch,
    *,
    auth_session_id: int,
) -> tuple[broker_module._AuthBrowserRuntime, asyncio.Event, asyncio.Task[None]]:
    profile_root = (tmp_path / "browser_profiles_commercial").resolve(strict=False)
    profile_dir = (profile_root / "client_42").resolve(strict=False)
    profile_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
    keep_active = asyncio.Event()
    task = asyncio.create_task(keep_active.wait())
    runtime = broker_module._AuthBrowserRuntime(
        auth_session_id=auth_session_id,
        telegram_user_id=42,
        profile_dir=profile_dir,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        status="login_required",
        page=page,
        task=task,
    )
    broker._runtimes[auth_session_id] = runtime

    async def current(subject, transition, *_args, **_kwargs):
        assert transition is None
        return subject

    monkeypatch.setattr(broker, "_guarded_transition", current)
    return runtime, keep_active, task


async def _make_db(tmp_path: Path, monkeypatch, filename: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/{filename}")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(session_module, "AsyncSessionLocal", Session)
    return engine, Session


_EMAIL_CHALLENGE_BODY = (
    "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
    "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1 "
    "b***r@example.com \u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
)


@pytest.fixture(autouse=True)
def _exercise_legacy_playwright_connect_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This historical module validates the retained rollback implementation.

    Commercial UC-default orchestration is covered separately by the Phase 2
    integration tests. Pinning the legacy engine here prevents these Playwright
    fakes from accidentally starting a real UC browser.
    """

    monkeypatch.setenv("SUPPLIER_1688_COMMERCIAL_CONNECT_ENGINE", "playwright")


def _email_request_locators(*controls: FakeActionLocator) -> dict[str, list[FakeActionLocator]]:
    return {
        broker_module._EMAIL_CODE_REQUEST_SELECTOR: list(controls),
        broker_module._EMAIL_OTP_INPUT_SELECTOR: [
            FakeActionLocator([], action="unused_otp", tag="input", input_type="text")
        ],
    }


def _otp_input(actions: list[str], **kwargs) -> FakeActionLocator:
    return FakeActionLocator(
        actions,
        action="unused_input",
        tag="input",
        input_type="text",
        maxlength="6",
        inputmode="numeric",
        autocomplete="one-time-code",
        **kwargs,
    )


def _phone_binding_locators(
    actions: list[str],
    *,
    heading_text: str = "\u7ed1\u5b9a\u624b\u673a",
    control_text: str = "\u7ed1\u5b9a\u624b\u673a",
    heading_container: str | None = "phone-binding",
    control_container: str | None = "phone-binding",
    heading_form: str | None = None,
    control_form: str | None = None,
    control_visible: bool = True,
    control_enabled: bool = True,
    control_bounding_box_exists: bool = True,
    candidate_root_tag: str = "div",
    candidate_root_dom_depth: int = 4,
    nearest_common_ancestor_category: str = "generic_container",
    node_sets_overlap: bool = True,
    canonical_heading_count: int = 1,
    canonical_control_count: int = 1,
    heading_tag: str = "h1",
    control_tag: str = "button",
    control_type: str | None = None,
    control_role: str | None = None,
    control_href: str | None = None,
) -> dict[str, list[FakeActionLocator]]:
    return {
        broker_module._PHONE_BINDING_HEADING_SELECTOR: [
            FakeActionLocator(
                actions,
                action="unused_heading",
                text=heading_text,
                tag=heading_tag,
                container_key=heading_container,
                form_key=heading_form,
            )
        ],
        broker_module._PHONE_BINDING_CONTROL_SELECTOR: [
            FakeActionLocator(
                actions,
                action="bind_phone_clicked",
                text=control_text,
                tag=control_tag,
                input_type=control_type,
                role=control_role,
                href=control_href,
                container_key=control_container,
                form_key=control_form,
                visible=control_visible,
                enabled=control_enabled,
                bounding_box_exists=control_bounding_box_exists,
                candidate_root_tag=candidate_root_tag,
                candidate_root_dom_depth=candidate_root_dom_depth,
                nearest_common_ancestor_category=(
                    nearest_common_ancestor_category
                ),
                node_sets_overlap=node_sets_overlap,
                canonical_heading_count=canonical_heading_count,
                canonical_control_count=canonical_control_count,
            )
        ],
    }


async def _classify_post_otp_test_page(page: FakeAuthPage):
    detection = AuthPageDetection(
        status="login_required",
        current_url=page.url,
        qr_scanned=True,
        phone_confirmation_pending=False,
        reason="authenticated_navigation_hint_only",
    )
    inspection = broker_module._AuthPageInspection(
        page=page,
        detection=detection,
        screenshot_png=None,
        qr_expired=False,
        pages_count=1,
    )
    return await broker_module._classify_email_otp_post_submit_state(page, inspection)


async def _install_live_email_runtime(
    monkeypatch,
    tmp_path: Path,
    page: FakeAuthPage,
    *,
    clock=None,
):
    profile_root = tmp_path / "browser_profiles_commercial"
    profile_dir = (profile_root / "client_42").resolve(strict=False)
    profile_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
    now = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    session = SimpleNamespace(
        id=701,
        telegram_user_id=42,
        public_id="public-email-test",
        profile_dir=str(profile_dir),
        status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
        expires_at=now + timedelta(minutes=5),
        last_error=None,
        completed_at=None,
        is_expired=False,
    )
    FakeAuthContext(page)
    blocker = asyncio.Event()
    runtime_task = asyncio.create_task(blocker.wait())
    broker = User1688AuthBrowserBroker(
        clock=clock or (lambda: now),
        sleep=lambda _seconds: asyncio.sleep(0),
    )
    runtime = broker_module._AuthBrowserRuntime(
        auth_session_id=session.id,
        telegram_user_id=session.telegram_user_id,
        profile_dir=profile_dir,
        expires_at=session.expires_at,
        status="email_verification_required",
        task=runtime_task,
        page=page,
        qr_scanned=True,
        qr_scanned_seen=True,
        security_challenge_detected=True,
        email_challenge_detected=True,
    )
    broker._runtimes[session.id] = runtime

    async def current(subject, transition, *_args, **_kwargs):
        if transition is None:
            return subject
        return SimpleNamespace(applied=True, session=session)

    async def no_processes(_user_id: int):
        return ()

    monkeypatch.setattr(broker, "_guarded_transition", current)
    monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
    return broker, runtime, session, runtime_task


async def _stop_fake_runtime(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _email_otp_request(
    *,
    code: str | None = None,
    csrf: bool = True,
    origin: str | None = None,
    action: str = "email-otp",
) -> Request:
    body = b"" if code is None else json.dumps({"code": code}).encode("utf-8")
    headers = [(b"host", b"auth.example.com"), (b"content-type", b"application/json")]
    if csrf:
        headers.append((b"x-1688-auth-action", action.encode("ascii")))
        headers.append((b"sec-fetch-site", b"same-origin"))
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.request", "body": b"", "more_body": False}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/auth/1688/safe-token/email-verification",
            "headers": headers,
            "server": ("auth.example.com", 443),
            "client": ("127.0.0.1", 12345),
        },
        receive,
    )


def test_auth_browser_challenge_completion_uses_exact_profile_and_requires_uc_verification(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_connected.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(1682256862, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        page = FakeAuthPage()
        cold_page = _buyer_workspace_page()
        contexts = iter((FakeAuthContext(page), FakeAuthContext(cold_page)))
        opened_profiles: list[Path] = []
        contexts_closed = 0
        events: list[str] = []

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                assert self.held is True
                self.held = False
                events.append("lease_released")

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            events.append("lease_acquired")
            return lease

        @asynccontextmanager
        async def fake_context(profile_dir: Path, *, strict_close_result=None):
            nonlocal contexts_closed
            assert lease.held is True
            opened_profiles.append(profile_dir)
            events.append("context_opened")
            try:
                yield next(contexts)
            finally:
                contexts_closed += 1
                _finish_strict_shutdown(strict_close_result)
                events.append("context_closed")

        cleanup_calls: list[int] = []

        async def fake_cleanup(user_id: int):
            assert lease.held is True
            cleanup_calls.append(user_id)
            events.append("cleanup")
            return SimpleNamespace(final_busy=False)

        real_mark_connected = broker_module.mark_auth_session_connected

        async def mark_connected_after_close(*args, **kwargs):
            assert contexts_closed == 2
            events.append("connected_transition")
            return await real_mark_connected(*args, **kwargs)

        states = iter(("email_verification_required", "connected", "connected"))

        async def fake_detect(_page, **_kwargs):
            status = next(states)
            if status == "connected":
                _page.url = "https://work.1688.com/home"
            return AuthPageDetection(
                status=status,
                current_url=str(_page.url),
                qr_scanned=status == "email_verification_required",
                phone_confirmation_pending=False,
                reason=(
                    "email_verification_required"
                    if status == "email_verification_required"
                    else "test_state"
                ),
                security_challenge_detected=status == "email_verification_required",
                email_challenge_detected=status == "email_verification_required",
                challenge_evidence=("text_email_verification",)
                if status == "email_verification_required"
                else (),
            )

        async def no_delay(_seconds: float) -> None:
            return None

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "acquire_1688_browser_profile_lock", fake_acquire)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", fake_detect)
        monkeypatch.setattr(broker_module, "mark_auth_session_connected", mark_connected_after_close)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=no_delay)

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_status(consumed.session)

        expected_profile = (profile_root / "client_1682256862").resolve(strict=False)
        assert opened_profiles == [expected_profile, expected_profile]
        assert cleanup_calls == [1682256862, 1682256862]
        assert contexts_closed == 2
        assert lease.held is False
        assert events == [
            "lease_acquired",
            "cleanup",
            "context_opened",
            "context_closed",
            "context_opened",
            "context_closed",
            "cleanup",
            "lease_released",
        ]
        assert status.status == "workspace_verification_pending"
        assert status.login_detection_reason == "production_uc_verification_required"
        assert status.screenshot_available is True
        assert await broker.get_screenshot(consumed.session) == b"fake-auth-png"
        assert page.actions[0] == "goto:https://login.1688.com/member/signin.htm"
        assert "qr_click" not in page.actions
        assert cold_page.actions == ["screenshot"]
        assert not any("send" in action for action in page.actions)

        async with Session() as db_session:
            auth_record = (
                await db_session.execute(select(User1688AuthSession).where(User1688AuthSession.id == consumed.session.id))
            ).scalar_one()
            user_session = await get_user_1688_session(1682256862, session=db_session)
        assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        await engine.dispose()

    asyncio.run(run())


def test_email_code_request_clicks_one_visible_main_page_control(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []

        def show_countdown() -> None:
            page.body_text = f"{_EMAIL_CHALLENGE_BODY} Request another code in 60s"

        request_control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            on_click=show_countdown,
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(request_control),
        )
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            status = await broker.request_email_verification_code_for_session(session)
            assert actions == ["request_code_clicked"]
            assert status.status == "email_verification_required"
            assert status.masked_email == "b***r@example.com"
            assert status.email_code_request_cooldown_seconds == 60
            assert runtime.page is page
            assert runtime.task is task
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_clicks_visible_iframe_control(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []

        def disable_after_click() -> None:
            control.enabled = False

        control = FakeActionLocator(
            actions,
            action="iframe_request_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            on_click=disable_after_click,
        )
        frame = FakeAuthFrame(
            url="https://passport.taobao.com/iv/identity_verify.htm",
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        page = FakeAuthPage(body_text="public shell", frames=[frame])
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            await broker.request_email_verification_code_for_session(session)
            assert actions == ["iframe_request_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_supports_input_button_like_control(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []

        def disable_after_click() -> None:
            control.enabled = False

        control = FakeActionLocator(
            actions,
            action="input_request_clicked",
            text="\u83b7\u53d6\u9a8c\u8bc1\u7801",
            tag="input",
            input_type="button",
            on_click=disable_after_click,
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            await broker.request_email_verification_code_for_session(session)
            assert actions == ["input_request_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_requires_control_otp_and_masked_email_on_same_surface(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="must_not_click",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={broker_module._EMAIL_CODE_REQUEST_SELECTOR: [control]},
            frames=[
                FakeAuthFrame(
                    body_text=_EMAIL_CHALLENGE_BODY,
                    selector_locators={
                        broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                            FakeActionLocator([], action="unused", tag="input")
                        ]
                    },
                )
            ],
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.request_email_verification_code_for_session(session)
            assert blocked.value.code == "email_code_control_not_found"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("visible", "enabled", "expected"),
    [
        (False, True, "email_code_control_not_visible"),
        (True, False, "email_code_control_disabled"),
    ],
)
def test_email_code_request_rejects_invisible_or_disabled_control_with_exact_reason(
    monkeypatch,
    tmp_path: Path,
    visible: bool,
    enabled: bool,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="must_not_click",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            visible=visible,
            enabled=enabled,
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.request_email_verification_code_for_session(session)
            assert blocked.value.code == expected
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_rejects_ambiguous_controls_and_captcha(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        controls = [
            FakeActionLocator(actions, action="must_not_click", text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6"),
            FakeActionLocator(actions, action="must_not_click", text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6"),
        ]
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(*controls),
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as ambiguous:
                await broker.request_email_verification_code_for_session(session)
            assert ambiguous.value.code == "email_code_control_ambiguous"
            assert actions == []

            page.body_text = f"{_EMAIL_CHALLENGE_BODY} \u8bf7\u62d6\u52a8\u6ed1\u5757"
            page.selector_locators.update(_email_request_locators(controls[0]))
            with pytest.raises(AuthBrowserEmailOtpError) as captcha:
                await broker.request_email_verification_code_for_session(session)
            assert captcha.value.code == "email_code_captcha_detected"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_rejects_frame_detached_before_click(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="must_not_click",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
        )
        frame = FakeAuthFrame(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        page = FakeAuthPage(body_text="public shell", frames=[frame])
        real_resolve = broker_module._resolve_email_otp_surface_target

        async def detach_after_resolve(*args, **kwargs):
            target = await real_resolve(*args, **kwargs)
            frame.detached = True
            return target

        monkeypatch.setattr(broker_module, "_resolve_email_otp_surface_target", detach_after_resolve)
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.request_email_verification_code_for_session(session)
            assert blocked.value.code == "email_code_frame_detached"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_click_without_dom_change_is_not_confirmed(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as unconfirmed:
                await broker.request_email_verification_code_for_session(session)
            assert unconfirmed.value.code == "email_code_click_not_confirmed"
            assert actions == ["request_code_clicked"]
            assert runtime.email_code_requested_at is None
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    "stale_evidence",
    [
        "Request another code in 60s",
        "\u9a8c\u8bc1\u7801\u5df2\u53d1\u9001",
    ],
)
def test_email_code_request_requires_new_post_click_evidence(
    monkeypatch,
    tmp_path: Path,
    stale_evidence: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
        )
        page = FakeAuthPage(
            body_text=f"{_EMAIL_CHALLENGE_BODY} {stale_evidence}",
            selector_locators=_email_request_locators(control),
        )
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as unconfirmed:
                await broker.request_email_verification_code_for_session(session)
            assert unconfirmed.value.code == "email_code_click_not_confirmed"
            assert actions == ["request_code_clicked"]
            assert runtime.email_code_requested_at is None
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_cooldown_starts_at_confirmed_time(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        current_time = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)

        def confirm_request() -> None:
            nonlocal current_time
            control.enabled = False
            current_time += timedelta(seconds=5)

        control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            on_click=confirm_request,
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
            clock=lambda: current_time,
        )
        try:
            await broker.request_email_verification_code_for_session(session)
            assert runtime.email_code_requested_at == current_time
            assert current_time == datetime(2026, 7, 22, 10, 0, 5, tzinfo=timezone.utc)
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_code_request_diagnostics_are_structured_and_secret_safe(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("WARNING", logger=broker_module.__name__)
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            aria_label="\u83b7\u53d6\u9a8c\u8bc1\u7801 buyer@example.com top-secret-token",
        )
        locators = _email_request_locators(control)
        locators[broker_module._EMAIL_OTP_INPUT_SELECTOR] = [
            FakeActionLocator([], action="unused_otp", text="739104", tag="input")
        ]
        page = FakeAuthPage(
            body_text=f"{_EMAIL_CHALLENGE_BODY} private-page-html",
            cookies=[{"name": "private", "value": "cookie-secret"}],
            selector_locators=locators,
        )
        page.url = (
            "https://passport.taobao.com/iv/buyer@example.com/739104"
            "?token=top-secret-token"
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        session.public_id = "top-secret-token"
        try:
            with pytest.raises(AuthBrowserEmailOtpError):
                await broker.request_email_verification_code_for_session(session)
        finally:
            await _stop_fake_runtime(task)

        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert '"event":"email_code_request_diagnostic"' in logs
        assert '"candidate_count":1' in logs
        assert '"tag":"button"' in logs
        assert '"visible":true' in logs
        assert '"enabled":true' in logs
        assert '"click_attempted":true' in logs
        assert '"post_click_state":"not_confirmed"' in logs
        assert '"final_reason_code":"email_code_click_not_confirmed"' in logs
        assert "auth_session_id" not in logs
        for secret in (
            "buyer@example.com",
            "739104",
            "top-secret-token",
            "cookie-secret",
            "private-page-html",
            str(tmp_path),
        ):
            assert secret not in logs

    asyncio.run(run())


def test_email_code_request_enforces_runtime_cooldown(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="request_code_clicked",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
            on_click=lambda: setattr(control, "enabled", False),
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators=_email_request_locators(control),
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            await broker.request_email_verification_code_for_session(session)
            with pytest.raises(AuthBrowserEmailOtpError) as repeated:
                await broker.request_email_verification_code_for_session(session)
            assert repeated.value.code == "email_code_cooldown_active"
            assert repeated.value.retry_after_seconds == 60
            assert actions == ["request_code_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_fills_iframe_confirms_and_enters_existing_reconciliation(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        actions: list[str] = []
        page = FakeAuthPage(body_text="public shell")

        def complete_challenge() -> None:
            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            frame.detached = True

        otp_input = _otp_input(actions)
        confirm = FakeActionLocator(
            actions,
            action="confirm_clicked",
            text="\u786e\u5b9a",
            on_click=complete_challenge,
        )
        frame = FakeAuthFrame(
            url="https://passport.taobao.com/iv/identity_verify.htm",
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm],
            },
        )
        page.frames = [frame]
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            assert actions == ["otp_filled", "confirm_clicked"]
            assert otp_input.fill_count == 1
            assert otp_input.filled_lengths == [6]
            assert status.status == "waiting"
            assert runtime.cold_verification_requested is True
            assert runtime.suppress_challenge_screenshots is False
            assert "screenshot" not in page.actions
            assert '"final_reason_code":"email_otp_submitted_confirmed"' in caplog.text
            assert '"selected_confirmation_strategy":"exact_normalized_label"' in caplog.text
            assert '"final_reason_code":"email_otp_post_submit_warm_authenticated"' in caplog.text
            assert "739104" not in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_stops_at_production_uc_verification_boundary(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_email_otp_connected.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        actions: list[str] = []
        warm_state = {"status": "email_verification_required"}
        release_poll = asyncio.Event()
        email_seen = asyncio.Event()
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def complete_challenge() -> None:
            warm_state["status"] = "connected"
            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            page.selector_locators.clear()
            release_poll.set()

        otp_input = _otp_input(actions)
        confirm = FakeActionLocator(
            actions,
            action="confirm_clicked",
            text="\u786e\u5b9a",
            on_click=complete_challenge,
        )
        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm],
        }
        cold_page = _buyer_workspace_page()
        contexts = iter((FakeAuthContext(page), FakeAuthContext(cold_page)))
        opened_profiles: list[Path] = []
        contexts_closed = 0

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                self.held = False

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            return lease

        @asynccontextmanager
        async def fake_context(profile_dir: Path, *, strict_close_result=None):
            nonlocal contexts_closed
            opened_profiles.append(profile_dir)
            try:
                yield next(contexts)
            finally:
                contexts_closed += 1
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        async def fake_detect(candidate, **_kwargs):
            if candidate is cold_page or warm_state["status"] == "connected":
                return AuthPageDetection(
                    status="connected",
                    current_url="https://work.1688.com/home",
                    qr_scanned=True,
                    phone_confirmation_pending=False,
                    reason="authenticated_navigation_found",
                )
            email_seen.set()
            return AuthPageDetection(
                status="email_verification_required",
                current_url="https://passport.taobao.com/iv/identity_verify.htm",
                qr_scanned=True,
                phone_confirmation_pending=False,
                reason="email_verification_required",
                security_challenge_detected=True,
                email_challenge_detected=True,
                challenge_evidence=("text_email_verification",),
                masked_email="b***r@example.com",
            )

        async def controlled_sleep(seconds: float) -> None:
            if seconds < 1:
                await release_poll.wait()

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "acquire_1688_browser_profile_lock", fake_acquire)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", fake_detect)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=controlled_sleep)

        try:
            await broker.start(consumed.session)
            await asyncio.wait_for(email_seen.wait(), timeout=1)
            submitted = await broker.submit_email_verification_code_for_session(
                consumed.session,
                "739104",
            )
            assert submitted.status in {"waiting", "connected"}
            await broker.wait_until_complete(consumed.session.id)
            final_status = await broker.get_runtime_state(consumed.session)
            expected_profile = (profile_root / "client_42").resolve(strict=False)
            assert final_status.status == "workspace_verification_pending"
            assert final_status.login_detection_reason == "production_uc_verification_required"
            assert opened_profiles == [expected_profile, expected_profile]
            assert contexts_closed == 2
            assert lease.held is False
            assert actions == ["otp_filled", "confirm_clicked"]
            assert page.body_text == "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            assert cold_page.actions == ["screenshot"]
            async with Session() as db_session:
                auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
                user_session = await get_user_1688_session(42, session=db_session)
            assert auth_record is not None
            assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert user_session is not None
            assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        finally:
            release_poll.set()
            await broker.shutdown()
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("delayed", [False, True], ids=["immediate", "delayed"])
def test_email_otp_post_submit_accepts_strong_warm_evidence_without_resubmission(
    monkeypatch,
    tmp_path: Path,
    delayed: bool,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"
        changed = False

        def authenticate() -> None:
            nonlocal changed
            changed = True
            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            page.selector_locators.clear()

        def submit() -> None:
            page.body_text = "intermediate shell"
            page.selector_locators.clear()
            if not delayed:
                authenticate()

        otp_input = _otp_input(actions)
        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=submit,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )

        async def delayed_authentication(seconds: float) -> None:
            if delayed and seconds > 0 and not changed:
                authenticate()
            await asyncio.sleep(0)

        broker._sleep = delayed_authentication
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            assert status.status == "waiting"
            assert status.post_otp_reason_code == "email_otp_post_submit_warm_authenticated"
            assert runtime.cold_verification_requested is True
            assert actions == ["otp_filled", "confirm_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize("placement", ["replacement", "other_tab"])
def test_email_otp_post_submit_reacquires_replaced_page_and_other_tab(
    monkeypatch,
    tmp_path: Path,
    caplog,
    placement: str,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        actions: list[str] = []
        frame = FakeAuthFrame(body_text=_EMAIL_CHALLENGE_BODY)
        page = FakeAuthPage(body_text="public shell", frames=[frame])
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"
        authenticated_page = FakeAuthPage(
            body_text="\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
        )
        authenticated_page.url = "https://work.1688.com/home"
        context = FakeAuthContext(page)
        otp_input = _otp_input(actions)
        confirm = FakeActionLocator(
            actions,
            action="confirm_clicked",
            text="\u786e\u5b9a",
        )
        frame.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm],
        }

        def replace_surface() -> None:
            frame.detached = True
            page.body_text = "old shell"
            context.pages = (
                [authenticated_page]
                if placement == "replacement"
                else [page, authenticated_page]
            )
            authenticated_page.context = context

        confirm.on_click = replace_surface
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        page.context = context
        context.pages = [page]
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            assert status.post_otp_reason_code == "email_otp_post_submit_warm_authenticated"
            assert runtime.page is authenticated_page
            assert runtime.cold_verification_requested is True
            assert '"final_reason_code":"email_otp_post_submit_frame_replaced"' in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "url", "expected_reason", "expected_status", "delayed"),
    [
        (
            "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55",
            "https://passport.taobao.com/phone_confirm",
            "email_otp_post_submit_phone_confirmation",
            "waiting_for_phone_confirm",
            False,
        ),
        (
            "\u4eba\u673a\u9a8c\u8bc1",
            "https://passport.taobao.com/captcha",
            "email_otp_post_submit_captcha",
            "security_verification_required",
            True,
        ),
        (
            "\u8bf7\u62d6\u52a8\u6ed1\u5757",
            "https://passport.taobao.com/nocaptcha",
            "email_otp_post_submit_slider",
            "security_verification_required",
            True,
        ),
        (
            "\u767b\u5f55\u5f02\u5e38",
            "https://login.taobao.com/member/login_unusual.htm",
            "email_otp_post_submit_unusual_login",
            "security_verification_required",
            False,
        ),
        (
            "\u8bf7\u9009\u62e9\u8d26\u53f7",
            "https://passport.taobao.com/account/select",
            "email_otp_post_submit_account_selection",
            "security_verification_required",
            False,
        ),
        (
            "\u540c\u610f\u5e76\u7ee7\u7eed",
            "https://passport.taobao.com/authorize",
            "email_otp_post_submit_consent",
            "security_verification_required",
            False,
        ),
        (
            "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1",
            "https://passport.taobao.com/security/verify",
            "email_otp_post_submit_unknown_state",
            "security_verification_required",
            False,
        ),
        (
            "\u5bc6\u7801\u767b\u5f55 \u626b\u7801\u767b\u5f55",
            "https://login.1688.com/member/signin.htm",
            "email_otp_post_submit_qr_returned",
            "waiting_for_scan",
            False,
        ),
        (
            "\u8bf7\u5148\u767b\u5f55",
            "https://login.1688.com/member/signin.htm",
            "email_otp_post_submit_login_page",
            "login_required",
            False,
        ),
    ],
)
def test_email_otp_post_submit_classifies_additional_verification_without_clicking(
    monkeypatch,
    tmp_path: Path,
    body_text: str,
    url: str,
    expected_reason: str,
    expected_status: str,
    delayed: bool,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"
        state_applied = False

        def apply_state() -> None:
            nonlocal state_applied
            state_applied = True
            page.body_text = body_text
            page.url = url
            page.selector_locators.clear()

        def submit() -> None:
            page.body_text = "intermediate shell"
            page.selector_locators.clear()
            if not delayed:
                apply_state()

        otp_input = _otp_input(actions)
        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=submit,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )

        async def reveal_delayed_challenge(seconds: float) -> None:
            if delayed and seconds > 0 and not state_applied:
                apply_state()
            await asyncio.sleep(0)

        broker._sleep = reveal_delayed_challenge
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            assert status.post_otp_reason_code == expected_reason
            assert status.status == expected_status
            assert runtime.cold_verification_requested is False
            assert actions == ["otp_filled", "confirm_clicked"]
            assert task.done() is False
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("placement", "label"),
    [
        ("page", "\u7ed1\u5b9a\u624b\u673a"),
        ("page", "\u3000\u7ed1 \u5b9a \u624b \u673a\u3000"),
        ("frame", "\u7ed1\u5b9a\u624b\u673a"),
    ],
    ids=["exact-production-label", "nfkc-whitespace", "valid-iframe"],
)
def test_phone_binding_classifier_requires_exact_structural_evidence(
    placement: str,
    label: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(
            actions,
            heading_text=label,
            control_text=label,
        )
        page = FakeAuthPage(body_text="\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3")
        if placement == "page":
            page.url = "https://account.1688.com/security/bind-mobile"
            page.selector_locators = locators
        else:
            page.url = "https://www.1688.com/"
            page.frames = [
                FakeAuthFrame(
                    url="https://passport.alibaba.com/security/bind-mobile",
                    body_text="\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3",
                    selector_locators=locators,
                )
            ]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_candidate_surface_count"] == 1
        assert diagnostics["phone_binding_detected_surface_count"] == 1
        assert diagnostics["phone_binding_surface_type"] == placement
        assert diagnostics["phone_binding_heading_count"] == 1
        assert diagnostics["phone_binding_control_count"] == 1
        assert diagnostics["phone_binding_control_tag"] == "button"
        assert diagnostics["phone_binding_control_visible"] is True
        assert diagnostics["phone_binding_control_enabled"] is True
        assert diagnostics["phone_binding_control_bounding_box_exists"] is True
        assert diagnostics["phone_binding_same_container"] is True
        assert diagnostics["phone_binding_account_header_hint_category"] == (
            "account_header_hint_present"
        )
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    (
        "case",
        "same_wrapper_object",
        "root_tag",
        "root_depth",
        "root_category",
        "form_key",
    ),
    [
        (
            "nested_outer_inner_containers",
            True,
            "section",
            5,
            "section",
            None,
        ),
        (
            "duplicate_roots_identical_nodes",
            False,
            "div",
            4,
            "generic_container",
            None,
        ),
        (
            "overlapping_root_containment",
            True,
            "form",
            3,
            "form",
            "binding-form",
        ),
    ],
    ids=[
        "nested-outer-inner",
        "duplicate-roots-identical-nodes",
        "overlapping-root-containment",
    ],
)
def test_phone_binding_page_and_main_frame_wrappers_canonicalize_one_document(
    case: str,
    same_wrapper_object: bool,
    root_tag: str,
    root_depth: int,
    root_category: str,
    form_key: str | None,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(
            actions,
            heading_form=form_key,
            control_form=form_key,
            candidate_root_tag=root_tag,
            candidate_root_dom_depth=root_depth,
            nearest_common_ancestor_category=root_category,
        )
        page = FakeAuthPage(
            body_text="\u5bc6\u7801\u767b\u5f55",
            selector_locators=locators,
        )
        page.url = "https://passport.taobao.com/security/bind-mobile"
        main_frame = FakeAuthFrame(
            url=page.url,
            body_text=page.body_text,
            selector_locators=locators,
        )
        listed_frame = main_frame
        if not same_wrapper_object:
            shared_impl = object()
            main_frame._impl_obj = shared_impl
            listed_frame = FakeAuthFrame(
                url=page.url,
                body_text=page.body_text,
                selector_locators=locators,
            )
            listed_frame._impl_obj = shared_impl
        page.main_frame = main_frame
        page.frames = [listed_frame]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert case in {
            "nested_outer_inner_containers",
            "duplicate_roots_identical_nodes",
            "overlapping_root_containment",
        }
        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_raw_surface_count"] == 2
        assert diagnostics["phone_binding_canonical_surface_count"] == 1
        assert diagnostics["phone_binding_deduplicated_surface_count"] == 1
        assert diagnostics["phone_binding_surface_canonicalization"] == (
            "page_main_frame_same_document"
        )
        assert diagnostics["phone_binding_candidate_surface_count"] == 1
        assert diagnostics["phone_binding_detected_surface_count"] == 1
        assert diagnostics["phone_binding_surface_identity_category"] == (
            "page_main_document"
        )
        assert diagnostics["phone_binding_candidate_root_tag"] == root_tag
        assert diagnostics["phone_binding_candidate_root_dom_depth"] == root_depth
        assert diagnostics["phone_binding_nearest_common_ancestor_category"] == (
            root_category
        )
        assert diagnostics["phone_binding_node_sets_overlap"] is True
        assert diagnostics["phone_binding_canonical_heading_count"] == 1
        assert diagnostics["phone_binding_canonical_control_count"] == 1
        assert diagnostics["phone_binding_same_form"] is bool(form_key)
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    (
        "root_tag",
        "control_tag",
        "control_type",
        "control_role",
        "control_href",
        "expected_target_category",
    ),
    [
        (
            "body",
            "a",
            None,
            None,
            "/security/bind-mobile",
            "taobao_security",
        ),
        ("html", "button", None, None, None, "none"),
        ("body", "input", "submit", None, None, "none"),
        ("body", "div", None, "button", None, "none"),
    ],
    ids=[
        "body-exact-link",
        "document-element-button",
        "body-input-submit",
        "body-role-button",
    ],
)
def test_phone_binding_classifier_accepts_unique_trusted_page_root_pair(
    root_tag: str,
    control_tag: str,
    control_type: str | None,
    control_role: str | None,
    control_href: str | None,
    expected_target_category: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text="\u7ed1\u5b9a\u624b\u673a",
            cookies=[{"name": "cookie2", "value": "weak-cookie-hint"}],
            selector_locators=_phone_binding_locators(
                actions,
                heading_text="\u7ed1\u5b9a\u624b\u673a",
                control_text="\u7ed1\u5b9a\u624b\u673a",
                heading_container="heading-wrapper",
                control_container="control-wrapper",
                heading_tag="h2",
                control_tag=control_tag,
                control_type=control_type,
                control_role=control_role,
                control_href=control_href,
                candidate_root_tag=root_tag,
                candidate_root_dom_depth=1 if root_tag == "body" else 0,
                nearest_common_ancestor_category="document_root",
            ),
        )
        page.url = "https://passport.taobao.com/security/bind-mobile"

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_candidate_surface_count"] == 1
        assert diagnostics["phone_binding_detected_surface_count"] == 1
        assert diagnostics["phone_binding_canonical_surface_count"] == 1
        assert diagnostics["phone_binding_heading_count"] == 1
        assert diagnostics["phone_binding_control_count"] == 1
        assert diagnostics["phone_binding_same_container"] is False
        assert diagnostics["phone_binding_nearest_common_ancestor_category"] == (
            "document_root"
        )
        assert diagnostics["phone_binding_node_sets_overlap"] is True
        assert diagnostics["phone_binding_form_conflict"] is False
        assert diagnostics["phone_binding_control_actionable"] is True
        assert diagnostics["phone_binding_control_target_category"] == (
            expected_target_category
        )
        assert diagnostics["phone_binding_competing_challenge_count"] == 0
        assert diagnostics["phone_binding_selected_detection_strategy"] == (
            "unique_trusted_page_root_pair"
        )
        assert diagnostics["phone_binding_page_root_rejection_categories"] == ()
        assert actions == []

    asyncio.run(run())


def test_phone_binding_unique_page_root_pair_uses_canonical_page_main_frame_document() -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(
            actions,
            heading_container="heading-wrapper",
            control_container="control-wrapper",
            heading_tag="h2",
            control_tag="a",
            control_href="/security/bind-mobile",
            candidate_root_tag="body",
            candidate_root_dom_depth=1,
            nearest_common_ancestor_category="document_root",
        )
        page = FakeAuthPage(
            body_text="\u7ed1\u5b9a\u624b\u673a",
            selector_locators=locators,
        )
        page.url = "https://passport.taobao.com/security/bind-mobile"
        main_frame = FakeAuthFrame(
            url=page.url,
            body_text=page.body_text,
            selector_locators=locators,
        )
        page.main_frame = main_frame
        page.frames = [main_frame]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_raw_surface_count"] == 2
        assert diagnostics["phone_binding_canonical_surface_count"] == 1
        assert diagnostics["phone_binding_deduplicated_surface_count"] == 1
        assert diagnostics["phone_binding_surface_canonicalization"] == (
            "page_main_frame_same_document"
        )
        assert diagnostics["phone_binding_surface_identity_category"] == (
            "page_main_document"
        )
        assert diagnostics["phone_binding_selected_detection_strategy"] == (
            "unique_trusted_page_root_pair"
        )
        assert actions == []

    asyncio.run(run())


def test_phone_binding_unique_page_root_pair_ignores_unrelated_generic_control() -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(
            actions,
            heading_container="heading-wrapper",
            control_container="control-wrapper",
            heading_tag="h2",
            control_tag="a",
            candidate_root_tag="body",
            candidate_root_dom_depth=1,
            nearest_common_ancestor_category="document_root",
        )
        locators[broker_module._PHONE_BINDING_CONTROL_SELECTOR].append(
            FakeActionLocator(
                actions,
                action="unrelated_clicked",
                text="\u7ee7\u7eed",
                tag="button",
            )
        )
        page = FakeAuthPage(
            body_text="\u7ed1\u5b9a\u624b\u673a \u7ee7\u7eed",
            selector_locators=locators,
        )
        page.url = "https://passport.taobao.com/security/bind-mobile"

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_control_count"] == 1
        assert diagnostics["phone_binding_selected_detection_strategy"] == (
            "unique_trusted_page_root_pair"
        )
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("case", "expected_rejection"),
    [
        ("two_headings", "multiple_heading_candidates"),
        ("two_controls", "multiple_control_candidates"),
        ("untrusted_url", "untrusted_url"),
        ("untrusted_control_target", "untrusted_control_target"),
        ("non_actionable_control", "control_not_actionable"),
        ("hidden_control", "control_not_visible"),
        ("disabled_control", "control_disabled"),
        ("unbounded_control", "control_not_bounded"),
        ("form_conflict", "form_conflict"),
        ("extra_child_frame", "cross_frame"),
    ],
)
def test_phone_binding_unique_page_root_pair_rejects_non_singleton_or_unsafe_evidence(
    case: str,
    expected_rejection: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(
            actions,
            heading_container="heading-wrapper",
            control_container="control-wrapper",
            heading_tag="h2",
            control_tag="div" if case == "non_actionable_control" else "a",
            control_href=(
                "https://example.com/security/bind-mobile"
                if case == "untrusted_control_target"
                else "/security/bind-mobile"
            ),
            control_visible=case != "hidden_control",
            control_enabled=case != "disabled_control",
            control_bounding_box_exists=case != "unbounded_control",
            heading_form="heading-form" if case == "form_conflict" else None,
            control_form="control-form" if case == "form_conflict" else None,
            candidate_root_tag="body",
            candidate_root_dom_depth=1,
            nearest_common_ancestor_category="document_root",
        )
        if case == "two_headings":
            locators[broker_module._PHONE_BINDING_HEADING_SELECTOR].append(
                FakeActionLocator(
                    actions,
                    action="unused_second_heading",
                    text="\u7ed1\u5b9a\u624b\u673a",
                    tag="h3",
                )
            )
        if case == "two_controls":
            locators[broker_module._PHONE_BINDING_CONTROL_SELECTOR].append(
                FakeActionLocator(
                    actions,
                    action="unused_second_control",
                    text="\u7ed1\u5b9a\u624b\u673a",
                    tag="button",
                )
            )
        page = FakeAuthPage(
            body_text="\u7ed1\u5b9a\u624b\u673a",
            selector_locators=locators,
        )
        page.url = (
            "https://example.com/security/bind-mobile"
            if case == "untrusted_url"
            else "https://passport.taobao.com/security/bind-mobile"
        )
        if case == "extra_child_frame":
            page.frames = [FakeAuthFrame(url="https://example.com/empty")]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding_ambiguous"
        assert reason == "email_otp_post_submit_phone_binding_ambiguous"
        assert diagnostics["phone_binding_detected_surface_count"] == 0
        assert diagnostics["phone_binding_selected_detection_strategy"] == "none"
        assert expected_rejection in diagnostics[
            "phone_binding_page_root_rejection_categories"
        ]
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("challenge_body", "expected_category", "expected_reason"),
    [
        (
            "\u8bf7\u62d6\u52a8\u6ed1\u5757",
            "slider",
            "email_otp_post_submit_slider",
        ),
        (
            "\u4eba\u673a\u9a8c\u8bc1",
            "captcha",
            "email_otp_post_submit_captcha",
        ),
        (
            _EMAIL_CHALLENGE_BODY,
            "email_otp",
            "email_otp_post_submit_unknown_state",
        ),
        (
            "\u77ed\u4fe1\u9a8c\u8bc1\u7801",
            "sms_verification",
            "email_otp_post_submit_unknown_state",
        ),
        (
            "\u626b\u7801\u767b\u5f55",
            "qr_login",
            "email_otp_post_submit_qr_returned",
        ),
    ],
    ids=["slider", "captcha", "email-otp", "sms", "qr-login"],
)
def test_phone_binding_unique_page_root_pair_yields_to_competing_security_challenge(
    challenge_body: str,
    expected_category: str,
    expected_reason: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=f"\u7ed1\u5b9a\u624b\u673a {challenge_body}",
            selector_locators=_phone_binding_locators(
                actions,
                heading_container="heading-wrapper",
                control_container="control-wrapper",
                heading_tag="h2",
                control_tag="a",
                candidate_root_tag="body",
                candidate_root_dom_depth=1,
                nearest_common_ancestor_category="document_root",
            ),
        )
        page.url = "https://passport.taobao.com/security/bind-mobile"

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == expected_category
        assert reason == expected_reason
        assert diagnostics["phone_binding_detected_surface_count"] == 0
        assert diagnostics["phone_binding_selected_detection_strategy"] == "none"
        assert diagnostics["phone_binding_competing_challenge_count"] == 1
        assert diagnostics["phone_binding_competing_challenge_category"] == (
            expected_category
        )
        assert "competing_security_challenge" in diagnostics[
            "phone_binding_page_root_rejection_categories"
        ]
        assert actions == []

    asyncio.run(run())


def test_phone_binding_main_frame_wrapper_is_not_collapsed_across_url_categories() -> None:
    async def run() -> None:
        actions: list[str] = []
        locators = _phone_binding_locators(actions)
        page = FakeAuthPage(selector_locators=locators)
        page.url = "https://passport.taobao.com/security/bind-mobile"
        main_frame = FakeAuthFrame(
            url="https://passport.alibaba.com/security/bind-mobile",
            selector_locators=locators,
        )
        page.main_frame = main_frame
        page.frames = [main_frame]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category == "phone_binding_ambiguous"
        assert reason == "email_otp_post_submit_phone_binding_ambiguous"
        assert diagnostics["phone_binding_raw_surface_count"] == 2
        assert diagnostics["phone_binding_canonical_surface_count"] == 2
        assert diagnostics["phone_binding_deduplicated_surface_count"] == 0
        assert diagnostics["phone_binding_candidate_surface_count"] == 2
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("variant", "control"),
    [
        (
            "nested-span",
            {
                "text": "\u7ed1\u5b9a\u624b\u673a",
                "tag": "button",
                "descendant_text": "\u7ed1\u5b9a\u624b\u673a",
            },
        ),
        (
            "input-submit-value",
            {
                "text": "",
                "value": "\u7ed1\u5b9a\u624b\u673a",
                "tag": "input",
                "input_type": "submit",
            },
        ),
        (
            "role-button",
            {
                "text": "\u7ed1\u5b9a\u624b\u673a",
                "tag": "div",
                "role": "button",
            },
        ),
    ],
    ids=["nested-span", "input-submit-value", "role-button"],
)
def test_phone_binding_classifier_accepts_supported_exact_control_shapes(
    variant: str,
    control: dict[str, object],
) -> None:
    async def run() -> None:
        actions: list[str] = []
        heading = FakeActionLocator(
            actions,
            action="unused_heading",
            text="\u7ed1\u5b9a\u624b\u673a",
            tag="h2",
            container_key="phone-binding",
        )
        primary_control = FakeActionLocator(
            actions,
            action="bind_phone_clicked",
            container_key="phone-binding",
            **control,
        )
        frame = FakeAuthFrame(
            url="https://passport.alibaba.com/security/bind-mobile",
            selector_locators={
                broker_module._PHONE_BINDING_HEADING_SELECTOR: [heading],
                broker_module._PHONE_BINDING_CONTROL_SELECTOR: [primary_control],
            },
        )
        page = FakeAuthPage(frames=[frame])
        page.url = "https://www.1688.com/"

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert variant in {"nested-span", "input-submit-value", "role-button"}
        assert category == "phone_binding"
        assert reason == "email_otp_post_submit_phone_binding_required"
        assert diagnostics["phone_binding_control_tag"] == str(control["tag"])
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "generic_phone",
        "generic_orange_button",
        "binding_paragraph_unrelated_button",
        "account_hint_without_binding",
        "untrusted_url",
        "different_frames",
        "different_containers",
        "different_forms",
        "hidden_control",
        "disabled_control",
        "two_disjoint_sections",
        "two_actionable_controls",
        "multiple_surfaces",
    ],
)
def test_phone_binding_classifier_rejects_weak_or_ambiguous_evidence(case: str) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage()
        page.url = "https://account.1688.com/security/bind-mobile"
        if case == "generic_phone":
            page.body_text = "\u624b\u673a"
            page.selector_locators = _phone_binding_locators(
                actions,
                heading_text="\u624b\u673a",
                control_text="\u7ee7\u7eed",
            )
        elif case == "generic_orange_button":
            page.selector_locators = _phone_binding_locators(
                actions,
                control_text="\u7ee7\u7eed",
            )
        elif case == "binding_paragraph_unrelated_button":
            page.body_text = "\u7ed1\u5b9a"
            page.selector_locators = _phone_binding_locators(
                actions,
                heading_text="\u5b89\u5168\u9a8c\u8bc1",
                control_text="\u7ee7\u7eed",
            )
        elif case == "account_hint_without_binding":
            page.body_text = "\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3"
            page.selector_locators = {}
        elif case == "untrusted_url":
            page.url = "https://example.com/security/bind-mobile"
            page.selector_locators = _phone_binding_locators(actions)
        elif case == "different_frames":
            page.selector_locators = {}
            page.frames = [
                FakeAuthFrame(
                    url="https://account.1688.com/security/bind-mobile",
                    selector_locators={
                        broker_module._PHONE_BINDING_HEADING_SELECTOR: [
                            _phone_binding_locators(actions)[
                                broker_module._PHONE_BINDING_HEADING_SELECTOR
                            ][0]
                        ]
                    },
                ),
                FakeAuthFrame(
                    url="https://account.1688.com/security/bind-mobile",
                    selector_locators={
                        broker_module._PHONE_BINDING_CONTROL_SELECTOR: [
                            _phone_binding_locators(actions)[
                                broker_module._PHONE_BINDING_CONTROL_SELECTOR
                            ][0]
                        ]
                    },
                ),
            ]
        elif case == "different_containers":
            page.selector_locators = _phone_binding_locators(
                actions,
                heading_container="heading-card",
                control_container="control-card",
            )
        elif case == "different_forms":
            page.selector_locators = _phone_binding_locators(
                actions,
                heading_form="heading-form",
                control_form="control-form",
            )
        elif case == "hidden_control":
            page.selector_locators = _phone_binding_locators(
                actions,
                control_visible=False,
            )
        elif case == "disabled_control":
            page.selector_locators = _phone_binding_locators(
                actions,
                control_enabled=False,
            )
        elif case in {"two_disjoint_sections", "two_actionable_controls"}:
            if case == "two_actionable_controls":
                page.body_text = "\u5bc6\u7801\u767b\u5f55"
            first = _phone_binding_locators(actions)
            second = _phone_binding_locators(
                actions,
                heading_container="second-section",
                control_container="second-section",
            )
            headings = list(
                first[broker_module._PHONE_BINDING_HEADING_SELECTOR]
            )
            if case == "two_disjoint_sections":
                headings.extend(
                    second[broker_module._PHONE_BINDING_HEADING_SELECTOR]
                )
            page.selector_locators = {
                broker_module._PHONE_BINDING_HEADING_SELECTOR: headings,
                broker_module._PHONE_BINDING_CONTROL_SELECTOR: [
                    *first[broker_module._PHONE_BINDING_CONTROL_SELECTOR],
                    *second[broker_module._PHONE_BINDING_CONTROL_SELECTOR],
                ],
            }
        else:
            page.selector_locators = _phone_binding_locators(actions)
            page.frames = [
                FakeAuthFrame(
                    url="https://passport.alibaba.com/security/bind-mobile",
                    selector_locators=_phone_binding_locators(actions),
                )
            ]

        category, reason, diagnostics = await _classify_post_otp_test_page(page)

        assert category != "phone_binding"
        assert reason != "email_otp_post_submit_phone_binding_required"
        if diagnostics["phone_binding_candidate_surface_count"]:
            assert category == "phone_binding_ambiguous"
            assert reason == "email_otp_post_submit_phone_binding_ambiguous"
        assert diagnostics["phone_binding_detected_surface_count"] != 1 or (
            diagnostics["phone_binding_candidate_surface_count"] != 1
        )
        assert actions == []

    asyncio.run(run())


def test_email_otp_post_submit_retains_phone_binding_without_clicking_or_cold_shutdown(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"

        def show_phone_binding() -> None:
            page.body_text = (
                "\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3 "
                "\u7ed1\u5b9a\u624b\u673a"
            )
            page.url = "https://account.1688.com/security/bind-mobile"
            page.selector_locators = _phone_binding_locators(
                actions,
                heading_container="heading-wrapper",
                control_container="control-wrapper",
                heading_tag="h2",
                control_tag="a",
                control_href=(
                    "https://passport.taobao.com/security/bind-mobile"
                    "?account=secret-account-id"
                ),
                candidate_root_tag="body",
                candidate_root_dom_depth=1,
                nearest_common_ancestor_category="document_root",
            )
            main_frame = FakeAuthFrame(
                url=page.url,
                body_text=page.body_text,
                selector_locators=page.selector_locators,
            )
            page.main_frame = main_frame
            page.frames = [main_frame]

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=show_phone_binding,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        try:
            status = await broker.submit_email_verification_code_for_session(
                session,
                "739104",
            )

            assert status.status == "phone_binding_required"
            assert status.post_otp_reason_code == (
                "email_otp_post_submit_phone_binding_required"
            )
            assert status.last_error == "email_otp_post_submit_phone_binding_required"
            assert session.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert session.completed_at is None
            assert runtime.cold_verification_requested is False
            assert runtime.task is task and not task.done()
            assert runtime.page is page
            assert runtime.stopping is False
            assert actions == ["otp_filled", "confirm_clicked"]
            assert "bind_phone_clicked" not in actions
            assert '"recognized_challenge_category":"phone_binding"' in caplog.text
            assert '"phone_binding_surface_type":"page"' in caplog.text
            assert '"phone_binding_deduplicated_surface_count":1' in caplog.text
            assert '"phone_binding_control_tag":"a"' in caplog.text
            assert '"phone_binding_same_container":false' in caplog.text
            assert (
                '"phone_binding_selected_detection_strategy":'
                '"unique_trusted_page_root_pair"'
                in caplog.text
            )
            assert (
                '"phone_binding_control_target_category":"taobao_security"'
                in caplog.text
            )
            assert (
                '"final_reason_code":"email_otp_post_submit_phone_binding_required"'
                in caplog.text
            )
            assert "\u7ed1\u5b9a\u624b\u673a" not in caplog.text
            assert "secret-account-id" not in caplog.text
            assert "739104" not in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_post_submit_retains_ambiguous_phone_binding_without_actions_or_shutdown(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"

        def show_ambiguous_phone_binding() -> None:
            first = _phone_binding_locators(actions)
            second = _phone_binding_locators(
                actions,
                heading_container="second-section",
                control_container="second-section",
            )
            page.body_text = "\u5bc6\u7801\u767b\u5f55"
            page.url = "https://account.1688.com/security/bind-mobile"
            page.selector_locators = {
                broker_module._PHONE_BINDING_HEADING_SELECTOR: first[
                    broker_module._PHONE_BINDING_HEADING_SELECTOR
                ],
                broker_module._PHONE_BINDING_CONTROL_SELECTOR: [
                    *first[broker_module._PHONE_BINDING_CONTROL_SELECTOR],
                    *second[broker_module._PHONE_BINDING_CONTROL_SELECTOR],
                ],
            }

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=show_ambiguous_phone_binding,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        try:
            status = await broker.submit_email_verification_code_for_session(
                session,
                "739104",
            )

            assert status.status == "security_verification_required"
            assert status.post_otp_reason_code == (
                "email_otp_post_submit_phone_binding_ambiguous"
            )
            assert status.last_error == (
                "email_otp_post_submit_phone_binding_ambiguous"
            )
            assert session.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert session.completed_at is None
            assert runtime.cold_verification_requested is False
            assert runtime.task is task and not task.done()
            assert runtime.page is page
            assert runtime.stopping is False
            assert actions == ["otp_filled", "confirm_clicked"]
            assert "bind_phone_clicked" not in actions
            assert '"recognized_challenge_category":"phone_binding_ambiguous"' in caplog.text
            assert (
                '"final_reason_code":"email_otp_post_submit_phone_binding_ambiguous"'
                in caplog.text
            )
            assert "739104" not in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_safe_auth_events_reach_configured_uvicorn_logger_without_global_info_change() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    uvicorn_parent = logging.getLogger("uvicorn.error")
    root_level = logging.getLogger().level
    uvicorn_parent.addHandler(handler)
    try:
        broker_module._log_auth_event(
            "email_otp_post_submit_reconciliation",
            final_reason_code="email_otp_post_submit_phone_binding_required",
            recognized_challenge_category="phone_binding",
            url_category="alibaba_account_security",
            page_title_category="phone_binding",
            pages_count=1,
            frames_count=1,
            selected_confirmation_strategy="exact_normalized_label",
            elapsed_reconciliation_seconds=0.5,
            warm_evidence_category="unconfirmed_hint",
            otp="739104",
            email="buyer@example.com",
            token="top-secret-token",
            cookies="private-cookie",
            phone_number="+123456789",
            html="<private>",
            account_name="private-account",
            profile_path="C:/private/profile",
        )
    finally:
        uvicorn_parent.removeHandler(handler)

    logged = stream.getvalue()
    assert broker_module._auth_event_logger.name == "uvicorn.error.auth_1688"
    assert broker_module._auth_event_logger.level == logging.INFO
    assert broker_module._auth_event_logger.propagate is True
    assert logging.getLogger().level == root_level
    assert logged.count("user_1688_auth_event") == 1
    assert '"final_reason_code":"email_otp_post_submit_phone_binding_required"' in logged
    assert '"recognized_challenge_category":"phone_binding"' in logged
    assert '"url_category":"alibaba_account_security"' in logged
    assert '"page_title_category":"phone_binding"' in logged
    assert '"pages_count":1' in logged
    assert '"frames_count":1' in logged
    assert '"selected_confirmation_strategy":"exact_normalized_label"' in logged
    assert '"elapsed_reconciliation_seconds":0.5' in logged
    assert '"warm_evidence_category":"unconfirmed_hint"' in logged
    for secret in (
        "739104",
        "buyer@example.com",
        "top-secret-token",
        "private-cookie",
        "+123456789",
        "<private>",
        "private-account",
        "C:/private/profile",
    ):
        assert secret not in logged


def test_phone_binding_polling_preserves_specific_state_and_manual_check_reenters_warm_flow(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text="\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3 \u7ed1\u5b9a\u624b\u673a",
            selector_locators=_phone_binding_locators(actions),
        )
        page.url = "https://account.1688.com/security/bind-mobile"
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        runtime.status = "phone_binding_required"
        runtime.error = "email_otp_post_submit_phone_binding_required"
        runtime.post_otp_reason_code = "email_otp_post_submit_phone_binding_required"
        runtime.email_challenge_detected = False
        try:
            retained = await broker.check_login_for_session(session)
            assert retained.status == "phone_binding_required"
            assert retained.post_otp_reason_code == (
                "email_otp_post_submit_phone_binding_required"
            )
            assert retained.last_error == "email_otp_post_submit_phone_binding_required"
            assert runtime.task is task and not task.done()
            assert runtime.page is page
            assert runtime.cold_verification_requested is False
            assert actions == []

            page.body_text = "\u4eba\u673a\u9a8c\u8bc1"
            page.url = "https://passport.taobao.com/security/captcha"
            page.selector_locators.clear()
            additional_challenge = await broker.check_login_for_session(session)

            assert additional_challenge.status == "security_verification_required"
            assert additional_challenge.post_otp_reason_code == (
                "email_otp_post_submit_captcha"
            )
            assert runtime.cold_verification_requested is False
            assert runtime.task is task and not task.done()
            assert runtime.page is page
            assert actions == []

            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            page.selector_locators.clear()
            completed_manual_check = await broker.check_login_for_session(session)

            assert completed_manual_check.status == "waiting"
            assert completed_manual_check.post_otp_reason_code == (
                "email_otp_post_submit_warm_authenticated"
            )
            assert runtime.cold_verification_requested is True
            assert runtime.task is task and not task.done()
            assert runtime.page is page
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize("mismatch", ["owner", "profile"])
def test_phone_binding_manual_check_rejects_owner_or_profile_mismatch_before_inspection(
    monkeypatch,
    tmp_path: Path,
    mismatch: str,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3 \u7ed1\u5b9a\u624b\u673a",
            selector_locators=_phone_binding_locators([]),
        )
        page.url = "https://account.1688.com/security/bind-mobile"
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        runtime.status = "phone_binding_required"
        if mismatch == "owner":
            session.telegram_user_id += 1
        else:
            session.profile_dir = str(tmp_path / "wrong-profile")

        async def forbidden_inspection(*_args, **_kwargs):
            raise AssertionError("mismatched manual check must not inspect the page")

        monkeypatch.setattr(broker_module, "_inspect_auth_context_pages", forbidden_inspection)
        try:
            status = await broker.check_login_for_session(session)
            assert status.status == "stale_runtime"
            assert status.last_error == "auth_session_no_longer_active"
            assert runtime.cold_verification_requested is False
            assert runtime.page is page
            assert runtime.task is task and not task.done()
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_phone_binding_manual_check_rejects_noncurrent_session_before_inspection(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="\u6d88\u606f\u4e2d\u5fc3 \u4e70\u5bb6\u4e2d\u5fc3 \u7ed1\u5b9a\u624b\u673a",
            selector_locators=_phone_binding_locators([]),
        )
        page.url = "https://account.1688.com/security/bind-mobile"
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        runtime.status = "phone_binding_required"
        guard_calls: list[tuple[object, object, object]] = []

        async def not_current(subject, transition, _now, **kwargs):
            guard_calls.append((subject, transition, kwargs))
            return None

        async def forbidden_inspection(*_args, **_kwargs):
            raise AssertionError("noncurrent manual check must not inspect the page")

        monkeypatch.setattr(broker, "_guarded_transition", not_current)
        monkeypatch.setattr(broker_module, "_inspect_auth_context_pages", forbidden_inspection)
        try:
            status = await broker.check_login_for_session(session)
            assert status.status == "stale_runtime"
            assert status.last_error == "auth_session_no_longer_active"
            assert runtime.cold_verification_requested is False
            assert runtime.page is page
            assert runtime.task is task and not task.done()
            assert len(guard_calls) == 1
            assert guard_calls[0][0] is runtime
            assert guard_calls[0][1] is None
            assert guard_calls[0][2]["runtime_owned"] is True
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_phone_binding_reason_is_persisted_and_restored_from_waiting_db_session(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage()
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        transition_fields: dict[str, object] = {}

        async def capture_transition(subject, transition, *_args, **kwargs):
            if transition is None:
                return subject
            transition_fields.update(kwargs)
            return SimpleNamespace(applied=True, session=session)

        monkeypatch.setattr(broker, "_guarded_transition", capture_transition)
        try:
            retained = await broker._retain_email_otp_post_submit_reason(
                runtime,
                "email_otp_post_submit_phone_binding_required",
                status="phone_binding_required",
            )

            assert retained is True
            assert transition_fields["last_error"] == (
                "email_otp_post_submit_phone_binding_required"
            )
            assert session.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert session.completed_at is None
            assert runtime.status == "phone_binding_required"
            assert runtime.error == "email_otp_post_submit_phone_binding_required"
            db_view = SimpleNamespace(
                status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
                last_error="email_otp_post_submit_phone_binding_required",
            )
            assert broker_module._status_from_db_session(db_view) == (
                "phone_binding_required"
            )
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_ambiguous_phone_binding_reason_is_persisted_and_restored_safely(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage()
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
        )
        transition_fields: dict[str, object] = {}

        async def capture_transition(subject, transition, *_args, **kwargs):
            if transition is None:
                return subject
            transition_fields.update(kwargs)
            return SimpleNamespace(applied=True, session=session)

        monkeypatch.setattr(broker, "_guarded_transition", capture_transition)
        try:
            retained = await broker._retain_email_otp_post_submit_reason(
                runtime,
                "email_otp_post_submit_phone_binding_ambiguous",
                status="security_verification_required",
            )

            assert retained is True
            assert transition_fields["last_error"] == (
                "email_otp_post_submit_phone_binding_ambiguous"
            )
            assert session.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert session.completed_at is None
            assert runtime.status == "security_verification_required"
            assert runtime.error == "email_otp_post_submit_phone_binding_ambiguous"
            assert runtime.cold_verification_requested is False
            db_view = SimpleNamespace(
                status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
                last_error="email_otp_post_submit_phone_binding_ambiguous",
            )
            assert broker_module._status_from_db_session(db_view) == (
                "security_verification_required"
            )
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_post_submit_unknown_state_times_out_and_polling_preserves_reason(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)
        page.url = "https://passport.taobao.com/iv/identity_verify.htm"

        def submit() -> None:
            page.body_text = "private-page-html buyer@example.com token=top-secret 739104"
            page.url = "https://passport.taobao.com/intermediate?account=private"
            page.selector_locators.clear()

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=submit,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        reconciliation_delays: list[float] = []

        async def record_reconciliation_delay(seconds: float) -> None:
            reconciliation_delays.append(seconds)
            await asyncio.sleep(0)

        broker._sleep = record_reconciliation_delay
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            assert status.status == "waiting"
            assert status.post_otp_reason_code == "email_otp_post_submit_timeout"
            assert status.last_error == "email_otp_post_submit_timeout"
            assert runtime.cold_verification_requested is False
            assert broker_module._EMAIL_OTP_POST_SUBMIT_DELAYS_SECONDS == (
                0.0,
                0.5,
                1.0,
                2.0,
                3.0,
                4.0,
                4.0,
            )
            assert reconciliation_delays == [0.5, 1.0, 2.0, 3.0, 4.0, 4.0]
            assert sum(reconciliation_delays) == 14.5
            assert '"final_reason_code":"email_otp_post_submit_unknown_state"' in caplog.text
            assert '"final_reason_code":"email_otp_post_submit_timeout"' in caplog.text
            await broker._apply_page_detection(
                runtime,
                detection=AuthPageDetection(
                    status="login_required",
                    current_url="https://passport.taobao.com/intermediate",
                    qr_scanned=False,
                    phone_confirmation_pending=False,
                    reason="authenticated_state_not_found",
                ),
                screenshot_png=None,
                qr_expired=False,
                pages_count=1,
            )
            polled = await broker.get_runtime_state(session)
            assert polled.post_otp_reason_code == "email_otp_post_submit_timeout"
            await broker._apply_page_detection(
                runtime,
                detection=AuthPageDetection(
                    status="connected",
                    current_url="https://work.1688.com/home",
                    qr_scanned=False,
                    phone_confirmation_pending=False,
                    reason="authenticated_navigation_found",
                ),
                screenshot_png=None,
                qr_expired=False,
                pages_count=1,
            )
            delayed_authenticated = await broker.get_runtime_state(session)
            assert delayed_authenticated.post_otp_reason_code == (
                "email_otp_post_submit_warm_authenticated"
            )
            assert runtime.cold_verification_requested is True
            for secret in (
                "739104",
                "buyer@example.com",
                "top-secret",
                "private-page-html",
                "account=private",
                str(runtime.profile_dir),
            ):
                assert secret not in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_post_submit_timeout_persists_safe_last_error(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "post_otp_timeout.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def submit() -> None:
            page.body_text = "intermediate shell"
            page.selector_locators.clear()

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=submit,
                )
            ],
        }
        FakeAuthContext(page)
        blocker = asyncio.Event()
        task = asyncio.create_task(blocker.wait())
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=consumed.session.id,
            telegram_user_id=42,
            profile_dir=(profile_root / "client_42").resolve(strict=False),
            expires_at=(
                consumed.session.expires_at.replace(tzinfo=timezone.utc)
                if consumed.session.expires_at.tzinfo is None
                else consumed.session.expires_at
            ),
            status="email_verification_required",
            task=task,
            page=page,
            qr_scanned=True,
            qr_scanned_seen=True,
        )
        broker._runtimes[consumed.session.id] = runtime
        monkeypatch.setattr(broker_module, "_profile_process_ids", lambda _user_id: asyncio.sleep(0, result=()))
        try:
            status = await broker.submit_email_verification_code_for_session(
                consumed.session,
                "739104",
            )
            assert status.post_otp_reason_code == "email_otp_post_submit_timeout"
            async with Session() as db_session:
                record = await db_session.get(User1688AuthSession, consumed.session.id)
            assert record is not None
            assert record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert record.completed_at is None
            assert record.last_error == "email_otp_post_submit_timeout"
        finally:
            await _stop_fake_runtime(task)
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure_kind",
    ["expired", "superseded", "runtime_mismatch", "profile_mismatch"],
)
def test_email_otp_post_submit_revalidates_session_runtime_and_profile_each_iteration(
    monkeypatch,
    tmp_path: Path,
    failure_kind: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def submit() -> None:
            page.body_text = "intermediate shell"
            page.selector_locators.clear()

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=submit,
                )
            ],
        }
        now = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
        clock_value = {"now": now}
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch,
            tmp_path,
            page,
            clock=lambda: clock_value["now"],
        )
        invalidated = False

        async def invalidate(seconds: float) -> None:
            nonlocal invalidated
            if seconds > 0 and not invalidated:
                invalidated = True
                if failure_kind == "expired":
                    clock_value["now"] = runtime.expires_at + timedelta(seconds=1)
                elif failure_kind == "runtime_mismatch":
                    broker._runtimes[session.id] = broker_module._AuthBrowserRuntime(
                        auth_session_id=session.id,
                        telegram_user_id=session.telegram_user_id,
                        profile_dir=runtime.profile_dir,
                        expires_at=runtime.expires_at,
                    )
                elif failure_kind == "profile_mismatch":
                    runtime.profile_dir = tmp_path / "browser_profiles_commercial" / "client_99"
            await asyncio.sleep(0)

        async def guarded(subject, transition, *_args, **_kwargs):
            if failure_kind == "superseded" and invalidated:
                return None
            if transition is None:
                return subject
            return SimpleNamespace(applied=True, session=session)

        broker._sleep = invalidate
        monkeypatch.setattr(broker, "_guarded_transition", guarded)
        try:
            status = await broker.submit_email_verification_code_for_session(session, "739104")
            expected = (
                "email_otp_post_submit_session_not_current"
                if failure_kind in {"expired", "superseded"}
                else "email_otp_post_submit_runtime_mismatch"
            )
            assert status.status == "stale_runtime"
            assert status.post_otp_reason_code == expected
            assert runtime.cold_verification_requested is False
        finally:
            broker._runtimes[session.id] = runtime
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_public_status_distinguishes_checking_challenge_completed_and_not_confirmed() -> None:
    states = {
        "checking": AuthBrowserStatusView(
            1,
            "waiting",
            False,
            post_otp_reason_code="email_otp_post_submit_waiting",
        ),
        "challenge": AuthBrowserStatusView(
            1,
            "security_verification_required",
            False,
            post_otp_reason_code="email_otp_post_submit_captcha",
        ),
        "phone_binding": AuthBrowserStatusView(
            1,
            "phone_binding_required",
            False,
            post_otp_reason_code="email_otp_post_submit_phone_binding_required",
        ),
        "phone_binding_ambiguous": AuthBrowserStatusView(
            1,
            "security_verification_required",
            False,
            post_otp_reason_code="email_otp_post_submit_phone_binding_ambiguous",
        ),
        "completed": AuthBrowserStatusView(1, "connected", False),
        "not_confirmed": AuthBrowserStatusView(
            1,
            "waiting",
            False,
            post_otp_reason_code="email_otp_post_submit_timeout",
        ),
    }
    payloads = {name: auth_1688_route._status_payload(state) for name, state in states.items()}

    assert "still being checked" in payloads["checking"]["message"]
    assert "CAPTCHA" in payloads["challenge"]["message"]
    assert payloads["phone_binding"]["status"] == "phone_binding_required"
    assert payloads["phone_binding"]["post_otp_reason_code"] == (
        "email_otp_post_submit_phone_binding_required"
    )
    assert payloads["phone_binding"]["message"] == (
        "Alibaba requires you to bind a mobile phone before login can finish. "
        "Complete this manually in the open browser, then click Check login now."
    )
    assert payloads["phone_binding_ambiguous"]["status"] == (
        "security_verification_required"
    )
    assert payloads["phone_binding_ambiguous"]["post_otp_reason_code"] == (
        "email_otp_post_submit_phone_binding_ambiguous"
    )
    assert payloads["phone_binding_ambiguous"]["message"] == (
        "Alibaba requires manual security verification, but the phone-binding page "
        "structure could not be identified safely. Continue only in the open browser; "
        "no automatic action was taken."
    )
    assert payloads["completed"]["status"] == "connected"
    assert "not confirmed" in payloads["not_confirmed"]["message"]
    for payload in payloads.values():
        encoded = json.dumps(payload)
        assert "739104" not in encoded
        assert "buyer@example.com" not in encoded
        assert "cookie" not in encoded.casefold()


def test_email_otp_submit_cancellation_clears_input_and_preserves_runtime(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        click_started = asyncio.Event()
        release_click = asyncio.Event()

        class BlockingConfirm(FakeActionLocator):
            async def click(self, **_kwargs) -> None:
                click_started.set()
                await release_click.wait()

        otp_input = _otp_input(actions)
        confirm = BlockingConfirm(actions, action="must_not_complete", text="\u786e\u5b9a")
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm],
            },
        )
        broker, runtime, session, runtime_task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        submit_task = asyncio.create_task(
            broker.submit_email_verification_code_for_session(session, "739104")
        )
        try:
            await asyncio.wait_for(click_started.wait(), timeout=1)
            submit_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await submit_task
            assert actions == ["otp_filled", "otp_cleared"]
            assert otp_input.filled_lengths == [6, 0]
            assert runtime.suppress_challenge_screenshots is False
            assert runtime.task is runtime_task and not runtime_task.done()
            assert "screenshot" not in page.actions
            assert "739104" not in caplog.text
        finally:
            release_click.set()
            await _stop_fake_runtime(runtime_task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("tag", "input_type", "role", "label"),
    [
        ("input", "submit", None, "\u786e\u5b9a"),
        ("a", None, None, "\u786e\u8ba4"),
        ("div", None, "button", "\u63d0\u4ea4"),
        ("button", None, None, "\u9a8c\u8bc1"),
        ("button", None, None, "\u4e0b\u4e00\u6b65"),
    ],
)
def test_email_otp_submit_supports_strong_confirmation_control_types(
    monkeypatch,
    tmp_path: Path,
    tag: str,
    input_type: str | None,
    role: str | None,
    label: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def complete_challenge() -> None:
            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            page.selector_locators.clear()

        otp_input = _otp_input(actions)
        confirm = FakeActionLocator(
            actions,
            action="confirm_clicked",
            text=label,
            tag=tag,
            input_type=input_type,
            role=role,
            on_click=complete_challenge,
        )
        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm],
        }
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            await broker.submit_email_verification_code_for_session(session, "739104")
            assert actions == ["otp_filled", "confirm_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("control_kwargs", "expected_strategy", "expected_category_field", "expected_category"),
    [
        (
            {"tag": "button", "text": "\u786e\u5b9a"},
            "exact_normalized_label",
            "visible_label_category",
            "confirm_definite",
        ),
        (
            {"tag": "button", "text": "\u786e \u5b9a", "descendant_text": "\u786e\u5b9a"},
            "exact_normalized_label",
            "visible_label_category",
            "confirm_definite",
        ),
        (
            {"tag": "input", "input_type": "submit", "value": "\u786e\u5b9a"},
            "exact_normalized_label",
            "value_label_category",
            "confirm_definite",
        ),
        (
            {"tag": "input", "input_type": "button", "value": "\u786e\u8ba4"},
            "exact_normalized_label",
            "value_label_category",
            "confirm_confirm",
        ),
        (
            {"tag": "div", "role": "button", "aria_label": "\u63d0\u4ea4"},
            "exact_normalized_label",
            "aria_label_category",
            "confirm_submit",
        ),
        (
            {"tag": "a", "title": "\u5b8c\u6210"},
            "exact_normalized_label",
            "title_label_category",
            "confirm_complete",
        ),
        (
            {
                "tag": "div",
                "descendant_text": "\u4e0b\u4e00\u6b65",
                "clickable_ancestor": True,
            },
            "descendant_text_clickable_ancestor",
            "descendant_label_category",
            "confirm_next",
        ),
    ],
)
def test_email_otp_confirm_resolves_supported_structural_evidence(
    control_kwargs: dict[str, object],
    expected_strategy: str,
    expected_category_field: str,
    expected_category: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(actions, action="confirm_clicked", **control_kwargs)
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [control],
            },
        )

        target = await broker_module._resolve_email_otp_surface_target(
            page,
            action="submit_code",
        )

        confirm_details = next(
            item for item in target.candidate_details if item["candidate_kind"] == "confirm_control"
        )
        assert target.confirm_control is control
        assert target.confirm_control_strategy == expected_strategy
        assert confirm_details[expected_category_field] == expected_category
        assert confirm_details["same_challenge_container"] is True
        assert confirm_details["selected"] is True
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_accepts_only_visible_enabled_submit_in_same_form() -> None:
    async def run() -> None:
        actions: list[str] = []
        otp_input = _otp_input(actions, form_key="otp-form")
        submit = FakeActionLocator(
            actions,
            action="confirm_clicked",
            tag="input",
            input_type="submit",
            value="continue",
            form_key="otp-form",
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [submit],
            },
        )

        target = await broker_module._resolve_email_otp_surface_target(
            page,
            action="submit_code",
        )
        details = next(
            item for item in target.candidate_details if item["candidate_kind"] == "confirm_control"
        )

        assert target.confirm_control is submit
        assert target.confirm_control_strategy == "unique_same_form_submit"
        assert details["only_visible_enabled_submit_in_same_form"] is True
        assert details["visible_label_category"] == "none"
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_rejects_submit_in_different_form_without_filling() -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                    _otp_input(actions, form_key="otp-form")
                ],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(
                        actions,
                        action="must_not_click",
                        tag="input",
                        input_type="submit",
                        value="continue",
                        form_key="other-form",
                    )
                ],
            },
        )

        with pytest.raises(AuthBrowserEmailOtpError) as blocked:
            await broker_module._resolve_email_otp_surface_target(page, action="submit_code")

        assert blocked.value.code == "email_otp_confirm_not_found"
        details = next(
            item
            for item in blocked.value.diagnostics["candidate_details"]
            if item["candidate_kind"] == "confirm_control"
        )
        assert details["same_form"] is False
        assert details["rejection_reason"] == "different_form"
        assert blocked.value.diagnostics["selected_control_strategy"] == "not_selected"
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_rejects_multiple_same_form_submit_controls_as_ambiguous() -> None:
    async def run() -> None:
        actions: list[str] = []
        submits = [
            FakeActionLocator(
                actions,
                action="must_not_click",
                tag="input",
                input_type="submit",
                value=f"continue-{index}",
                form_key="otp-form",
            )
            for index in range(2)
        ]
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                    _otp_input(actions, form_key="otp-form")
                ],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: submits,
            },
        )

        with pytest.raises(AuthBrowserEmailOtpError) as blocked:
            await broker_module._resolve_email_otp_surface_target(page, action="submit_code")

        assert blocked.value.code == "email_otp_confirm_ambiguous"
        assert blocked.value.diagnostics["selected_control_strategy"] == "ambiguous"
        assert blocked.value.diagnostics["visible_enabled_same_form_submit_candidate_count"] == 2
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_rejects_generic_button_without_label_or_form() -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(actions, action="must_not_click", text="continue")
                ],
            },
        )

        with pytest.raises(AuthBrowserEmailOtpError) as blocked:
            await broker_module._resolve_email_otp_surface_target(page, action="submit_code")

        assert blocked.value.code == "email_otp_confirm_not_found"
        details = next(
            item
            for item in blocked.value.diagnostics["candidate_details"]
            if item["candidate_kind"] == "confirm_control"
        )
        assert details["rejection_reason"] == "no_strong_confirmation_evidence"
        assert details["submit_capable"] is True
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_prefers_unique_strong_label_over_generic_form_submit() -> None:
    async def run() -> None:
        actions: list[str] = []
        otp_input = _otp_input(actions, form_key="otp-form")
        generic_submit = FakeActionLocator(
            actions,
            action="must_not_click",
            tag="input",
            input_type="submit",
            value="continue",
            form_key="otp-form",
        )
        strong = FakeActionLocator(
            actions,
            action="confirm_clicked",
            tag="button",
            text="\u9a8c\u8bc1",
            form_key="otp-form",
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [generic_submit, strong],
            },
        )

        target = await broker_module._resolve_email_otp_surface_target(
            page,
            action="submit_code",
        )

        generic_details = next(
            item
            for item in target.candidate_details
            if item["candidate_kind"] == "confirm_control" and item["type"] == "submit"
        )
        assert target.confirm_control is strong
        assert target.confirm_control_strategy == "exact_normalized_label"
        assert generic_details["rejection_reason"] == "weaker_than_selected_evidence"
        assert actions == []

    asyncio.run(run())


def test_email_otp_confirm_diagnostics_are_structural_and_secret_safe() -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=f"{_EMAIL_CHALLENGE_BODY} private-page-html top-secret-token 739104",
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(
                        actions,
                        action="must_not_click",
                        text="private-page-html buyer@example.com top-secret-token 739104",
                    )
                ],
            },
        )

        with pytest.raises(AuthBrowserEmailOtpError) as blocked:
            await broker_module._resolve_email_otp_surface_target(page, action="submit_code")

        encoded = json.dumps(blocked.value.diagnostics, ensure_ascii=False)
        assert blocked.value.code == "email_otp_confirm_not_found"
        assert '"same_surface_candidate_count": 1' in encoded
        assert '"submit_capable_candidate_count": 1' in encoded
        assert '"selected_control_strategy": "not_selected"' in encoded
        for secret in (
            "private-page-html",
            "buyer@example.com",
            "top-secret-token",
            "739104",
        ):
            assert secret not in encoded
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "input_kwargs",
    [
        {"input_type": "text", "maxlength": "6"},
        {"input_type": "tel", "inputmode": "numeric"},
        {"input_type": "number", "placeholder": "\u8bf7\u8f93\u51656\u4f4d\u9a8c\u8bc1\u7801"},
    ],
)
def test_email_otp_submit_supports_safe_six_digit_input_forms(
    monkeypatch,
    tmp_path: Path,
    input_kwargs: dict[str, str],
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def complete_challenge() -> None:
            page.body_text = "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            page.url = "https://work.1688.com/home"
            page.selector_locators.clear()

        otp_input = FakeActionLocator(
            actions,
            action="unused_input",
            tag="input",
            **input_kwargs,
        )
        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [otp_input],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=complete_challenge,
                )
            ],
        }
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            await broker.submit_email_verification_code_for_session(session, "739104")
            assert actions == ["otp_filled", "confirm_clicked"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_rejects_input_and_confirm_on_different_surfaces(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        confirm = FakeActionLocator(actions, action="must_not_click", text="\u786e\u8ba4")
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)]},
            frames=[
                FakeAuthFrame(
                    body_text="\u786e\u8ba4",
                    selector_locators={broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [confirm]},
                )
            ],
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == "email_otp_confirm_not_found"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("surface_case", "expected"),
    [
        ("challenge_not_current", "email_otp_challenge_not_current"),
        ("surface_not_found", "email_otp_surface_not_found"),
        ("surface_ambiguous", "email_otp_surface_ambiguous"),
        ("input_not_found", "email_otp_input_not_found"),
    ],
)
def test_email_otp_submit_surface_resolution_uses_exact_reason_codes(
    surface_case: str,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        body_text = (
            "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            if surface_case == "challenge_not_current"
            else "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 \u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
            if surface_case == "surface_not_found"
            else _EMAIL_CHALLENGE_BODY
        )
        locators = {
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")
            ]
        }
        if surface_case != "input_not_found":
            locators[broker_module._EMAIL_OTP_INPUT_SELECTOR] = [_otp_input(actions)]
        frames = []
        if surface_case == "surface_ambiguous":
            frames.append(
                FakeAuthFrame(
                    body_text=_EMAIL_CHALLENGE_BODY,
                    selector_locators={
                        broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                        broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                            FakeActionLocator(
                                actions,
                                action="must_not_click",
                                text="\u786e\u8ba4",
                            )
                        ],
                    },
                )
            )
        page = FakeAuthPage(
            body_text=body_text,
            selector_locators=locators,
            frames=frames,
        )
        with pytest.raises(AuthBrowserEmailOtpError) as blocked:
            await broker_module._resolve_email_otp_surface_target(page, action="submit_code")
        assert blocked.value.code == expected
        assert actions == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("candidate_kind", "expected"),
    [
        ("input", "email_otp_input_ambiguous"),
        ("confirm", "email_otp_confirm_ambiguous"),
    ],
)
def test_email_otp_submit_rejects_ambiguous_candidates(
    monkeypatch,
    tmp_path: Path,
    candidate_kind: str,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        inputs = [_otp_input(actions), _otp_input(actions)] if candidate_kind == "input" else [_otp_input(actions)]
        confirms = (
            [FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")]
            if candidate_kind == "input"
            else [
                FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a"),
                FakeActionLocator(actions, action="must_not_click", text="\u786e\u8ba4"),
            ]
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: inputs,
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: confirms,
            },
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("visible", "enabled", "expected"),
    [
        (False, True, "email_otp_input_not_visible"),
        (True, False, "email_otp_input_disabled"),
    ],
)
def test_email_otp_submit_rejects_unavailable_input_with_exact_reason(
    monkeypatch,
    tmp_path: Path,
    visible: bool,
    enabled: bool,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                    _otp_input(actions, visible=visible, enabled=enabled)
                ],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")
                ],
            },
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("visible", "enabled", "expected"),
    [
        (False, True, "email_otp_confirm_not_visible"),
        (True, False, "email_otp_confirm_disabled"),
    ],
)
def test_email_otp_submit_rejects_unavailable_confirm_with_exact_reason(
    monkeypatch,
    tmp_path: Path,
    visible: bool,
    enabled: bool,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(
                        actions,
                        action="must_not_click",
                        text="\u786e\u5b9a",
                        visible=visible,
                        enabled=enabled,
                    )
                ],
            },
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_rejects_frame_detach_before_fill(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        frame = FakeAuthFrame(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")
                ],
            },
        )
        page = FakeAuthPage(body_text="public shell", frames=[frame])
        real_resolve = broker_module._resolve_email_otp_surface_target

        async def detach_after_first_resolve(*args, **kwargs):
            target = await real_resolve(*args, **kwargs)
            if kwargs.get("action") == "submit_code":
                frame.detached = True
            return target

        monkeypatch.setattr(
            broker_module,
            "_resolve_email_otp_surface_target",
            detach_after_first_resolve,
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == "email_otp_frame_detached"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_rejects_frame_detach_before_click(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        frame = FakeAuthFrame(body_text=_EMAIL_CHALLENGE_BODY)
        frame.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                _otp_input(actions, on_fill=lambda _value: setattr(frame, "detached", True))
            ],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")
            ],
        }
        page = FakeAuthPage(body_text="public shell", frames=[frame])
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == "email_otp_frame_detached"
            assert actions == ["otp_filled", "otp_cleared"]
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("failure_stage", "expected"),
    [
        ("fill", "email_otp_fill_failed"),
        ("click", "email_otp_confirm_click_failed"),
    ],
)
def test_email_otp_submit_reports_fill_and_click_exceptions(
    monkeypatch,
    tmp_path: Path,
    failure_stage: str,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [
                    _otp_input(actions, fill_error=failure_stage == "fill")
                ],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(
                        actions,
                        action="must_not_click",
                        text="\u786e\u5b9a",
                        click_error=failure_stage == "click",
                    )
                ],
            },
        )
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert runtime.task is task and not task.done()
            assert runtime.suppress_challenge_screenshots is False
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("post_click_text", "expected", "evidence_category"),
    [
        (None, "email_otp_submit_not_confirmed", "email_challenge_unchanged"),
        ("\u9a8c\u8bc1\u7801\u9519\u8bef", "email_otp_rejected", "incorrect_code_message"),
        ("\u9a8c\u8bc1\u7801\u5df2\u8fc7\u671f", "email_otp_expired", "expired_code_message"),
        (
            "\u8bf7\u91cd\u65b0\u83b7\u53d6\u9a8c\u8bc1\u7801",
            "email_otp_requested_again_required",
            "request_new_code_message",
        ),
    ],
)
def test_email_otp_submit_classifies_unchanged_and_rejected_results(
    monkeypatch,
    tmp_path: Path,
    caplog,
    post_click_text: str | None,
    expected: str,
    evidence_category: str,
) -> None:
    async def run() -> None:
        caplog.set_level("WARNING", logger=broker_module.__name__)
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def show_result() -> None:
            if post_click_text:
                page.body_text = f"{_EMAIL_CHALLENGE_BODY} {post_click_text}"

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=show_result,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert actions == ["otp_filled", "confirm_clicked", "otp_cleared"]
            assert runtime.status == "email_verification_required"
            assert runtime.task is task and not task.done()
            assert runtime.suppress_challenge_screenshots is False
            assert f'"final_reason_code":"{expected}"' in caplog.text
            assert f'"post_click_evidence_category":"{evidence_category}"' in caplog.text
            assert '"selected_surface":true' in caplog.text
            assert '"candidate_kind":"otp_input"' in caplog.text
            assert '"maxlength":"6"' in caplog.text
            assert '"same_challenge_surface":true' in caplog.text
            assert "739104" not in caplog.text
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


def test_email_otp_submit_fails_closed_when_captcha_appears_after_click(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(body_text=_EMAIL_CHALLENGE_BODY)

        def show_captcha() -> None:
            page.body_text = f"{_EMAIL_CHALLENGE_BODY} \u8bf7\u62d6\u52a8\u6ed1\u5757"

        page.selector_locators = {
            broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
            broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                FakeActionLocator(
                    actions,
                    action="confirm_clicked",
                    text="\u786e\u5b9a",
                    on_click=show_captcha,
                )
            ],
        }
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == "email_otp_captcha_detected"
            assert runtime.task is task and not task.done()
            assert runtime.suppress_challenge_screenshots is False
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize("invalid_code", ["", "12345", "1234567", "12a456", "\uff11\uff12\uff13\uff14\uff15\uff16"])
def test_email_otp_route_rejects_non_six_ascii_digits(monkeypatch, invalid_code: str) -> None:
    async def run() -> None:
        calls: list[str] = []

        async def require_session(_raw_token: str):
            return SimpleNamespace(id=701)

        class FakeBroker:
            async def submit_email_verification_code_for_session(self, _session, _code):
                calls.append("called")
                raise AssertionError("broker must not receive an invalid OTP")

        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", FakeBroker())
        with pytest.raises(Exception) as exc_info:
            await auth_1688_route.submit_1688_email_verification_code(
                "safe-token",
                _email_otp_request(code=invalid_code, origin="https://auth.example.com"),
            )
        assert getattr(exc_info.value, "status_code", None) == 422
        if invalid_code:
            assert invalid_code not in str(getattr(exc_info.value, "detail", ""))
        assert calls == []

    asyncio.run(run())


def test_email_otp_routes_require_csrf_and_never_echo_code(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=701)
        received_lengths: list[int] = []

        async def require_session(raw_token: str):
            assert raw_token == "safe-token"
            return session

        class FakeBroker:
            async def submit_email_verification_code_for_session(self, received_session, code):
                assert received_session is session
                received_lengths.append(len(code))
                return AuthBrowserStatusView(701, "email_verification_required", False)

        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", FakeBroker())
        with pytest.raises(Exception) as missing_csrf:
            await auth_1688_route.submit_1688_email_verification_code(
                "safe-token",
                _email_otp_request(code="739104", csrf=False),
            )
        assert getattr(missing_csrf.value, "status_code", None) == 403

        with pytest.raises(Exception) as cross_origin:
            await auth_1688_route.submit_1688_email_verification_code(
                "safe-token",
                _email_otp_request(code="739104", origin="https://evil.example"),
            )
        assert getattr(cross_origin.value, "status_code", None) == 403

        response = await auth_1688_route.submit_1688_email_verification_code(
            "safe-token",
            _email_otp_request(code="739104", origin="https://auth.example.com"),
        )
        assert response.status_code == 200
        assert b"739104" not in response.body
        assert json.loads(response.body)["result"] == "email_otp_submitted_confirmed"
        assert received_lengths == [6]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("http_status", "reason_code"),
    [
        (404, "auth_token_invalid"),
        (403, "auth_token_revoked"),
        (410, "auth_token_expired"),
    ],
)
def test_email_otp_submit_rejects_inaccessible_tokens_before_broker_action(
    monkeypatch,
    http_status: int,
    reason_code: str,
) -> None:
    async def run() -> None:
        broker_calls: list[str] = []

        async def reject_session(_raw_token: str):
            raise auth_1688_route.HTTPException(
                status_code=http_status,
                detail={"code": reason_code, "message": "Login link unavailable."},
            )

        class FakeBroker:
            async def submit_email_verification_code_for_session(self, _session, _code):
                broker_calls.append("called")

        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", reject_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", FakeBroker())
        with pytest.raises(auth_1688_route.HTTPException) as blocked:
            await auth_1688_route.submit_1688_email_verification_code(
                "wrong-or-stale-token",
                _email_otp_request(code="739104", origin="https://auth.example.com"),
            )
        assert blocked.value.status_code == http_status
        assert blocked.value.detail["code"] == reason_code
        assert broker_calls == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "reason_code",
    [
        "email_code_challenge_not_current",
        "email_code_runtime_mismatch",
        "email_code_session_not_current",
        "email_code_profile_mismatch",
        "email_code_cooldown_active",
        "email_code_control_not_found",
        "email_code_control_ambiguous",
        "email_code_control_not_visible",
        "email_code_control_disabled",
        "email_code_frame_detached",
        "email_code_click_failed",
        "email_code_click_not_confirmed",
        "email_code_captcha_detected",
        "email_otp_challenge_not_current",
        "email_otp_runtime_mismatch",
        "email_otp_session_not_current",
        "email_otp_profile_mismatch",
        "email_otp_captcha_detected",
        "email_otp_surface_not_found",
        "email_otp_surface_ambiguous",
        "email_otp_input_not_found",
        "email_otp_input_ambiguous",
        "email_otp_input_not_visible",
        "email_otp_input_disabled",
        "email_otp_confirm_not_found",
        "email_otp_confirm_ambiguous",
        "email_otp_confirm_not_visible",
        "email_otp_confirm_disabled",
        "email_otp_frame_detached",
        "email_otp_fill_failed",
        "email_otp_confirm_click_failed",
        "email_otp_submit_not_confirmed",
        "email_otp_rejected",
        "email_otp_expired",
        "email_otp_requested_again_required",
    ],
)
def test_email_code_public_reason_is_safe_and_diagnostics_are_not_exposed(reason_code: str) -> None:
    response = auth_1688_route._email_otp_error_response(
        AuthBrowserEmailOtpError(
            reason_code,
            status="email_verification_required",
            retry_after_seconds=17 if reason_code == "email_code_cooldown_active" else 0,
            diagnostics={
                "exception": "private-internal-exception",
                "html": "<html>private-page</html>",
                "token": "top-secret-token",
                "email": "buyer@example.com",
                "otp": "739104",
                "cookie": "cookie-secret",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status_code == (429 if reason_code == "email_code_cooldown_active" else 409)
    assert payload["error"] == reason_code
    assert payload["status"] == "email_verification_required"
    assert payload["message"] == auth_1688_route._email_otp_error_message(reason_code)
    assert payload["message"] != "The verification action could not be completed safely."
    serialized = json.dumps(payload)
    for secret in (
        "private-internal-exception",
        "private-page",
        "top-secret-token",
        "buyer@example.com",
        "739104",
        "cookie-secret",
    ):
        assert secret not in serialized


def test_email_otp_stale_session_guard_rejects_action_without_click(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        actions: list[str] = []
        control = FakeActionLocator(
            actions,
            action="must_not_click",
            text="\u70b9\u51fb\u514d\u8d39\u83b7\u53d6",
        )
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={broker_module._EMAIL_CODE_REQUEST_SELECTOR: [control]},
        )
        broker, _runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )

        async def stale(*_args, **_kwargs):
            return None

        monkeypatch.setattr(broker, "_guarded_transition", stale)
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.request_email_verification_code_for_session(session)
            assert blocked.value.code == "email_code_session_not_current"
            assert actions == []
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("guard_case", "expected"),
    [
        ("runtime", "email_otp_runtime_mismatch"),
        ("profile", "email_otp_profile_mismatch"),
        ("session", "email_otp_session_not_current"),
    ],
)
def test_email_otp_submit_runtime_guards_use_exact_submit_reason_codes(
    monkeypatch,
    tmp_path: Path,
    guard_case: str,
    expected: str,
) -> None:
    async def run() -> None:
        actions: list[str] = []
        page = FakeAuthPage(
            body_text=_EMAIL_CHALLENGE_BODY,
            selector_locators={
                broker_module._EMAIL_OTP_INPUT_SELECTOR: [_otp_input(actions)],
                broker_module._EMAIL_CODE_CONFIRM_SELECTOR: [
                    FakeActionLocator(actions, action="must_not_click", text="\u786e\u5b9a")
                ],
            },
        )
        broker, runtime, session, task = await _install_live_email_runtime(
            monkeypatch, tmp_path, page
        )
        if guard_case == "runtime":
            broker._runtimes.clear()
        elif guard_case == "profile":
            session.profile_dir = str((tmp_path / "wrong-profile").resolve(strict=False))
        else:
            async def stale(*_args, **_kwargs):
                return None

            monkeypatch.setattr(broker, "_guarded_transition", stale)
        try:
            with pytest.raises(AuthBrowserEmailOtpError) as blocked:
                await broker.submit_email_verification_code_for_session(session, "739104")
            assert blocked.value.code == expected
            assert actions == []
            assert runtime.task is task and not task.done()
        finally:
            await _stop_fake_runtime(task)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("failed_stage", "expected_reason", "expected_opens"),
    [
        ("primary", "auth_primary_shutdown_failed", 1),
        ("cold_start", "auth_cold_browser_start_failed", 2),
        ("verification", "auth_verification_shutdown_failed", 2),
    ],
)
def test_strict_shutdown_failure_prevents_connected_transition(
    monkeypatch,
    tmp_path: Path,
    failed_stage: str,
    expected_reason: str,
    expected_opens: int,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / f"profiles_{failed_stage}"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, f"{failed_stage}.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        warm_page = FakeAuthPage()
        cold_page = _buyer_workspace_page()
        contexts = iter((FakeAuthContext(warm_page), FakeAuthContext(cold_page)))
        opened = 0
        contexts_yielded = 0
        contexts_exited = 0

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                self.held = False

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            return lease

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal opened, contexts_yielded, contexts_exited
            opened += 1
            if failed_stage == "cold_start" and opened == 2:
                raise RuntimeError("cold browser failed to start")
            try:
                contexts_yielded += 1
                yield next(contexts)
            finally:
                contexts_exited += 1
                _finish_strict_shutdown(
                    strict_close_result,
                    context_closed=not (failed_stage == "primary" and opened == 1),
                    playwright_stopped=not (failed_stage == "verification" and opened == 2),
                )

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        original_inspect = broker_module.inspect_1688_auth_page

        async def warm_candidate(page, **kwargs):
            if page is warm_page:
                return AuthPageDetection(
                    "connected",
                    "https://work.1688.com/home",
                    False,
                    False,
                    "authenticated_navigation_found",
                )
            return await original_inspect(page, **kwargs)

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "acquire_1688_browser_profile_lock", fake_acquire)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", warm_candidate)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert opened == expected_opens
        assert contexts_exited == contexts_yielded
        assert lease.held is False
        assert status.status == "failed"
        assert status.login_detection_reason == expected_reason
        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.FAILED.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.FAILED.value
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "cookies", "verify_url", "expected_status", "expected_reason"),
    [
        (
            "public account page",
            [{"name": "tracknick", "value": "hint-only"}],
            "https://work.1688.com/home",
            "workspace_verification_pending",
            "cold_verification_pending",
        ),
        (
            "\u626b\u7801\u767b\u5f55",
            None,
            "https://work.1688.com/home",
            "login_required",
            "cold_verification_login_required",
        ),
        (
            "\u7acb\u5373\u767b\u5f55 \u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3",
            [{"name": "_nk_", "value": "hint-only"}],
            "https://work.1688.com/home",
            "login_required",
            "cold_verification_login_required",
        ),
    ],
    ids=["cookie-only", "login-ui", "login-overrides-hints"],
)
def test_cold_verification_rejection_keeps_db_waiting_and_profile(
    monkeypatch,
    tmp_path: Path,
    body_text: str,
    cookies,
    verify_url: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "profiles"
        profile_dir = profile_root / "client_42"
        profile_dir.mkdir(parents=True)
        cookie_marker = profile_dir / "Cookies"
        cookie_marker.write_text("keep", encoding="utf-8")
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        monkeypatch.setenv("SUPPLIER_1688_AUTH_VERIFY_URL", verify_url)
        engine, Session = await _make_db(tmp_path, monkeypatch, "cold_rejected.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        warm_page = FakeAuthPage()
        cold_page = FakeAuthPage(body_text=body_text, cookies=cookies)
        contexts = iter((FakeAuthContext(warm_page), FakeAuthContext(cold_page)))
        opened_profiles: list[Path] = []

        @asynccontextmanager
        async def fake_context(profile: Path, *, strict_close_result=None):
            opened_profiles.append(profile)
            try:
                yield next(contexts)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        original_inspect = broker_module.inspect_1688_auth_page

        async def warm_candidate(page, **kwargs):
            if page is warm_page:
                return AuthPageDetection(
                    "connected",
                    "https://work.1688.com/home",
                    False,
                    False,
                    "authenticated_navigation_found",
                )
            return await original_inspect(page, **kwargs)

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", warm_candidate)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        expected_profile = profile_dir.resolve(strict=False)
        assert opened_profiles == [expected_profile, expected_profile]
        assert status.status == expected_status
        assert status.login_detection_reason == expected_reason
        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert cookie_marker.read_text(encoding="utf-8") == "keep"
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("waits_before_ready", [1, 3])
def test_cold_cookie_workspace_stabilizes_without_navigation_or_click(
    monkeypatch,
    tmp_path: Path,
    waits_before_ready: int,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            ready_state="interactive",
            body_child_count=2,
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def settle(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == waits_before_ready:
                page.body_text = (
                    "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                    "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
                )
                page.title_text = "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0"

        broker = User1688AuthBrowserBroker(sleep=settle)
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=409,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            cold_verification_requested=True,
        )
        runtime.task = asyncio.current_task()
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(*_args, **_kwargs):
            return runtime

        monkeypatch.setattr(broker, "_guarded_transition", current)

        inspection = await broker._inspect_cold_workspace_with_stabilization(
            runtime,
            page,
            capture_screenshot=True,
        )

        assert inspection.detection.status == "connected"
        assert inspection.detection.reason == "work_1688_buyer_workspace_authenticated"
        assert sleeps == [2.0] * waits_before_ready
        assert not any(
            action.startswith(("goto:", "reload", "click"))
            for action in page.actions
        )

    asyncio.run(run())


def test_cold_workspace_stabilization_reacquires_replacement_page(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        initial = FakeAuthPage(
            body_text="1688 header",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
        )
        initial.url = "https://work.1688.com/home"
        replacement = _buyer_workspace_page()
        context = FakeAuthContext(initial)

        async def replace_page(_seconds: float) -> None:
            context.pages[:] = [replacement]
            replacement.context = context

        broker = User1688AuthBrowserBroker(sleep=replace_page)
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=410,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            cold_verification_requested=True,
        )
        runtime.task = asyncio.current_task()
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(*_args, **_kwargs):
            return runtime

        monkeypatch.setattr(broker, "_guarded_transition", current)

        inspection = await broker._inspect_cold_workspace_with_stabilization(
            runtime,
            initial,
            capture_screenshot=False,
        )

        assert inspection.page is replacement
        assert inspection.detection.status == "connected"
        assert any(
            surface.page_or_frame_replacement_observed
            for surface in inspection.surface_classifications
        )

    asyncio.run(run())


def test_cold_workspace_stabilization_exhaustion_returns_pending(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        broker = User1688AuthBrowserBroker(sleep=bounded_sleep)
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=411,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            cold_verification_requested=True,
        )
        runtime.task = asyncio.current_task()
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(*_args, **_kwargs):
            return runtime

        monkeypatch.setattr(broker, "_guarded_transition", current)

        inspection = await broker._inspect_cold_workspace_with_stabilization(
            runtime,
            page,
            capture_screenshot=False,
        )

        assert inspection.detection.status == "workspace_verification_pending"
        assert inspection.detection.reason == "cold_verification_pending"
        assert sleeps == [2.0] * 6
        assert not any(action.startswith("goto:") for action in page.actions)

    asyncio.run(run())


def test_cold_workspace_security_challenge_wins_during_stabilization(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def show_challenge(seconds: float) -> None:
            sleeps.append(seconds)
            page.body_text = "\u6b63\u5728\u68c0\u6d4b\u4f60\u7684\u5b89\u5168\u4ea7\u54c1"

        broker = User1688AuthBrowserBroker(sleep=show_challenge)
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=412,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            cold_verification_requested=True,
        )
        runtime.task = asyncio.current_task()
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(*_args, **_kwargs):
            return runtime

        monkeypatch.setattr(broker, "_guarded_transition", current)

        inspection = await broker._inspect_cold_workspace_with_stabilization(
            runtime,
            page,
            capture_screenshot=False,
        )

        assert inspection.detection.status == "security_verification_required"
        assert inspection.detection.security_challenge_detected is True
        assert sleeps == [2.0]

    asyncio.run(run())


def test_strict_warm_workspace_selects_validated_cold_target_with_benign_query(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = _buyer_workspace_page(
            url=(
                "https://work.1688.com/home/page/index.htm"
                "?spm=workspace.navigation"
            )
        )
        detection = await inspect_1688_auth_page(page, auth_flow_started=True)
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=501,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        accepted = await broker._apply_page_detection(
            runtime,
            detection=detection,
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )

        assert accepted is True
        assert detection.status == "connected"
        assert detection.current_url == "https://work.1688.com/home/page/index.htm"
        assert detection.url_query_present is True
        assert runtime.cold_workspace_target is not None
        assert runtime.cold_workspace_target.query_present is True
        assert runtime.cold_workspace_target.allowlisted_query_key_categories == (
            "navigation_attribution",
        )
        assert runtime.cold_workspace_target.url.endswith(
            "?spm=workspace.navigation"
        )
        assert runtime.cold_verification_requested is True

    asyncio.run(run())


_SYNTHETIC_WORKSPACE_TRACE = "Ab12" * 8
_SERVER_BLANK_LOGIN_TRACE = "login_target_is_blank_1688"


def test_root_tracelog_shared_route_and_query_predicate_preserves_private_target(
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        raw_url = (
            "https://work.1688.com/?tracelog="
            f"{_SYNTHETIC_WORKSPACE_TRACE}"
        )
        page = _buyer_workspace_page(url=raw_url)

        detection = await inspect_1688_auth_page(page, auth_flow_started=True)
        metadata = broker_module._safe_auth_url_metadata(raw_url)
        target, status_category = broker_module._validated_cold_workspace_target(
            raw_url
        )

        assert detection.status == "connected"
        assert detection.current_url == "https://work.1688.com/"
        assert detection.url_query_present is True
        assert detection.workspace_path_rule_category == "buyer_workspace_root_trace"
        assert detection.workspace_query_category == "workspace_navigation_trace"
        assert detection.workspace_query_parameter_count == 1
        assert detection.workspace_query_value_length_bucket == "25_to_64"
        assert (
            detection.workspace_query_value_character_class_category
            == "ascii_alphanumeric"
        )
        assert metadata["path_category"] == "buyer_workspace"
        assert metadata["workspace_path_rule_category"] == "buyer_workspace_root_trace"
        assert metadata["workspace_query_category"] == "workspace_navigation_trace"
        assert status_category == "accepted"
        assert target is not None
        assert target.url == raw_url
        assert target.allowlisted_query_key_categories == (
            "workspace_navigation_trace",
        )

        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=510,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        accepted = await broker._apply_page_detection(
            runtime,
            detection=detection,
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )

        assert accepted is True
        assert runtime.status == "waiting"
        assert runtime.cold_verification_requested is True
        assert runtime.cold_workspace_target is not None
        assert runtime.cold_workspace_target.url == raw_url
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert _SYNTHETIC_WORKSPACE_TRACE not in logs
        assert "tracelog=" not in logs
        assert "https://" not in logs
        assert '"query_category":"workspace_navigation_trace"' in logs
        assert '"query_parameter_count":1' in logs
        assert '"query_value_length_bucket":"25_to_64"' in logs
        assert '"query_value_character_class_category":"ascii_alphanumeric"' in logs

    asyncio.run(run())


def test_blank_login_trace_uses_shared_route_predicate_and_stays_private(
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        raw_url = (
            "https://work.1688.com/?tracelog="
            f"{_SERVER_BLANK_LOGIN_TRACE}"
        )
        page = _buyer_workspace_page(url=raw_url)

        detection = await inspect_1688_auth_page(page, auth_flow_started=True)
        metadata = broker_module._safe_auth_url_metadata(raw_url)
        target, status_category = broker_module._validated_cold_workspace_target(
            raw_url
        )

        assert detection.status == "connected"
        assert detection.current_url == "https://work.1688.com/"
        assert detection.workspace_path_rule_category == (
            "buyer_workspace_root_blank_login_trace"
        )
        assert detection.workspace_query_category == "workspace_blank_login_trace"
        assert detection.workspace_query_parameter_count == 1
        assert metadata["path_category"] == "buyer_workspace"
        assert metadata["workspace_path_rule_category"] == (
            "buyer_workspace_root_blank_login_trace"
        )
        assert metadata["workspace_query_category"] == "workspace_blank_login_trace"
        assert status_category == "accepted"
        assert target is not None
        assert target.url == raw_url
        assert target.workspace_path_rule_category == (
            "buyer_workspace_root_blank_login_trace"
        )
        assert target.allowlisted_query_key_categories == (
            "workspace_blank_login_trace",
        )

        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=513,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        accepted = await broker._apply_page_detection(
            runtime,
            detection=detection,
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )

        assert accepted is True
        assert runtime.status == "waiting"
        assert runtime.cold_verification_requested is True
        assert runtime.cold_workspace_target is not None
        assert runtime.cold_workspace_target.url == raw_url
        assert _SERVER_BLANK_LOGIN_TRACE not in repr(
            broker_module._runtime_view(runtime)
        )
        assert _SERVER_BLANK_LOGIN_TRACE not in repr(metadata)
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert _SERVER_BLANK_LOGIN_TRACE not in logs
        assert "tracelog=" not in logs
        assert "https://" not in logs
        assert '"query_category":"workspace_blank_login_trace"' in logs
        assert (
            '"workspace_path_rule_category":'
            '"buyer_workspace_root_blank_login_trace"'
        ) in logs

    asyncio.run(run())


@pytest.mark.parametrize(
    ("raw_url", "expected_status_category"),
    [
        (
            "http://work.1688.com/"
            "?tracelog=login_target_is_blank_1688",
            "rejected_non_https",
        ),
        (
            "https://example.invalid/"
            "?tracelog=login_target_is_blank_1688",
            "rejected_unapproved_host",
        ),
        (
            "https://work.1688.com:444/"
            "?tracelog=login_target_is_blank_1688",
            "rejected_credentials_or_port",
        ),
        (
            "https://user@work.1688.com/"
            "?tracelog=login_target_is_blank_1688",
            "rejected_credentials_or_port",
        ),
        (
            "https://work.1688.com/"
            "?tracelog=login_target_is_blank_1688#fragment",
            "rejected_fragment_or_params",
        ),
        (
            "https://work.1688.com/home"
            "?tracelog=login_target_is_blank_1688",
            "rejected_unknown_query",
        ),
    ],
    ids=[
        "non-https",
        "wrong-host",
        "nonstandard-port",
        "credentials",
        "fragment",
        "non-root-path",
    ],
)
def test_blank_login_trace_requires_exact_https_root_origin(
    raw_url: str,
    expected_status_category: str,
) -> None:
    metadata = broker_module._safe_auth_url_metadata(raw_url)
    target, status_category = broker_module._validated_cold_workspace_target(
        raw_url
    )

    assert metadata["path_category"] != "buyer_workspace"
    assert target is None
    assert status_category == expected_status_category


@pytest.mark.parametrize(
    ("query", "expected_status_category"),
    [
        (None, "rejected_required_query"),
        ("spm=workspace.navigation", "rejected_unknown_query"),
        ("unknown=Ab12Ab12Ab12Ab12Ab12Ab12Ab12Ab12", "rejected_unknown_query"),
        ("auth_token=Ab12Ab12Ab12Ab12Ab12Ab12Ab12Ab12", "rejected_sensitive_query"),
        (
            f"tracelog={_SYNTHETIC_WORKSPACE_TRACE}&spm=workspace.navigation",
            "rejected_unexpected_query_count",
        ),
        (
            f"tracelog={_SYNTHETIC_WORKSPACE_TRACE}"
            f"&tracelog={_SYNTHETIC_WORKSPACE_TRACE}",
            "rejected_duplicate_query",
        ),
        ("tracelog", "rejected_malformed_query"),
        ("tracelog=", "rejected_sensitive_query_value"),
        ("tracelog=short", "rejected_sensitive_query_value"),
        (f"tracelog={'A' * 65}", "rejected_sensitive_query_value"),
        (f"tracelog={'A' * 24}-", "rejected_sensitive_query_value"),
        ("tracelog=arbitrary_trace_value_with_underscores", "rejected_sensitive_query_value"),
        (f"tracelog={'A' * 12} {'A' * 13}", "rejected_sensitive_query_value"),
        (f"tracelog={'%41' * 25}", "rejected_encoded_query"),
        (
            "tracelog=login%5Ftarget%5Fis%5Fblank%5F1688",
            "rejected_encoded_query",
        ),
        ("tracelog=Login_target_is_blank_1688", "rejected_sensitive_query_value"),
        ("tracelog=login_target_is_blank_1689", "rejected_sensitive_query_value"),
        (
            "tracelog=login_target_is_blank_1688&spm=workspace.navigation",
            "rejected_unexpected_query_count",
        ),
        (
            "tracelog=login_target_is_blank_1688"
            "&tracelog=login_target_is_blank_1688",
            "rejected_duplicate_query",
        ),
        (f"TraceLog={_SYNTHETIC_WORKSPACE_TRACE}", "rejected_unknown_query"),
        ("TraceLog=login_target_is_blank_1688", "rejected_unknown_query"),
    ],
    ids=[
        "queryless-root",
        "spm-only",
        "unknown-key",
        "sensitive-key",
        "trace-plus-another",
        "duplicate-trace",
        "missing-equals",
        "empty",
        "short",
        "long",
        "punctuation",
        "arbitrary-underscore-value",
        "whitespace",
        "encoded",
        "encoded-server-marker",
        "server-marker-value-case",
        "different-blank-login-marker",
        "server-marker-plus-another",
        "duplicate-server-marker",
        "wrong-key-case",
        "server-marker-key-case",
    ],
)
def test_root_tracelog_route_rejects_every_unapproved_query_shape(
    query: str | None,
    expected_status_category: str,
) -> None:
    raw_url = "https://work.1688.com/"
    if query is not None:
        raw_url = f"{raw_url}?{query}"

    metadata = broker_module._safe_auth_url_metadata(raw_url)
    target, status_category = broker_module._validated_cold_workspace_target(
        raw_url
    )

    assert metadata["path_category"] == "unapproved_workspace_route"
    assert metadata["workspace_path_rule_category"] == "unapproved_workspace_route"
    assert metadata["workspace_query_category"] == "none"
    assert target is None
    assert status_category == expected_status_category


@pytest.mark.parametrize(
    ("raw_url", "expected_status_category"),
    [
        (
            f"http://work.1688.com/?tracelog={_SYNTHETIC_WORKSPACE_TRACE}",
            "rejected_non_https",
        ),
        (
            f"https://example.invalid/?tracelog={_SYNTHETIC_WORKSPACE_TRACE}",
            "rejected_unapproved_host",
        ),
        (
            f"https://work.1688.com:444/?tracelog={_SYNTHETIC_WORKSPACE_TRACE}",
            "rejected_credentials_or_port",
        ),
        (
            f"https://user@work.1688.com/?tracelog={_SYNTHETIC_WORKSPACE_TRACE}",
            "rejected_credentials_or_port",
        ),
        (
            f"https://work.1688.com/?tracelog={_SYNTHETIC_WORKSPACE_TRACE}#private",
            "rejected_fragment_or_params",
        ),
    ],
    ids=["non-https", "wrong-host", "nonstandard-port", "credentials", "fragment"],
)
def test_root_tracelog_requires_exact_https_origin_without_credentials_or_fragment(
    raw_url: str,
    expected_status_category: str,
) -> None:
    target, status_category = broker_module._validated_cold_workspace_target(
        raw_url
    )

    assert target is None
    assert status_category == expected_status_category


def test_root_tracelog_accepts_explicit_standard_https_port() -> None:
    target, status_category = broker_module._validated_cold_workspace_target(
        "https://work.1688.com:443/?tracelog="
        f"{_SYNTHETIC_WORKSPACE_TRACE}"
    )

    assert status_category == "accepted"
    assert target is not None
    assert target.url == (
        "https://work.1688.com/?tracelog="
        f"{_SYNTHETIC_WORKSPACE_TRACE}"
    )


@pytest.mark.parametrize(
    ("trace_value", "expected_rule"),
    [
        (_SYNTHETIC_WORKSPACE_TRACE, "buyer_workspace_root_trace"),
        (
            _SERVER_BLANK_LOGIN_TRACE,
            "buyer_workspace_root_blank_login_trace",
        ),
    ],
    ids=["genuine-trace", "blank-login-trace"],
)
@pytest.mark.parametrize(
    ("restored", "expected_goto_count"),
    [(True, 0), (False, 1)],
    ids=["restored-target", "about-blank"],
)
def test_root_tracelog_cold_entry_uses_zero_or_one_navigation_without_reload(
    caplog,
    tmp_path: Path,
    trace_value: str,
    expected_rule: str,
    restored: bool,
    expected_goto_count: int,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        raw_url = (
            "https://work.1688.com/?tracelog="
            f"{trace_value}"
        )
        target, status_category = broker_module._validated_cold_workspace_target(
            raw_url
        )
        assert status_category == "accepted"
        assert target is not None
        page = _buyer_workspace_page(url=raw_url, goto_response_status=200)
        if not restored:
            page.url = "about:blank"
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=511,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        result = await broker_module._prepare_cold_workspace_entry(
            runtime,
            page,
            target,
        )

        assert result.pending_reason is None
        assert sum(action.startswith("goto:") for action in page.actions) == expected_goto_count
        assert not any(action.startswith("reload") for action in page.actions)
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert trace_value not in logs
        assert "tracelog=" not in logs
        assert "https://" not in logs
        assert f'"workspace_path_rule_category":"{expected_rule}"' in logs
        assert '"query_value_length_bucket":"25_to_64"' in logs

    asyncio.run(run())


@pytest.mark.parametrize(
    "trace_value",
    [_SYNTHETIC_WORKSPACE_TRACE, _SERVER_BLANK_LOGIN_TRACE],
    ids=["genuine-trace", "blank-login-trace"],
)
@pytest.mark.parametrize("strict_cold_evidence", [True, False])
def test_root_tracelog_warm_evidence_launches_one_strict_cold_verification(
    monkeypatch,
    tmp_path: Path,
    trace_value: str,
    strict_cold_evidence: bool,
) -> None:
    async def run() -> None:
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(tmp_path))
        raw_url = (
            "https://work.1688.com/?tracelog="
            f"{trace_value}"
        )
        warm_page = _buyer_workspace_page(url=raw_url)
        warm_detection = await inspect_1688_auth_page(
            warm_page,
            auth_flow_started=True,
        )
        assert warm_detection.status == "connected"
        assert warm_detection.cold_workspace_target is not None

        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=512,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        accepted = await broker._apply_page_detection(
            runtime,
            detection=warm_detection,
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )
        assert accepted is True
        assert runtime.status == "waiting"
        assert runtime.cold_verification_requested is True
        runtime.task = asyncio.current_task()
        broker._runtimes[runtime.auth_session_id] = runtime

        cold_page = (
            _buyer_workspace_page(url=raw_url)
            if strict_cold_evidence
            else FakeAuthPage(
                body_text="authenticated-looking shell",
                title_text="1688",
                cookies=[{"name": "tracknick", "value": "hint-only"}],
            )
        )
        cold_page.url = raw_url
        context_opens = 0
        connected_transitions = 0

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal context_opens
            context_opens += 1
            try:
                yield FakeAuthContext(cold_page)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def guarded(_runtime, transition, *_args, **_kwargs):
            nonlocal connected_transitions
            if transition is broker_module.mark_auth_session_connected:
                connected_transitions += 1
            return SimpleNamespace(applied=True)

        monkeypatch.setattr(
            broker_module,
            "open_persistent_1688_context_for_profile",
            fake_context,
        )
        monkeypatch.setattr(broker, "_guarded_transition", guarded)

        assert connected_transitions == 0
        await broker._cold_verify_and_persist(runtime)

        assert context_opens == 1
        assert not any(action.startswith("reload") for action in cold_page.actions)
        assert not any(action.startswith("goto:") for action in cold_page.actions)
        if strict_cold_evidence:
            assert connected_transitions == 1
            assert runtime.status == "connected"
            assert runtime.login_detection_reason == "cold_verification_succeeded"
        else:
            assert connected_transitions == 0
            assert runtime.status == "workspace_verification_pending"
            assert runtime.login_detection_reason == "cold_verification_pending"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "expected_rule", "expected_normalization"),
    [
        ("/home", "buyer_workspace_home", "unchanged"),
        ("/home/", "buyer_workspace_home", "trailing_slash_normalized"),
        (
            "/home/page/index.htm",
            "buyer_workspace_home_page_index",
            "unchanged",
        ),
        (
            "/HOME/PAGE/INDEX.HTM",
            "buyer_workspace_home_page_index",
            "case_normalized",
        ),
        (
            "//home//page//index.htm",
            "buyer_workspace_home_page_index",
            "repeated_slash_normalized",
        ),
        (
            "/home/page/%69ndex.htm",
            "buyer_workspace_home_page_index",
            "percent_decoded_static",
        ),
        (
            "/HOME//page/%69ndex.htm/",
            "buyer_workspace_home_page_index",
            "combined_safe_normalization",
        ),
    ],
)
def test_shared_buyer_workspace_path_rule_matches_cold_validator(
    path: str,
    expected_rule: str,
    expected_normalization: str,
) -> None:
    url = f"https://work.1688.com{path}?spm=workspace.navigation"

    metadata = broker_module._safe_auth_url_metadata(url)
    target, status_category = broker_module._validated_cold_workspace_target(url)

    assert metadata["path_category"] == "buyer_workspace"
    assert metadata["workspace_path_rule_category"] == expected_rule
    assert (
        metadata["workspace_path_normalization_category"]
        == expected_normalization
    )
    assert status_category == "accepted"
    assert target is not None
    assert target.workspace_path_rule_category == expected_rule
    assert target.workspace_path_normalization_category == expected_normalization


@pytest.mark.parametrize(
    ("path", "expected_path_category"),
    [
        ("/inventory", "unapproved_workspace_route"),
        ("/home/page/dashboard.htm", "unapproved_workspace_route"),
        ("/home/page/account-123/index.htm", "unapproved_workspace_route"),
        ("/home/page/123456.htm", "unapproved_workspace_route"),
        ("/en/home/page/index.htm", "unapproved_workspace_route"),
        ("/home%2Fpage/index.htm", "unapproved_workspace_route"),
        ("/home/page/../index.htm", "unapproved_workspace_route"),
        ("/error/404.htm", "workspace_error"),
        ("/home/page/404.htm", "workspace_error"),
    ],
)
def test_shared_buyer_workspace_path_rule_rejects_dynamic_or_error_routes(
    path: str,
    expected_path_category: str,
) -> None:
    url = f"https://work.1688.com{path}?spm=workspace.navigation"

    metadata = broker_module._safe_auth_url_metadata(url)
    target, status_category = broker_module._validated_cold_workspace_target(url)

    assert metadata["path_category"] == expected_path_category
    assert metadata["workspace_path_rule_category"] in {
        "unapproved_workspace_route",
        "workspace_error",
    }
    assert target is None
    assert status_category == "rejected_unapproved_path"


@pytest.mark.parametrize(
    ("query", "expected_status_category"),
    [
        ("unexpected=private-placeholder", "rejected_unknown_query"),
        ("auth_token=private-placeholder", "rejected_sensitive_query"),
        ("spm=https%3A%2F%2Fprivate.invalid", "rejected_sensitive_query_value"),
        ("spm=workspace.navigation&spm=second", "rejected_duplicate_query"),
        ("spm", "rejected_malformed_query"),
    ],
    ids=[
        "unknown-key",
        "sensitive-key",
        "sensitive-value",
        "duplicate-key",
        "malformed-query",
    ],
)
def test_cold_workspace_target_rejects_unknown_or_sensitive_query(
    query: str,
    expected_status_category: str,
) -> None:
    target, status_category = broker_module._validated_cold_workspace_target(
        f"https://work.1688.com/home/page/index.htm?{query}"
    )

    assert target is None
    assert status_category == expected_status_category


def test_cold_workspace_about_blank_navigates_once_without_reload(
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        target, status_category = broker_module._validated_cold_workspace_target(
            "https://work.1688.com/home/page/index.htm?spm=workspace.navigation"
        )
        assert status_category == "accepted"
        assert target is not None
        page = _buyer_workspace_page(goto_response_status=200)
        page.url = "about:blank"
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=502,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        result = await broker_module._prepare_cold_workspace_entry(
            runtime,
            page,
            target,
        )

        assert result.pending_reason is None
        assert sum(action.startswith("goto:") for action in page.actions) == 1
        assert not any(action.startswith("reload") for action in page.actions)
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert '"event":"cold_workspace_about_blank_detected"' in logs
        assert '"event":"cold_workspace_initial_navigation_started"' in logs
        assert '"event":"cold_workspace_initial_navigation_completed"' in logs
        assert "workspace.navigation" not in logs
        assert "https://" not in logs

    asyncio.run(run())


def test_cold_workspace_restored_normalized_target_performs_zero_navigation(
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        target, status_category = broker_module._validated_cold_workspace_target(
            "https://work.1688.com/HOME//page/%69ndex.htm/"
            "?spm=workspace.navigation"
        )
        assert status_category == "accepted"
        assert target is not None
        page = _buyer_workspace_page(
            url=(
                "https://work.1688.com/home/page/index.htm"
                "?spm=workspace.navigation"
            )
        )
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=504,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        result = await broker_module._prepare_cold_workspace_entry(
            runtime,
            page,
            target,
        )

        assert result.pending_reason is None
        assert not any(action.startswith("goto:") for action in page.actions)
        assert not any(action.startswith("reload") for action in page.actions)
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert '"event":"cold_workspace_navigation_suppressed"' in logs
        assert '"status_category":"already_at_validated_target"' in logs
        assert '"workspace_path_rule_category":"buyer_workspace_home_page_index"' in logs
        assert "workspace.navigation" not in logs
        assert "https://" not in logs
        assert "%69" not in logs
        assert "index.htm" not in logs

    asyncio.run(run())


def test_cold_workspace_about_blank_after_navigation_cannot_use_cookie_hints(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        target, _ = broker_module._validated_cold_workspace_target(
            "https://work.1688.com/home/page/index.htm"
        )
        assert target is not None
        page = _buyer_workspace_page(
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            goto_response_status=200,
            goto_final_url="about:blank",
        )
        page.url = "about:blank"
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=503,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        result = await broker_module._prepare_cold_workspace_entry(
            runtime,
            page,
            target,
        )
        inspection = broker_module._cold_workspace_pending_inspection(
            page,
            reason=result.pending_reason or "unexpected",
        )
        direct_detection = await inspect_1688_auth_page(
            page,
            auth_flow_started=True,
        )

        assert result.pending_reason == "cold_workspace_about_blank_detected"
        assert inspection.detection.status == "workspace_verification_pending"
        assert direct_detection.status != "connected"
        assert sum(action.startswith("goto:") for action in page.actions) == 1

    asyncio.run(run())


def test_cold_workspace_404_is_pending_and_never_retries(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        target, _ = broker_module._validated_cold_workspace_target(
            "https://work.1688.com/home/page/index.htm?spm=workspace.navigation"
        )
        assert target is not None
        page = FakeAuthPage(
            body_text="authenticated-looking shell",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            goto_response_status=404,
            goto_final_url="https://work.1688.com/error/404.htm",
        )
        context_opens = 0

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal context_opens
            context_opens += 1
            try:
                yield FakeAuthContext(page)
            finally:
                _finish_strict_shutdown(strict_close_result)

        monkeypatch.setattr(
            broker_module,
            "open_persistent_1688_context_for_profile",
            fake_context,
        )
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=504,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            cold_verification_requested=True,
            cold_workspace_target=target,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def still_current(*_args, **_kwargs):
            return SimpleNamespace(applied=True)

        monkeypatch.setattr(broker, "_guarded_transition", still_current)

        await broker._cold_verify_and_persist(runtime)

        assert context_opens == 1
        assert len(broker._runtimes) == 1
        assert runtime.status == "workspace_verification_pending"
        assert runtime.login_detection_reason == "cold_workspace_entry_invalid"
        assert runtime.cold_verification_requested is False
        assert runtime.cold_workspace_target is None
        assert sum(action.startswith("goto:") for action in page.actions) == 1
        assert not any(action.startswith("reload") for action in page.actions)
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert '"event":"cold_workspace_entry_invalid"' in logs
        assert '"response_status_category":"http_404"' in logs
        assert "workspace.navigation" not in logs
        assert "https://" not in logs

    asyncio.run(run())


def test_duplicate_cold_verification_run_is_suppressed(tmp_path: Path) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=413,
            telegram_user_id=42,
            profile_dir=tmp_path / "client_42",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def claimed(_runtime) -> None:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()

        broker._cold_verify_and_persist_claimed = claimed  # type: ignore[method-assign]
        first = asyncio.create_task(broker._cold_verify_and_persist(runtime))
        await asyncio.wait_for(entered.wait(), timeout=1)
        await broker._cold_verify_and_persist(runtime)
        assert calls == 1
        assert runtime.cold_verification_in_progress is True
        release.set()
        await first
        assert runtime.cold_verification_in_progress is False

    asyncio.run(run())


def test_manual_check_during_cold_verification_only_returns_pending(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        page = FakeAuthPage(body_text="must not be inspected")
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=401,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            task=task,
            page=page,
            login_detection_reason="cold_verification_pending",
            cold_verification_requested=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def no_processes(_user_id: int):
            return ()

        async def forbidden_inspection(*_args, **_kwargs):
            raise AssertionError("manual check inspected a closing or cold context")

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker_module, "_inspect_auth_context_pages", forbidden_inspection)
        monkeypatch.setattr(broker, "_guarded_transition", current)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )
        try:
            status = await broker.check_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting"
        assert status.login_detection_reason == "cold_verification_pending"
        assert page.actions == []

    asyncio.run(run())


def test_cancellation_during_cold_start_releases_contexts_profile_and_lease(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_dir = tmp_path / "profiles" / "client_42"
        profile_dir.mkdir(parents=True)
        cookie_marker = profile_dir / "Cookies"
        cookie_marker.write_text("keep", encoding="utf-8")
        cold_started = asyncio.Event()
        never_finish = asyncio.Event()
        warm_page = FakeAuthPage()

        class BlockingColdPage(FakeAuthPage):
            async def goto(self, url: str, **_kwargs) -> None:
                self.url = url
                cold_started.set()
                await never_finish.wait()

        cold_page = BlockingColdPage(
            body_text=(
                "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
            ),
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
        )
        contexts = iter((FakeAuthContext(warm_page), FakeAuthContext(cold_page)))
        closed_contexts = 0
        cleanup_calls = 0
        connected_writes = []

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                self.held = False

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            return lease

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal closed_contexts
            assert lease.held is True
            try:
                yield next(contexts)
            finally:
                closed_contexts += 1
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_profile_dir: Path):
            nonlocal cleanup_calls
            assert lease.held is True
            cleanup_calls += 1
            return SimpleNamespace(final_busy=False)

        async def warm_candidate(page, **_kwargs):
            assert page is warm_page
            return AuthPageDetection(
                "connected",
                "https://work.1688.com/home",
                False,
                False,
                "authenticated_navigation_found",
            )

        async def forbidden_connected_write(*args, **kwargs):
            connected_writes.append((args, kwargs))

        monkeypatch.setattr(broker_module, "acquire_1688_browser_profile_lock", fake_acquire)
        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", warm_candidate)
        monkeypatch.setattr(broker_module, "mark_auth_session_connected", forbidden_connected_write)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        monkeypatch.setattr(broker, "cleanup_profile_runtime", fake_cleanup)
        runtime = broker_module._AuthBrowserRuntime(
            402,
            42,
            profile_dir,
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        runtime.task = asyncio.create_task(broker._run(runtime))

        await asyncio.wait_for(cold_started.wait(), timeout=1)
        await broker.shutdown()

        assert connected_writes == []
        assert closed_contexts == 2
        assert cleanup_calls == 2
        assert lease.held is False
        assert cookie_marker.read_text(encoding="utf-8") == "keep"
        assert runtime.auth_session_id not in broker._runtimes

    asyncio.run(run())


@pytest.mark.parametrize("invalidated_as", ["revoked", "deleted", "superseded"])
def test_invalidated_session_cannot_complete_cold_connected(
    monkeypatch,
    tmp_path: Path,
    invalidated_as: str,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / f"profiles_{invalidated_as}"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, f"{invalidated_as}.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        warm_page = FakeAuthPage()
        cold_page = _buyer_workspace_page()
        contexts = iter((FakeAuthContext(warm_page), FakeAuthContext(cold_page)))
        opened = 0
        newer_session_id: int | None = None
        connected_writes = []

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal opened, newer_session_id
            opened += 1
            try:
                yield next(contexts)
            finally:
                if opened == 2:
                    if invalidated_as == "revoked":
                        await session_module.revoke_user_1688_auth_sessions(42)
                    elif invalidated_as == "deleted":
                        async with Session() as db_session:
                            record = await db_session.get(
                                User1688AuthSession,
                                consumed.session.id,
                            )
                            assert record is not None
                            await db_session.delete(record)
                            await db_session.commit()
                    else:
                        async with Session() as db_session:
                            newer = await create_user_1688_auth_session(42, session=db_session)
                            await db_session.commit()
                        consumed_newer = await consume_user_1688_auth_session_token(newer.raw_token)
                        assert consumed_newer.session is not None
                        newer_session_id = consumed_newer.session.id
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        original_inspect = broker_module.inspect_1688_auth_page

        async def warm_candidate(page, **kwargs):
            if page is warm_page:
                return AuthPageDetection(
                    "connected",
                    "https://work.1688.com/home",
                    False,
                    False,
                    "authenticated_navigation_found",
                )
            return await original_inspect(page, **kwargs)

        async def forbidden_connected_write(*args, **kwargs):
            connected_writes.append((args, kwargs))

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", warm_candidate)
        monkeypatch.setattr(broker_module, "mark_auth_session_connected", forbidden_connected_write)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert connected_writes == []
        assert status.status == "failed"
        assert status.login_detection_reason == "auth_session_no_longer_active"
        async with Session() as db_session:
            old_record = await db_session.get(User1688AuthSession, consumed.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
            newer_record = (
                await db_session.get(User1688AuthSession, newer_session_id)
                if newer_session_id is not None
                else None
            )
        assert old_record is None or old_record.status != User1688AuthSessionStatus.CONNECTED.value
        assert newer_record is None or newer_record.status != User1688AuthSessionStatus.CONNECTED.value
        assert user_session is not None
        assert user_session.auth_status != User1688AuthStatus.CONNECTED.value
        await engine.dispose()

    asyncio.run(run())


def test_auth_browser_polling_detects_connected_second_page(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_second_page.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        login_page = FakeAuthPage(body_text="public tab")
        connected_page = _buyer_workspace_page()
        cold_page = _buyer_workspace_page()
        contexts = iter(
            (FakeAuthContext(login_page, connected_page), FakeAuthContext(cold_page))
        )

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            try:
                yield next(contexts)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        async def complete_login(_seconds: float) -> None:
            login_page.url = "about:blank"

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=complete_login)

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert status.status == "workspace_verification_pending"
        assert status.current_url == connected_page.url
        assert status.login_detection_reason == "production_uc_verification_required"
        assert "screenshot" in connected_page.actions
        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        await engine.dispose()

    asyncio.run(run())


def test_login_ui_is_waiting_for_scan_not_connected() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 "
                "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7 \u626b\u7801\u767b\u5f55"
            ),
            cookies=[{"name": "cookie2", "value": "must-not-override-login-ui"}],
        )
        page.url = "https://login.1688.com/member/signin.htm"

        assert await detect_1688_auth_page_state(page) == "waiting_for_scan"

    asyncio.run(run())


@pytest.mark.parametrize("cookie_name", ["cookie2", "sgcookie"])
def test_cookie_only_non_login_page_is_not_connected(cookie_name: str) -> None:
    async def run() -> None:
        page = FakeAuthPage(cookies=[{"name": cookie_name, "value": "hint-only"}])
        page.url = "https://detail.1688.com/offer/123.html"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == "authenticated_cookie_hint_only"

    asyncio.run(run())


@pytest.mark.parametrize("cookie_name", ["_nk_", "tracknick", "unb"])
def test_strong_cookie_only_page_is_not_connected(cookie_name: str) -> None:
    async def run() -> None:
        page = FakeAuthPage(cookies=[{"name": cookie_name, "value": "hint-only"}])
        page.url = "https://www.1688.com/"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == "authenticated_cookie_hint_only"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "reason"),
    [
        ("\u767b\u5f55\u6210\u529f", "auth_success_hint_only"),
        ("\u6b22\u8fce\u60a8", "auth_success_hint_only"),
        ("\u4e70\u5bb6\u4e2d\u5fc3 \u6d88\u606f\u4e2d\u5fc3", "authenticated_navigation_hint_only"),
    ],
    ids=["login-success", "welcome", "generic-homepage-navigation"],
)
def test_generic_success_or_homepage_text_is_not_connected(
    body_text: str,
    reason: str,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text=body_text)
        page.url = "https://www.1688.com/"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == reason

    asyncio.run(run())


@pytest.mark.parametrize(
    "marker",
    [
        "\u767b\u5f55\u67e5\u770b\u66f4\u591a\u4f18\u60e0",
        "\u767b\u5f55\u540e\u67e5\u770b",
        "\u8bf7\u5148\u767b\u5f55",
        "\u7acb\u5373\u767b\u5f55",
    ],
)
def test_login_required_ui_overrides_cookies_and_positive_text(marker: str) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                f"{marker} \u767b\u5f55\u6210\u529f \u6b22\u8fce\u60a8 "
                "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            ),
            cookies=[{"name": "tracknick", "value": "hint-only"}],
        )
        page.url = "https://work.1688.com/home"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == "login_required_ui_visible"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("negative_text", "negative_url", "expected_status", "expected_reason"),
    [
        ("\u626b\u7801\u767b\u5f55", "https://login.1688.com/", "waiting_for_scan", "login_form_visible"),
        ("\u626b\u63cf\u6210\u529f", "https://login.1688.com/", "waiting_for_phone_confirm", "qr_scanned_waiting_phone_confirmation"),
        ("\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55", "https://login.1688.com/", "waiting_for_phone_confirm", "qr_scanned_waiting_phone_confirmation"),
        ("\u4e8c\u7ef4\u7801\u5df2\u5931\u6548", "https://login.1688.com/", "waiting_for_scan", "qr_expired"),
        ("\u65fa\u65fa \u8054\u7cfb\u4eba \u53d1\u9001", "https://login.1688.com/", "waiting_for_scan", "login_form_visible"),
    ],
    ids=["qr-ui", "scanned", "phone-confirmation", "expired-qr", "login-url"],
)
def test_negative_page_overrides_authenticated_other_tab(
    negative_text: str,
    negative_url: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    async def run() -> None:
        negative_page = FakeAuthPage(
            body_text=(
                f"{negative_text} \u767b\u5f55\u6210\u529f \u6b22\u8fce\u60a8 "
                "\u9000\u51fa\u767b\u5f55 \u4e70\u5bb6\u4e2d\u5fc3"
            ),
            cookies=[{"name": "_nk_", "value": "hint-only"}],
        )
        negative_page.url = negative_url
        chat_page = FakeAuthPage(body_text="\u65fa\u65fa \u8054\u7cfb\u4eba \u53d1\u9001")
        chat_page.url = "https://air.1688.com/def_cbu_web_im/index.htm"
        FakeAuthContext(negative_page, chat_page)

        inspection = await broker_module._inspect_auth_context_pages(
            chat_page,
            auth_flow_started=True,
        )

        assert inspection.page is negative_page
        assert inspection.detection.status == expected_status
        assert inspection.detection.reason == expected_reason

    asyncio.run(run())


def test_authenticated_chat_page_without_negative_ui_is_connected() -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="\u65fa\u65fa \u8054\u7cfb\u4eba \u53d1\u9001")
        page.url = "https://air.1688.com/def_cbu_web_im/index.htm"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "connected"
        assert detection.reason == "authenticated_page_found"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "url"),
    [
        ("\u9000\u51fa\u767b\u5f55", "https://www.1688.com/"),
        (
            "\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 "
            "\u6211\u7684\u8ba2\u5355",
            "https://work.1688.com/home",
        ),
    ],
    ids=["logout", "account-center"],
)
def test_authenticated_account_ui_without_negative_ui_is_connected(
    body_text: str,
    url: str,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=body_text,
            title_text=(
                "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0"
                if url == "https://work.1688.com/home"
                else "1688"
            ),
        )
        page.url = url

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "connected"
        assert detection.reason == (
            "work_1688_buyer_workspace_authenticated"
            if url == "https://work.1688.com/home"
            else "authenticated_navigation_found"
        )

    asyncio.run(run())


def test_work_1688_buyer_workspace_requires_multiple_independent_markers() -> None:
    async def run() -> None:
        workspace = _buyer_workspace_page(
            cookies=[{"name": "tracknick", "value": "hint-only"}]
        )

        detection = await inspect_1688_auth_page(workspace)

        assert detection.status == "connected"
        assert detection.reason == "work_1688_buyer_workspace_authenticated"
        assert detection.url_host_category == "work_1688"
        assert detection.title_category == "buyer_workspace"
        assert "buyer_workspace_title" in detection.positive_evidence
        assert "authenticated_top_navigation" in detection.positive_evidence
        assert "buyer_order_dashboard" in detection.positive_evidence

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "title_text", "cookies", "expected_reason"),
    [
        ("", "1688", None, "authenticated_state_not_found"),
        ("", "1688", [{"name": "tracknick", "value": "hint-only"}], "authenticated_cookie_hint_only"),
        ("", "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0", None, "authenticated_state_not_found"),
    ],
    ids=["url-alone", "cookie-alone", "title-alone"],
)
def test_work_1688_workspace_weak_evidence_is_rejected(
    body_text: str,
    title_text: str,
    cookies,
    expected_reason: str,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=body_text,
            title_text=title_text,
            cookies=cookies,
        )
        page.url = "https://work.1688.com/home"

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == expected_reason

    asyncio.run(run())


def test_workspace_stabilization_waits_for_ready_state_and_strong_markers() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            ready_state="loading",
            body_child_count=2,
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def stabilize(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                page.ready_state = "complete"
                page.main_content_present = True
                page.body_child_count = 20
                page.body_text = (
                    "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                    "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
                )

        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            sleep=stabilize,
        )

        assert inspection.detection.status == "connected"
        assert (
            inspection.detection.reason
            == "work_1688_buyer_workspace_authenticated"
        )
        assert sleeps == [2.0, 2.0]
        assert max(
            surface.inspection_attempt
            for surface in inspection.surface_classifications
        ) == 3
        final_surface = inspection.surface_classifications[-1]
        assert final_surface.rendering.document_ready_state == "complete"
        assert final_surface.rendering.visible_content_region == "main_content_present"
        assert final_surface.rendering.authenticated_navigation_marker_count == 1
        assert final_surface.rendering.order_dashboard_marker_count == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    (
        "body_text",
        "body_child_count",
        "header_present",
        "expected_region",
        "expected_text_bucket",
    ),
    [
        ("1688 header", 2, True, "header_only", "very_low"),
        ("", 0, False, "blank", "empty"),
    ],
    ids=["header-only", "blank-body"],
)
def test_workspace_stabilization_times_out_to_explicit_pending_state(
    body_text: str,
    body_child_count: int,
    header_present: bool,
    expected_region: str,
    expected_text_bucket: str,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=body_text,
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            ready_state="complete",
            body_child_count=body_child_count,
            header_present=header_present,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def no_change(seconds: float) -> None:
            sleeps.append(seconds)

        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            sleep=no_change,
        )

        assert inspection.detection.status == "workspace_verification_pending"
        assert (
            inspection.detection.reason
            == "work_1688_workspace_incomplete_or_unconfirmed"
        )
        assert sleeps == [2.0] * 6
        assert max(
            surface.inspection_attempt
            for surface in inspection.surface_classifications
        ) == 7
        final_surface = inspection.surface_classifications[-1]
        assert final_surface.elapsed_time_bucket == "10_to_15_seconds"
        assert final_surface.rendering.document_ready_state == "complete"
        assert final_surface.rendering.visible_content_region == expected_region
        assert (
            final_surface.rendering.visible_body_text_length_bucket
            == expected_text_bucket
        )
        assert (
            final_surface.rendering.buyer_workspace_title_heading_marker_count
            == 1
        )
        assert final_surface.rendering.authenticated_account_avatar_marker_count == 0
        assert final_surface.rendering.authenticated_navigation_marker_count == 0
        assert final_surface.rendering.order_dashboard_marker_count == 0

    asyncio.run(run())


def test_workspace_stabilization_revalidates_before_and_after_each_wait() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []
        revalidations = 0

        async def revalidate() -> bool:
            nonlocal revalidations
            revalidations += 1
            return revalidations < 3

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        with pytest.raises(broker_module._AuthWorkspaceStabilizationStopped):
            await broker_module._inspect_auth_context_pages(
                page,
                auth_flow_started=True,
                sleep=bounded_sleep,
                revalidate_stabilization=revalidate,
            )

        assert revalidations == 3
        assert sleeps == [2.0]

    asyncio.run(run())


def test_workspace_stabilization_reacquires_replaced_descendant_frame() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            frames=(FakeAuthFrame(),),
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)

        async def replace_frame(_seconds: float) -> None:
            replacement = FakeAuthFrame(
                url="https://work.1688.com/home",
                body_text=(
                    "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                    "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
                ),
                body_child_count=20,
                main_content_present=True,
            )
            page.frames = [replacement]

        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            sleep=replace_frame,
        )

        assert inspection.detection.status == "connected"
        assert (
            inspection.detection.reason
            == "work_1688_buyer_workspace_authenticated"
        )
        assert any(
            surface.surface_type == "frame"
            and surface.inspection_attempt == 2
            and surface.page_or_frame_replacement_observed
            for surface in inspection.surface_classifications
        )

    asyncio.run(run())


def test_workspace_stabilization_stops_when_captcha_appears() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def show_captcha(seconds: float) -> None:
            sleeps.append(seconds)
            page.body_text = "\u8bf7\u62d6\u52a8\u6ed1\u5757"

        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            sleep=show_captcha,
        )

        assert inspection.detection.status == "security_verification_required"
        assert sleeps == [2.0]
        assert "text_slider_captcha" in inspection.detection.challenge_evidence
        assert (
            inspection.surface_classifications[-1]
            .rendering.login_challenge_marker_categories
            == ("slider",)
        )

    asyncio.run(run())


def test_complete_workspace_skips_recovery_reload(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = _buyer_workspace_page(
            url=(
                "https://work.1688.com/"
                "?tracelog=login_target_is_blank_1688"
            )
        )
        FakeAuthContext(page)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        runtime, keep_active, task = await _install_active_workspace_runtime(
            broker,
            page,
            tmp_path,
            monkeypatch,
            auth_session_id=6601,
        )
        try:
            inspection = await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=False,
            )
        finally:
            keep_active.set()
            await task

        assert inspection.detection.status == "connected"
        assert page.actions.count("reload") == 0
        assert runtime.workspace_recovery_reload_attempted is False

    asyncio.run(run())


def test_incomplete_workspace_reloads_once_after_exhaustion_then_requests_cold(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        exact_url = (
            "https://work.1688.com/"
            "?tracelog=login_target_is_blank_1688"
        )
        sleeps: list[float] = []
        reload_after_sleep_counts: list[int] = []

        def complete_workspace(reloaded_page: FakeAuthPage) -> None:
            reload_after_sleep_counts.append(len(sleeps))
            assert reloaded_page.url == exact_url
            reloaded_page.body_text = (
                "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
            )
            reloaded_page.body_child_count = 30
            reloaded_page.main_content_present = True

        page = FakeAuthPage(
            body_text="",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "private-cookie"}],
            ready_state="complete",
            body_child_count=20,
            main_content_present=False,
            reload_callback=complete_workspace,
        )
        page.url = exact_url
        FakeAuthContext(page)

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        broker = User1688AuthBrowserBroker(sleep=bounded_sleep)
        runtime, keep_active, task = await _install_active_workspace_runtime(
            broker,
            page,
            tmp_path,
            monkeypatch,
            auth_session_id=6602,
        )

        async def connected_write_is_forbidden(*_args, **_kwargs):
            raise AssertionError("warm inspection must not persist connected")

        monkeypatch.setattr(
            broker_module,
            "mark_auth_session_connected",
            connected_write_is_forbidden,
        )
        try:
            inspection = await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=False,
            )
            authenticated_candidate = await broker._apply_page_detection(
                runtime,
                detection=inspection.detection,
                screenshot_png=inspection.screenshot_png,
                qr_expired=inspection.qr_expired,
                pages_count=inspection.pages_count,
            )
        finally:
            keep_active.set()
            await task

        assert reload_after_sleep_counts == [6]
        assert sleeps == [2.0] * 6
        assert page.actions.count("reload") == 1
        assert page.reload_kwargs == [
            {"wait_until": "domcontentloaded", "timeout": 45_000}
        ]
        assert not any(action.startswith("goto:") for action in page.actions)
        assert page.url == exact_url
        assert inspection.detection.status == "connected"
        assert (
            inspection.detection.reason
            == "work_1688_buyer_workspace_authenticated"
        )
        assert max(
            surface.inspection_attempt
            for surface in inspection.surface_classifications
        ) == 1
        assert authenticated_candidate is True
        assert runtime.status == "waiting"
        assert runtime.cold_verification_requested is True
        assert runtime.workspace_recovery_reload_attempted is True
        assert "tracelog" not in str(runtime.current_url or "")
        assert runtime.cold_workspace_target is not None
        assert runtime.cold_workspace_target.url == exact_url

        diagnostic_logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        for event in (
            "workspace_recovery_reload_eligible",
            "workspace_recovery_reload_started",
            "workspace_recovery_reload_completed",
        ):
            assert f'"event":"{event}"' in diagnostic_logs
        assert '"route_category":"buyer_workspace_root_blank_login_trace"' in diagnostic_logs
        assert '"reload_attempt_count_category":"one"' in diagnostic_logs
        for forbidden in (
            exact_url,
            "login_target_is_blank_1688",
            "private-cookie",
            "tracelog=",
        ):
            assert forbidden not in diagnostic_logs

    asyncio.run(run())


def test_incomplete_workspace_after_reload_stays_pending_and_manual_check_deduplicates(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        exact_url = (
            "https://work.1688.com/"
            "?tracelog=login_target_is_blank_1688"
        )
        page = FakeAuthPage(
            body_text="",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            ready_state="complete",
            body_child_count=20,
            main_content_present=False,
            reload_available=True,
        )
        page.url = exact_url
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        broker = User1688AuthBrowserBroker(sleep=bounded_sleep)
        runtime, keep_active, task = await _install_active_workspace_runtime(
            broker,
            page,
            tmp_path,
            monkeypatch,
            auth_session_id=6603,
        )

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            public_id="private-session-identifier",
            profile_dir=str(runtime.profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            automatic_inspection = await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=False,
            )
            await broker._apply_page_detection(
                runtime,
                detection=automatic_inspection.detection,
                screenshot_png=automatic_inspection.screenshot_png,
                qr_expired=automatic_inspection.qr_expired,
                pages_count=automatic_inspection.pages_count,
            )
            manual_status = await broker.check_workspace_for_session(session)
        finally:
            keep_active.set()
            await task

        assert automatic_inspection.detection.status == "workspace_verification_pending"
        assert manual_status.status == "workspace_verification_pending"
        assert page.actions.count("reload") == 1
        assert sleeps == [2.0] * 18
        assert runtime.workspace_recovery_reload_attempted is True
        assert runtime.cold_verification_requested is False
        assert runtime.cold_workspace_target is None
        assert not any(action.startswith("goto:") for action in page.actions)

    asyncio.run(run())


def test_workspace_recovery_reload_exception_fails_closed_without_loop(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        page = FakeAuthPage(
            body_text="",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "private-cookie"}],
            ready_state="complete",
            body_child_count=20,
            reload_error=RuntimeError(
                "private reload https://work.1688.com/?tracelog=private-value"
            ),
        )
        page.url = (
            "https://work.1688.com/"
            "?tracelog=login_target_is_blank_1688"
        )
        FakeAuthContext(page)
        sleeps: list[float] = []

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        broker = User1688AuthBrowserBroker(sleep=bounded_sleep)
        runtime, keep_active, task = await _install_active_workspace_runtime(
            broker,
            page,
            tmp_path,
            monkeypatch,
            auth_session_id=6604,
        )
        try:
            first = await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=False,
            )
            second = await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=False,
            )
        finally:
            keep_active.set()
            await task

        assert first.detection.status == "workspace_verification_pending"
        assert second.detection.status == "workspace_verification_pending"
        assert page.actions.count("reload") == 1
        assert sleeps == [2.0] * 12
        assert runtime.workspace_recovery_reload_attempted is True
        assert runtime.cold_verification_requested is False
        diagnostic_logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        assert '"event":"workspace_recovery_reload_failed"' in diagnostic_logs
        assert '"event":"workspace_recovery_reload_suppressed"' in diagnostic_logs
        assert '"reason_category":"reload_exception"' in diagnostic_logs
        assert '"reason_category":"reload_already_attempted"' in diagnostic_logs
        assert "private reload" not in diagnostic_logs
        assert "private-value" not in diagnostic_logs
        assert "https://work.1688.com" not in diagnostic_logs

    asyncio.run(run())


@pytest.mark.parametrize(
    ("case", "url", "body_text", "title_text", "cookies", "qr_scanned_seen"),
    [
        (
            "qr",
            "https://login.1688.com/member/signin.htm",
            "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u7801\u767b\u5f55",
            "1688 login",
            None,
            False,
        ),
        (
            "login-form",
            "https://login.1688.com/member/signin.htm",
            "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55",
            "1688 login",
            None,
            False,
        ),
        (
            "expired-qr",
            "https://login.1688.com/member/signin.htm",
            "\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u5237\u65b0\u4e8c\u7ef4\u7801",
            "1688 login",
            None,
            False,
        ),
        (
            "phone-confirmation",
            "https://login.1688.com/member/signin.htm",
            "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55",
            "1688 login",
            None,
            True,
        ),
        (
            "email-challenge",
            "https://login.1688.com/member/signin.htm",
            _EMAIL_CHALLENGE_BODY,
            "1688 login",
            None,
            False,
        ),
        (
            "captcha",
            "https://work.1688.com/"
            "?tracelog=login_target_is_blank_1688",
            "\u8bf7\u62d6\u52a8\u6ed1\u5757",
            "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
        (
            "workspace-error",
            "https://work.1688.com/error/404.htm",
            "",
            "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
        (
            "unapproved-route",
            "https://work.1688.com/private/identifier-route",
            "",
            "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
        (
            "queryless-root",
            "https://work.1688.com/",
            "",
            "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
        (
            "arbitrary-underscore-trace",
            "https://work.1688.com/?tracelog=arbitrary_private_value",
            "",
            "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
        (
            "cookies-only-generic",
            "https://www.1688.com/",
            "",
            "1688",
            [{"name": "tracknick", "value": "hint-only"}],
            False,
        ),
    ],
)
def test_workspace_recovery_ineligible_surfaces_never_reload(
    case: str,
    url: str,
    body_text: str,
    title_text: str,
    cookies,
    qr_scanned_seen: bool,
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=body_text,
            title_text=title_text,
            cookies=cookies,
            ready_state="complete",
            body_child_count=20,
        )
        page.url = url
        FakeAuthContext(page)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        runtime, keep_active, task = await _install_active_workspace_runtime(
            broker,
            page,
            tmp_path,
            monkeypatch,
            auth_session_id=6700,
        )
        runtime.qr_scanned_seen = qr_scanned_seen
        try:
            await broker._inspect_runtime_context(
                runtime,
                page,
                auth_flow_started=True,
                qr_scanned_seen=qr_scanned_seen,
            )
        finally:
            keep_active.set()
            await task

        assert page.actions.count("reload") == 0, case
        assert runtime.workspace_recovery_reload_attempted is False, case
        assert runtime.cold_verification_requested is False, case

    asyncio.run(run())


def test_work_1688_workspace_rejects_non_https_host_evidence() -> None:
    async def run() -> None:
        page = _buyer_workspace_page(url="http://work.1688.com/home")

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "login_required"
        assert detection.reason == "authenticated_state_not_found"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("challenge_text", "expected_marker"),
    [
        ("\u8bf7\u62d6\u52a8\u6ed1\u5757", "text_slider_captcha"),
        ("\u77ed\u4fe1\u9a8c\u8bc1\u7801", "text_sms_verification"),
    ],
    ids=["captcha", "sms"],
)
def test_work_1688_buyer_workspace_yields_to_active_challenge(
    challenge_text: str,
    expected_marker: str,
) -> None:
    async def run() -> None:
        page = _buyer_workspace_page(
            body_text=(
                "\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 "
                f"\u6211\u7684\u8ba2\u5355 {challenge_text}"
            )
        )

        detection = await inspect_1688_auth_page(page)

        assert detection.status == "security_verification_required"
        assert detection.security_challenge_detected is True
        assert expected_marker in detection.challenge_evidence

    asyncio.run(run())


def test_buyer_workspace_outranks_unrelated_1688_plus_secondary_page() -> None:
    async def run() -> None:
        workspace = _buyer_workspace_page()
        secondary = FakeAuthPage(body_text="1688PLUS \u7acb\u5373\u767b\u5f55")
        secondary.url = "https://vip.1688.com/plus"
        FakeAuthContext(secondary, workspace)

        inspection = await broker_module._inspect_auth_context_pages(
            secondary,
            auth_flow_started=True,
        )

        assert inspection.page is workspace
        assert inspection.detection.status == "connected"
        assert (
            inspection.detection.reason
            == "work_1688_buyer_workspace_authenticated"
        )
        assert any(
            surface.host_category == "1688_plus"
            for surface in inspection.surface_classifications
        )

    asyncio.run(run())


def test_incomplete_workspace_outranks_unrelated_mindx_helper_page() -> None:
    async def run() -> None:
        helper = FakeAuthPage(
            body_text="1688 helper",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
        )
        helper.url = "https://mindx.1688.com/helper"
        workspace = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        workspace.url = "https://work.1688.com/home"
        FakeAuthContext(helper, workspace)

        inspection = await broker_module._inspect_auth_context_pages(
            helper,
            auth_flow_started=True,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert inspection.page is workspace
        assert inspection.detection.status == "workspace_verification_pending"
        assert (
            inspection.detection.reason
            == "work_1688_workspace_incomplete_or_unconfirmed"
        )

    asyncio.run(run())


def test_buyer_workspace_outranks_blank_and_helper_frames() -> None:
    async def run() -> None:
        workspace = _buyer_workspace_page(
            frames=(
                FakeAuthFrame(url="about:blank"),
                FakeAuthFrame(url="https://analytics.example.invalid/helper"),
            )
        )
        FakeAuthContext(workspace)

        inspection = await broker_module._inspect_auth_context_pages(
            workspace,
            auth_flow_started=True,
        )

        assert inspection.page is workspace
        assert inspection.detection.status == "connected"
        assert inspection.pages_count == 1
        assert [surface.surface_type for surface in inspection.surface_classifications] == [
            "page",
            "frame",
            "frame",
        ]

    asyncio.run(run())


def test_relevant_auth_page_challenge_outranks_buyer_workspace() -> None:
    async def run() -> None:
        workspace = _buyer_workspace_page()
        challenge = FakeAuthPage(body_text="\u4eba\u673a\u9a8c\u8bc1")
        challenge.url = "https://login.taobao.com/security/challenge"
        FakeAuthContext(workspace, challenge)

        inspection = await broker_module._inspect_auth_context_pages(
            workspace,
            auth_flow_started=True,
        )

        assert inspection.page is challenge
        assert inspection.detection.status == "security_verification_required"
        assert inspection.detection.security_challenge_detected is True

    asyncio.run(run())


def test_phone_binding_page_outranks_buyer_workspace() -> None:
    async def run() -> None:
        actions: list[str] = []
        workspace = _buyer_workspace_page()
        phone_binding = FakeAuthPage(
            body_text="\u7ed1\u5b9a\u624b\u673a",
            selector_locators=_phone_binding_locators(actions),
        )
        phone_binding.url = "https://passport.taobao.com/security/bind-mobile"
        FakeAuthContext(workspace, phone_binding)

        inspection = await broker_module._inspect_auth_context_pages(
            workspace,
            auth_flow_started=True,
        )

        assert inspection.page is phone_binding
        assert inspection.detection.status == "phone_binding_required"
        assert inspection.detection.security_challenge_detected is True
        assert "structural_phone_binding" in inspection.detection.challenge_evidence
        assert actions == []

    asyncio.run(run())


def test_qr_expired_detection_handles_1688_chinese_markers() -> None:
    async def run() -> None:
        expired = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u63cf\u6210\u529f "
                "\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u5237\u65b0\u4e8c\u7ef4\u7801"
            )
        )
        expired.url = "https://login.taobao.com/"
        active = FakeAuthPage(body_text="\u4f7f\u75281688/\u6dd8\u5b9dapp\u626b\u7801\u767b\u5f55")

        assert await detect_1688_qr_expired(expired) is True
        assert await detect_1688_qr_expired(active) is False
        detection = await inspect_1688_auth_page(expired, auth_flow_started=True)
        assert detection.status == "waiting_for_scan"
        assert detection.qr_scanned is False
        assert detection.phone_confirmation_pending is False
        assert detection.reason == "qr_expired"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "title_text", "url", "expected_status", "email_detected"),
    [
        (
            "\u5373\u5c06\u8fdb\u884c\u767b\u5f55\u9a8c\u8bc1\u64cd\u4f5c "
            "\u6b63\u5728\u68c0\u6d4b\u4f60\u7684\u5b89\u5168\u4ea7\u54c1 "
            "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1",
            "\u767b\u5f55\u9a8c\u8bc1",
            "https://login.taobao.com/security/verify",
            "security_verification_required",
            False,
        ),
        (
            "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
            "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1 "
            "\u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a",
            "\u90ae\u7bb1\u9a8c\u8bc1",
            "https://passport.taobao.com/account_check/email",
            "email_verification_required",
            True,
        ),
    ],
    ids=["security-inspection", "email-otp"],
)
def test_taobao_security_challenge_has_explicit_non_connected_status(
    body_text: str,
    title_text: str,
    url: str,
    expected_status: str,
    email_detected: bool,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=body_text,
            title_text=title_text,
            cookies=[{"name": "tracknick", "value": "cookie-hint-only"}],
        )
        page.url = url

        detection = await inspect_1688_auth_page(page, qr_scanned_seen=True)

        assert detection.status == expected_status
        assert detection.reason == expected_status
        assert detection.status not in {"connected", "waiting_for_phone_confirm"}
        assert detection.qr_scanned is True
        assert detection.phone_confirmation_pending is False
        assert detection.security_challenge_detected is True
        assert detection.email_challenge_detected is email_detected
        assert detection.challenge_evidence

    asyncio.run(run())


def test_email_challenge_uses_url_title_and_dom_evidence() -> None:
    async def run() -> None:
        otp_selector = broker_module._EMAIL_CHALLENGE_DOM_SELECTORS[1][1]
        page = FakeAuthPage(
            title_text="\u90ae\u7bb1\u9a8c\u8bc1",
            visible_selectors=(otp_selector,),
        )
        page.url = "https://passport.taobao.com/security/challenge"

        detection = await inspect_1688_auth_page(page, qr_scanned_seen=True)

        assert detection.status == "email_verification_required"
        assert "title_email_verification" in detection.challenge_evidence
        assert "url_security" in detection.challenge_evidence
        assert "dom_otp_field" in detection.challenge_evidence

    asyncio.run(run())


def test_unusual_login_url_is_strong_security_evidence_before_email_form_renders() -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="")
        page.url = "https://login.taobao.com/member/login_unusual.htm"
        delays: list[float] = []

        async def record_delay(delay_seconds: float) -> None:
            delays.append(delay_seconds)

        detection = await inspect_1688_auth_page(page, qr_scanned_seen=True)
        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            qr_scanned_seen=True,
            sleep=record_delay,
        )

        assert detection.status == "security_verification_required"
        assert detection.reason == "security_verification_required"
        assert detection.qr_scanned is True
        assert detection.phone_confirmation_pending is False
        assert detection.security_challenge_detected is True
        assert detection.email_challenge_detected is False
        assert "url_login_unusual" in detection.challenge_evidence
        assert inspection.detection.status == "security_verification_required"
        assert delays == list(broker_module._CHALLENGE_REINSPECTION_DELAYS_SECONDS)

    asyncio.run(run())


def test_delayed_email_challenge_in_nested_frame_is_detected_and_logged_safely(
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        outer_frame = FakeAuthFrame(url="https://login.taobao.com/frame/outer")
        nested_frame = FakeAuthFrame(
            url="https://login.taobao.com/frame/buyer@example.com/654321",
            title_text="Pending buyer@example.com OTP 654321",
        )
        page = FakeAuthPage(
            body_text="\u626b\u63cf\u6210\u529f",
            frames=(outer_frame, nested_frame),
        )
        page.url = "https://login.taobao.com/member/login_unusual.htm"
        delays: list[float] = []

        async def render_email_form(delay_seconds: float) -> None:
            delays.append(delay_seconds)
            nested_frame.body_text = (
                "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
                "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1 "
                "buyer@example.com 654321 \u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
            )
            nested_frame.title_text = "\u90ae\u7bb1\u9a8c\u8bc1 buyer@example.com 654321"

        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
            qr_scanned_seen=True,
            sleep=render_email_form,
        )
        runtime = broker_module._AuthBrowserRuntime(
            75,
            42,
            Path("unused"),
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        await broker_module._log_auth_inspection(
            runtime,
            "nested_frame_email_inspection",
            inspection,
        )

        assert delays == [broker_module._CHALLENGE_REINSPECTION_DELAYS_SECONDS[0]]
        assert inspection.page is page
        assert inspection.pages_count == 1
        assert inspection.detection.status == "email_verification_required"
        assert inspection.detection.email_challenge_detected is True
        assert [
            (
                surface.inspection_attempt,
                surface.surface_type,
            )
            for surface in inspection.surface_classifications
        ] == [
            (1, "page"),
            (1, "frame"),
            (1, "frame"),
            (2, "page"),
            (2, "frame"),
            (2, "frame"),
        ]
        diagnostic_logs = "\n".join(record.getMessage() for record in caplog.records)
        assert "buyer@example.com" not in diagnostic_logs
        assert "654321" not in diagnostic_logs
        assert '"host_category":"login_taobao"' in diagnostic_logs
        assert '"path_category":"login"' in diagnostic_logs
        assert '"current_url"' not in diagnostic_logs
        assert '"page_title"' not in diagnostic_logs
        assert '"classification":"email_verification_required"' in diagnostic_logs
        assert '"matched_markers"' in diagnostic_logs

    asyncio.run(run())


def test_auth_logs_categorize_urls_titles_and_remove_all_query_values(
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        sensitive_values = (
            "secret-htoken-value",
            "secret-havana-value",
            "unknown-private-value",
            "account-private-identifier",
            "fragment-private-value",
        )
        raw_url = (
            "https://work.1688.com/home/account-private-identifier"
            "?htoken=secret-htoken-value"
            "&havana_iv_token=secret-havana-value"
            "&arbitrary=unknown-private-value"
            "#fragment-private-value"
        )
        page = _buyer_workspace_page(
            title_text=f"Loading {raw_url}",
            url=raw_url,
        )
        FakeAuthContext(page)
        inspection = await broker_module._inspect_auth_context_pages(
            page,
            auth_flow_started=True,
        )
        runtime = broker_module._AuthBrowserRuntime(
            79,
            42,
            Path("unused"),
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        await broker_module._log_auth_inspection(
            runtime,
            "buyer_workspace_sensitive_log_regression",
            inspection,
        )
        broker_module._log_auth_event(
            "unknown_query_redaction_regression",
            current_url=(
                "https://work.1688.com/home"
                "?arbitrary_unknown=another-private-value"
            ),
        )

        diagnostic_logs = "\n".join(record.getMessage() for record in caplog.records)
        for sensitive_value in (*sensitive_values, "another-private-value"):
            assert sensitive_value not in diagnostic_logs
        assert "htoken" not in diagnostic_logs
        assert "havana_iv_token" not in diagnostic_logs
        assert '"host_category":"work_1688"' in diagnostic_logs
        assert '"path_category":"unapproved_workspace_route"' in diagnostic_logs
        assert (
            '"workspace_path_rule_category":"unapproved_workspace_route"'
            in diagnostic_logs
        )
        assert '"query_present":true' in diagnostic_logs
        assert '"security_token_redacted":true' in diagnostic_logs
        assert '"title_category":"loading_url"' in diagnostic_logs
        assert (
            '"selected_evidence_strategy":'
            '"authenticated_state_not_found"'
        ) in diagnostic_logs
        assert '"current_url":{"host_category":"work_1688"' in diagnostic_logs
        assert '"security_token_redacted":false' in diagnostic_logs
        assert "https://" not in diagnostic_logs

    asyncio.run(run())


def test_loading_url_page_title_is_categorical_before_diagnostics() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            title_text=(
                "Loading https://work.1688.com/home"
                "?unknown=must-not-survive#fragment"
            )
        )

        title = await broker_module._safe_page_title(page)

        assert title == "loading_url_redacted"
        assert broker_module._safe_title_category(title) == "loading_url"
        assert "must-not-survive" not in title

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["refresh", "restart"])
def test_visible_frame_challenge_overrides_sticky_phone_state_and_blocks_browser_actions(
    monkeypatch,
    tmp_path: Path,
    operation: str,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        email_frame = FakeAuthFrame(
            url="https://login.taobao.com/member/email_verify.htm",
            body_text=(
                "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
                "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1 "
                "\u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
            ),
            title_text="\u90ae\u7bb1\u9a8c\u8bc1",
        )
        page = FakeAuthPage(body_text="\u626b\u63cf\u6210\u529f", frames=(email_frame,))
        page.url = "https://login.taobao.com/member/login_unusual.htm"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=76,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting_for_phone_confirm",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
            login_detection_reason="phone_confirm_not_detected",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            expires_at=runtime.expires_at,
            last_error=None,
            is_expired=False,
        )
        destructive_calls: list[str] = []

        async def forbidden_click(_page) -> bool:
            destructive_calls.append("qr_click")
            return True

        async def forbidden_stop(*_args, **_kwargs) -> None:
            destructive_calls.append("stop")

        async def forbidden_cleanup(*_args, **_kwargs) -> None:
            destructive_calls.append("cleanup")

        monkeypatch.setattr(broker_module, "_click_qr_refresh", forbidden_click)
        monkeypatch.setattr(broker, "_stop_profile_runtimes", forbidden_stop)
        monkeypatch.setattr(broker, "cleanup_profile_runtime", forbidden_cleanup)

        try:
            with pytest.raises(AuthBrowserQrRefreshError) as error:
                if operation == "refresh":
                    await broker.refresh_qr_for_session(session)
                else:
                    await broker.restart_runtime_for_session(session)

            assert error.value.code == "security_verification_in_progress"
            assert error.value.status == "email_verification_required"
            assert runtime.status == "email_verification_required"
            assert runtime.security_challenge_detected is True
            assert runtime.email_challenge_detected is True
            assert runtime.phone_confirmation_pending is False
            assert runtime.login_detection_reason == "email_verification_required"
            assert runtime.page is page
            assert runtime.task is task
            assert destructive_calls == []
            assert not any(action.startswith("goto:") for action in page.actions)
        finally:
            keep_active.set()
            await task

    asyncio.run(run())


def test_security_challenge_timeout_returns_to_qr_without_sticky_phone_state() -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=73,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="email_verification_required",
            qr_scanned=True,
            qr_scanned_seen=True,
            security_challenge_detected=True,
            email_challenge_detected=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        page = FakeAuthPage(body_text="\u626b\u7801\u767b\u5f55")
        page.url = "https://login.taobao.com/member/signin.htm"
        detection = await inspect_1688_auth_page(page, qr_scanned_seen=True)

        connected = await broker._apply_page_detection(
            runtime,
            detection=detection,
            screenshot_png=b"qr",
            qr_expired=False,
            pages_count=1,
        )
        status = await broker.get_runtime_state(
            SimpleNamespace(
                id=73,
                telegram_user_id=42,
                status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
                last_error=None,
            )
        )

        assert connected is False
        assert status.status == "waiting_for_scan"
        assert status.qr_scanned is False
        assert status.phone_confirmation_pending is False
        assert status.security_challenge_detected is False
        assert status.email_challenge_detected is False
        assert status.login_detection_reason == "security_challenge_timed_out_returned_to_qr"

    asyncio.run(run())


def test_check_login_preserves_email_challenge_runtime_and_masks_secrets(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        page = FakeAuthPage(
            body_text=(
                "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
                "buyer@example.com 654321 \u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
            ),
            title_text="Verify buyer@example.com OTP 654321",
        )
        page.url = (
            "https://login.taobao.com/security/email"
            "?token=top-secret-token&email=buyer@example.com"
        )
        keep_active = asyncio.Event()

        async def active_task() -> None:
            await keep_active.wait()

        task = asyncio.create_task(active_task())
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=74,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            auth_public_id="publ...56",
            status="waiting_for_phone_confirm",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        session = SimpleNamespace(
            id=74,
            telegram_user_id=42,
            public_id="public-id-123456",
            profile_dir=str(profile_dir),
            expires_at=runtime.expires_at,
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        monkeypatch.setattr(broker, "_guarded_transition", current)
        try:
            status = await broker.check_login_for_session(session)
            assert status.status == "email_verification_required"
            assert status.security_challenge_detected is True
            assert status.email_challenge_detected is True
            assert status.runtime_active is True
            assert runtime.page is page
            assert runtime.task is task
            assert runtime.cold_verification_requested is False
            assert not any(action.startswith("goto:https://work.1688.com") for action in page.actions)

            with pytest.raises(AuthBrowserQrRefreshError) as refresh_error:
                await broker.refresh_qr_for_session(session)
            assert refresh_error.value.code == "security_verification_in_progress"
            with pytest.raises(AuthBrowserQrRefreshError) as restart_error:
                await broker.restart_runtime_for_session(session)
            assert restart_error.value.code == "security_verification_in_progress"

            diagnostic_logs = "\n".join(record.getMessage() for record in caplog.records)
            assert "buyer@example.com" not in diagnostic_logs
            assert "654321" not in diagnostic_logs
            assert "top-secret-token" not in diagnostic_logs
            assert '"host_category":"login_taobao"' in diagnostic_logs
            assert '"path_category":"login"' in diagnostic_logs
            assert '"query_present":true' in diagnostic_logs
            assert '"security_token_redacted":true' in diagnostic_logs
            assert '"current_url"' not in diagnostic_logs
            assert '"page_title"' not in diagnostic_logs
            assert '"email_challenge_detected":true' in diagnostic_logs
            assert '"security_challenge_evidence"' in diagnostic_logs
        finally:
            keep_active.set()
            await task

    asyncio.run(run())


def test_scanned_success_overrides_visible_login_form() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 "
                "\u8d26\u53f7\u540d/\u90ae\u7bb1/\u624b\u673a\u53f7 \u626b\u7801\u767b\u5f55 "
                "\u626b\u63cf\u6210\u529f"
            )
        )
        page.url = "https://login.taobao.com/"

        detection = await inspect_1688_auth_page(page, auth_flow_started=True)

        assert detection.status == "waiting_for_phone_confirm"
        assert detection.qr_scanned is True
        assert detection.phone_confirmation_pending is False
        assert detection.reason == "qr_scanned_waiting_phone_confirmation"
        assert detection.qr_state_text == "\u626b\u63cf\u6210\u529f"

    asyncio.run(run())


def test_qr_scanned_detection_reports_waiting_for_phone_confirmation() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u7801\u767b\u5f55 "
                "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55"
            )
        )
        page.url = "https://login.taobao.com/"

        detection = await inspect_1688_auth_page(page, auth_flow_started=True)

        assert detection.status == "waiting_for_phone_confirm"
        assert detection.qr_scanned is True
        assert detection.phone_confirmation_pending is True
        assert detection.reason == "qr_scanned_waiting_phone_confirmation"
        assert "\u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55" in (detection.qr_state_text or "")
        assert detection.current_url == page.url

    asyncio.run(run())


def test_runtime_qr_expired_before_scan_stays_waiting_for_scan() -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=301,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        await broker._apply_page_detection(
            runtime,
            detection=AuthPageDetection(
                status="waiting_for_scan",
                current_url="https://login.taobao.com/",
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="qr_expired",
                qr_state_text="\u4e8c\u7ef4\u7801\u5df2\u5931\u6548",
            ),
            screenshot_png=b"expired",
            qr_expired=True,
            pages_count=1,
        )

        status = broker_module._runtime_view(runtime)
        assert status.status == "waiting_for_scan"
        assert status.qr_expired is True
        assert status.qr_scanned is False
        assert status.login_detection_reason == "qr_expired"

    asyncio.run(run())


def test_runtime_qr_scan_is_sticky_when_qr_later_expires() -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=302,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        await broker._apply_page_detection(
            runtime,
            detection=AuthPageDetection(
                status="waiting_for_phone_confirm",
                current_url="https://login.taobao.com/",
                qr_scanned=True,
                phone_confirmation_pending=True,
                reason="qr_scanned_waiting_phone_confirmation",
                qr_state_text="\u626b\u63cf\u6210\u529f",
            ),
            screenshot_png=b"scanned",
            qr_expired=False,
            pages_count=1,
        )
        await broker._apply_page_detection(
            runtime,
            detection=AuthPageDetection(
                status="waiting_for_scan",
                current_url="https://login.taobao.com/",
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="qr_expired",
                qr_state_text="\u4e8c\u7ef4\u7801\u5df2\u5931\u6548",
            ),
            screenshot_png=b"expired",
            qr_expired=True,
            pages_count=1,
        )

        status = broker_module._runtime_view(runtime)
        assert status.status == "waiting_for_phone_confirm"
        assert status.qr_expired is True
        assert status.qr_scanned is True
        assert status.login_detection_reason == "qr_expired_after_scan_waiting_phone_confirmation"
        assert runtime.qr_scanned_seen is True
        assert runtime.qr_scanned_at is not None

    asyncio.run(run())


def test_strong_workspace_evidence_upgrades_stale_phone_confirm_state() -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=399,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting_for_phone_confirm",
            qr_scanned=True,
            qr_scanned_seen=True,
            phone_confirmation_pending=True,
            login_detection_reason="qr_scanned_waiting_phone_confirmation",
        )
        detection = await inspect_1688_auth_page(_buyer_workspace_page())

        authenticated_candidate = await broker._apply_page_detection(
            runtime,
            detection=detection,
            screenshot_png=b"workspace",
            qr_expired=False,
            pages_count=1,
        )

        assert authenticated_candidate is True
        assert runtime.status == "waiting"
        assert runtime.cold_verification_requested is True
        assert runtime.phone_confirmation_pending is False
        assert runtime.login_detection_reason == "cold_verification_pending"

    asyncio.run(run())


def test_manual_post_confirm_check_without_connected_markers_stays_pending(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module.__name__)
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        page = FakeAuthPage(
            body_text="\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u5237\u65b0\u4e8c\u7ef4\u7801",
            title_text="Taobao QR Login",
        )
        page.url = "https://login.taobao.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=303,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting_for_phone_confirm",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def no_processes(_user_id: int):
            return ()

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "_guarded_transition", current)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            public_id="public-id-123456",
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )
        try:
            status = await broker.check_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting_for_phone_confirm"
        assert status.qr_scanned is True
        assert status.qr_expired is True
        assert status.login_detection_reason == "qr_expired_after_scan_post_confirm_check_needed"
        assert runtime.phone_confirm_attempted_at is not None
        assert "goto:https://work.1688.com/home" in page.actions
        diagnostic_logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        assert "public-id-123456" not in diagnostic_logs
        assert '"auth_public_id":"publ...56"' in diagnostic_logs
        assert '"event":"manual_check_requested"' in diagnostic_logs
        assert '"event":"manual_check_warm_inspection"' in diagnostic_logs
        assert '"event":"cold_verification_skipped"' in diagnostic_logs
        assert '"title_category":"login"' in diagnostic_logs
        assert '"page_title"' not in diagnostic_logs
        assert '"current_url"' not in diagnostic_logs
        assert '"negative_markers":["qr_expired"]' in diagnostic_logs
        manual_check_event = next(
            json.loads(record.getMessage().split(" ", 1)[1])
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
            and '"event":"manual_check_requested"' in record.getMessage()
        )
        assert manual_check_event["page_present"] is True
        assert manual_check_event["page_live"] is True
        assert manual_check_event["runtime_object_current"] is True
        assert manual_check_event["read_only_reinspection"] is False

    asyncio.run(run())


def test_raw_chrome_manual_check_uses_same_context_chat_capability_probe(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage(title_text="1688 Homepage")
        page.url = "https://www.1688.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=403,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            page=None,
            task=task,
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        await broker._set_runtime_page(runtime, page)
        inspection = broker_module._AuthPageInspection(
            page=page,
            detection=AuthPageDetection(
                status="waiting",
                current_url=page.url,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="authenticated_state_unproven",
            ),
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )
        inspections: list[object] = []
        probe_calls: list[tuple[object, object]] = []

        async def current(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            assert transition is None
            return runtime

        async def no_processes(_user_id: int):
            return ()

        async def inspect(*_args, **_kwargs):
            inspections.append(page)
            return inspection

        async def apply(*_args, **_kwargs):
            return False

        async def probe(probe_runtime, probe_page):
            probe_calls.append((probe_runtime, probe_page))
            return broker_module._AuthChatCapabilityProbeResult(
                outcome="inconclusive",
                reason="webim_core_frame_missing",
            )

        async def forbidden_start(_session):
            raise AssertionError("controlled raw Chrome check must not start Chrome")

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "_inspect_runtime_context", inspect)
        monkeypatch.setattr(broker, "_apply_page_detection", apply)
        monkeypatch.setattr(broker, "_run_auth_chat_capability_probe", probe)
        monkeypatch.setattr(broker, "start", forbidden_start)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "workspace_verification_pending"
        assert inspections == [page]
        assert probe_calls == [(runtime, page)]
        assert runtime.qr_scanned_seen is False
        assert runtime.controller_retry_requested.is_set() is False
        assert runtime.page is page
        assert runtime.task is task

    asyncio.run(run())


def test_raw_chrome_manual_check_without_published_page_only_requests_retry(
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        broker = User1688AuthBrowserBroker()
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=404,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            page=None,
            task=task,
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(runtime.profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )

        async def current(*_args, **_kwargs) -> bool:
            return True

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(broker, "_manual_check_runtime_is_current", current)
        try:
            status = await broker.check_login_for_session(session)
        finally:
            monkeypatch.undo()
            keep_active.set()
            await task

        assert status.status == "waiting"
        assert runtime.page is None
        assert runtime.controller_retry_requested.is_set() is True
        manual_check_event = next(
            json.loads(record.getMessage().split(" ", 1)[1])
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
            and '"event":"manual_check_requested"' in record.getMessage()
        )
        assert manual_check_event["page_present"] is False
        assert manual_check_event["page_live"] is False
        assert manual_check_event["runtime_object_current"] is True
        assert manual_check_event["read_only_reinspection"] is False

    asyncio.run(run())


def test_raw_chrome_owner_page_callback_bridges_manual_check_to_capability_probe(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_dir = (tmp_path / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage(title_text="1688 Homepage")
        page.url = "https://www.1688.com/"
        published = asyncio.Event()
        release_owner = asyncio.Event()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=4060,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            page=None,
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        class PublishingOwner:
            def __init__(self, **_kwargs) -> None:
                pass

            async def run(self, **kwargs):
                assert "set_controlled_page" in kwargs
                await kwargs["set_controlled_page"](page)
                published.set()
                await release_owner.wait()
                await kwargs["set_controlled_page"](None)
                return SimpleNamespace(status="cancelled")

        inspection = broker_module._AuthPageInspection(
            page=page,
            detection=AuthPageDetection(
                status="waiting",
                current_url=page.url,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="authenticated_state_unproven",
            ),
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )
        probe_calls: list[tuple[object, object]] = []

        async def current(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            assert transition is None
            return runtime

        async def current_runtime(*_args, **_kwargs) -> bool:
            return True

        async def no_processes(_user_id: int):
            return ()

        async def inspect(*_args, **_kwargs):
            return inspection

        async def apply(*_args, **_kwargs):
            return False

        async def probe(probe_runtime, probe_page):
            probe_calls.append((probe_runtime, probe_page))
            return broker_module._AuthChatCapabilityProbeResult(
                outcome="inconclusive",
                reason="webim_core_frame_missing",
            )

        monkeypatch.setattr(broker_module, "InteractiveChromeConnectOwner", PublishingOwner)
        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker, "_manual_check_runtime_is_current", current_runtime)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "_inspect_runtime_context", inspect)
        monkeypatch.setattr(broker, "_apply_page_detection", apply)
        monkeypatch.setattr(broker, "_run_auth_chat_capability_probe", probe)
        runtime.task = asyncio.create_task(broker._run_commercial_raw_chrome(runtime))
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(runtime.profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            await asyncio.wait_for(published.wait(), timeout=1)
            assert runtime.page is page
            status = await broker.check_login_for_session(session)
        finally:
            release_owner.set()
            await runtime.task

        assert status.status == "workspace_verification_pending"
        assert probe_calls == [(runtime, page)]
        assert runtime.page is None

    asyncio.run(run())


def test_raw_chrome_custom_owner_omits_controlled_page_callback(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        captured_kwargs: dict[str, object] = {}

        class CustomOwner:
            async def run(self, **kwargs):
                captured_kwargs.update(kwargs)
                return SimpleNamespace(status="cancelled")

        broker = User1688AuthBrowserBroker(
            interactive_connect_owner=CustomOwner(),
        )
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=404,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        await broker._run_commercial_raw_chrome(runtime)

        assert "set_controlled_page" not in captured_kwargs
        assert "observability_logger" not in captured_kwargs

    asyncio.run(run())


def test_controlled_page_callback_rejects_stopping_and_stale_runtime(
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=405,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        page = FakeAuthPage()

        await broker._set_runtime_page(runtime, page)
        assert runtime.page is page

        runtime.stopping = True
        await broker._set_runtime_page(runtime, FakeAuthPage())
        assert runtime.page is page
        await broker._set_runtime_page(runtime, None)
        assert runtime.page is None

        runtime.stopping = False
        stale_page = FakeAuthPage()
        runtime.page = stale_page
        replacement = broker_module._AuthBrowserRuntime(
            auth_session_id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=runtime.profile_dir,
            expires_at=runtime.expires_at,
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = replacement
        replacement_page = FakeAuthPage()
        replacement.page = replacement_page
        await broker._set_runtime_page(runtime, None)

        assert runtime.page is stale_page
        assert replacement.page is replacement_page

        events = [
            json.loads(record.getMessage().split(" ", 1)[1])
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
            and '"event":"controlled_page_runtime_update"' in record.getMessage()
        ]
        assert [
            {
                key: event[key]
                for key in (
                    "runtime_is_current",
                    "runtime_stopping",
                    "page_present",
                    "update_applied",
                    "previous_page_present",
                    "same_object_as_previous",
                )
            }
            for event in events
        ] == [
            {
                "runtime_is_current": True,
                "runtime_stopping": False,
                "page_present": True,
                "update_applied": True,
                "previous_page_present": False,
                "same_object_as_previous": False,
            },
            {
                "runtime_is_current": True,
                "runtime_stopping": True,
                "page_present": True,
                "update_applied": False,
                "previous_page_present": True,
                "same_object_as_previous": False,
            },
            {
                "runtime_is_current": True,
                "runtime_stopping": True,
                "page_present": False,
                "update_applied": True,
                "previous_page_present": True,
                "same_object_as_previous": False,
            },
            {
                "runtime_is_current": False,
                "runtime_stopping": False,
                "page_present": False,
                "update_applied": False,
                "previous_page_present": True,
                "same_object_as_previous": False,
            },
        ]

    asyncio.run(run())


def test_raw_chrome_read_only_reinspection_never_navigates_or_verifies(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage(cookies=[{"name": "hint", "value": "private"}])
        page.url = "https://www.1688.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=406,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            page=page,
            task=task,
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        inspection = broker_module._AuthPageInspection(
            page=page,
            detection=AuthPageDetection(
                status="waiting",
                current_url=page.url,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="authenticated_state_unproven",
            ),
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )
        verification_calls = 0

        async def current(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            assert transition is None
            return runtime

        async def no_processes(_user_id: int):
            return ()

        async def forbidden_verify(*_args, **_kwargs):
            nonlocal verification_calls
            verification_calls += 1
            raise AssertionError("read-only reinspection must not verify or navigate")

        async def forbidden_chat_capability_probe(*_args, **_kwargs):
            raise AssertionError("read-only reinspection must not run a capability probe")

        async def forbidden_start(_session):
            raise AssertionError("read-only reinspection must not start Chrome")

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "_inspect_runtime_context", lambda *_args, **_kwargs: asyncio.sleep(0, result=inspection))
        monkeypatch.setattr(broker, "_apply_page_detection", lambda *_args, **_kwargs: asyncio.sleep(0, result=False))
        monkeypatch.setattr(broker, "_verify_post_confirm_login", forbidden_verify)
        monkeypatch.setattr(
            broker,
            "_run_auth_chat_capability_probe",
            forbidden_chat_capability_probe,
        )
        monkeypatch.setattr(broker, "start", forbidden_start)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_login_for_session(
                session,
                allow_start_if_missing=False,
                read_only_reinspection=True,
            )
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting"
        assert verification_calls == 0
        assert page.actions == []
        assert runtime.cold_verification_requested is False

    asyncio.run(run())


def test_raw_chrome_manual_check_never_promotes_security_challenge(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage()
        page.url = "https://www.1688.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=407,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            page=page,
            task=task,
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        inspection = broker_module._AuthPageInspection(
            page=page,
            detection=AuthPageDetection(
                status="security_verification_required",
                current_url=page.url,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="active_security_challenge",
                security_challenge_detected=True,
            ),
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )

        async def current(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            assert transition is None
            return runtime

        async def no_processes(_user_id: int):
            return ()

        async def apply(*_args, **_kwargs):
            runtime.status = "security_verification_required"
            return False

        async def forbidden_verify(*_args, **_kwargs):
            raise AssertionError("security challenge must not navigate to workspace")

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "_inspect_runtime_context", lambda *_args, **_kwargs: asyncio.sleep(0, result=inspection))
        monkeypatch.setattr(broker, "_apply_page_detection", apply)
        monkeypatch.setattr(broker, "_verify_post_confirm_login", forbidden_verify)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "security_verification_required"
        assert runtime.cold_verification_requested is False
        assert page.actions == []

    asyncio.run(run())


def test_auth_chat_capability_probe_requires_webim_core_composer_and_inputs_evidence() -> None:
    async def run() -> None:
        primary = FakeAuthPage(body_text="public homepage")
        primary.url = "https://www.1688.com/"
        core = FakeAuthFrame(
            url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im_core/index.html"
            ),
            body_text="localized-webim-shell",
            selector_locators={
                "[contenteditable='true']": [
                    FakeActionLocator([], action="must_not_touch", tag="div")
                ],
                "input": [
                    FakeActionLocator([], action="must_not_touch", tag="input"),
                    FakeActionLocator([], action="must_not_touch", tag="input"),
                    FakeActionLocator([], action="must_not_touch", tag="input"),
                ],
            },
        )
        probe = FakeAuthPage(body_text="WebIM shell", frames=(core,))
        context = FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "connected"
        assert result.reason == "authenticated_webim_core_composer_and_inputs"
        assert primary.context is context
        assert probe.context is context
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            "close",
        ]
        assert primary.actions == []
        assert not any(
            "send" in action or "fill" in action for action in probe.actions
        )
        assert len(context.pages) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    ("contenteditable_count", "input_count"),
    [(0, 3), (1, 1)],
    ids=["missing-composer", "insufficient-inputs"],
)
def test_auth_chat_capability_probe_requires_composer_and_expected_input_count(
    contenteditable_count: int,
    input_count: int,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        core_actions: list[str] = []
        core = FakeAuthFrame(
            url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im_core/index.html"
            ),
            body_text="localized-webim-shell",
            selector_locators={
                "[contenteditable='true']": [
                    FakeActionLocator(core_actions, action="must_not_touch", tag="div")
                    for _ in range(contenteditable_count)
                ],
                "input": [
                    FakeActionLocator(core_actions, action="must_not_touch", tag="input")
                    for _ in range(input_count)
                ],
            },
        )
        probe = FakeAuthPage(frames=(core,))
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_auth_evidence_missing"
        assert core_actions == []
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            "close",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("outer_body", "outer_title", "core"),
    [
        ("WebIM shell", "1688旺旺聊天", None),
        ("", "1688旺旺聊天", None),
        (
            "",
            "",
            FakeAuthFrame(
                url=(
                    "https://air.1688.com/app/ocms-fusion-components-1688/"
                    "def_cbu_web_im_core/index.html"
                ),
            ),
        ),
        (
            "消息",
            "",
            FakeAuthFrame(
                url=(
                    "https://air.1688.com/app/ocms-fusion-components-1688/"
                    "def_cbu_web_im_core/index.html"
                ),
                body_text="消息",
            ),
        ),
    ],
)
def test_auth_chat_capability_probe_rejects_incomplete_webim_evidence(
    monkeypatch,
    outer_body,
    outer_title,
    core,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage(
            body_text=outer_body,
            title_text=outer_title,
            frames=(() if core is None else (core,)),
        )
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "inconclusive"
        assert result.reason in {
            "webim_core_frame_missing",
            "webim_core_auth_evidence_missing",
        }
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            "close",
        ]

    asyncio.run(run())


def test_auth_chat_capability_probe_observations_are_categorical_and_decision_neutral(
    caplog,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        core_actions: list[str] = []
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        core = FakeAuthFrame(
            url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im_core/index.html"
            ),
            body_text="\u6d88\u606f private-webim-body",
            selector_locators={
                "[contenteditable='true']": [
                    FakeActionLocator(core_actions, action="must_not_touch", tag="div")
                ],
                "input": [
                    FakeActionLocator(core_actions, action="must_not_touch", tag="input")
                ],
            },
        )
        probe = FakeAuthPage(frames=(core,))
        FakeAuthContext(primary, probe_pages=(probe,))
        delays: list[float] = []

        async def record_delay(seconds: float) -> None:
            delays.append(seconds)

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=record_delay,
        )

        payloads = [
            json.loads(record.getMessage().split("user_1688_auth_event ", 1)[1])
            for record in caplog.records
            if '"event":"authenticated_chat_capability_probe_observation"'
            in record.getMessage()
        ]
        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_auth_evidence_missing"
        assert [payload["attempt_number"] for payload in payloads] == [1, 2, 3, 4, 5, 6]
        assert all(payload["core_seen"] is True for payload in payloads)
        assert all(payload["core_frame_live"] is True for payload in payloads)
        assert all(payload["body_readable"] is True for payload in payloads)
        assert all(payload["webim_dom_marker_present"] is True for payload in payloads)
        assert all(payload["visible_contenteditable_count"] == 1 for payload in payloads)
        assert all(payload["input_count"] == 1 for payload in payloads)
        assert all(
            payload["inconclusive_reason"] == "webim_core_auth_evidence_missing"
            for payload in payloads
        )
        assert all(payload["outcome"] == "inconclusive" for payload in payloads)
        assert delays == [0.5] * 5
        assert core_actions == []
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            "close",
        ]
        assert "private-webim-body" not in caplog.text
        assert "https://air.1688.com" not in caplog.text

    asyncio.run(run())


def test_auth_chat_capability_probe_observation_logging_failure_does_not_change_decision(
    monkeypatch,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage()
        FakeAuthContext(primary, probe_pages=(probe,))
        original_log_event = broker_module._log_auth_event

        def failing_observation_log(event: str, *args, **kwargs) -> None:
            if event == "authenticated_chat_capability_probe_observation":
                raise RuntimeError("synthetic logger failure")
            original_log_event(event, *args, **kwargs)

        monkeypatch.setattr(broker_module, "_log_auth_event", failing_observation_log)
        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_frame_missing"
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
            "close",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("body_text", "final_url", "outcome", "status"),
    [
        (
            "密码登录 短信登录",
            "https://login.1688.com/member/signin.htm",
            "reauth_required",
            "waiting_for_scan",
        ),
        (
            "为确认是你本人操作，请完成以下验证",
            "https://air.1688.com/def_cbu_web_im",
            "security_challenge",
            "security_verification_required",
        ),
    ],
)
def test_auth_chat_capability_probe_classifies_direct_webim_navigation_fail_closed(
    monkeypatch,
    body_text,
    final_url,
    outcome,
    status,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage(body_text=body_text, goto_final_url=final_url)
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == outcome
        assert result.detection is not None
        assert result.detection.status == status
        assert result.preserve_probe_pages is True
        assert probe.actions == [
            "goto:https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "cookies",
    [None, [{"name": "_nk_", "value": "private-cookie"}]],
)
def test_auth_chat_capability_probe_rejects_homepage_and_cookie_hints(
    monkeypatch,
    cookies,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage(body_text="1688 Homepage", cookies=cookies)
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage(body_text="WebIM shell")
        FakeAuthContext(primary, probe_pages=(probe,))
        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )
        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_frame_missing"

    asyncio.run(run())


def test_auth_chat_capability_probe_does_not_depend_on_product_probe_config(
    monkeypatch,
) -> None:
    monkeypatch.setenv(
        "SUPPLIER_1688_AUTH_CHAT_PROBE_PRODUCT_URL",
        "https://detail.1688.com/offer/999.html",
    )
    assert (
        "SUPPLIER_1688_AUTH_CHAT_PROBE_PRODUCT_URL"
        not in broker_module._probe_authenticated_1688_chat_capability.__code__.co_consts
    )


def test_auth_chat_capability_probe_detached_core_is_inconclusive_not_reauth(
    monkeypatch,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        core = FakeAuthFrame(
            url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im_core/index.html"
            ),
            body_text="消息",
            detached=True,
        )
        probe = FakeAuthPage(frames=(core,))
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_frame_detached"
        assert result.outcome != "reauth_required"
        assert probe.actions[-1] == "close"

    asyncio.run(run())


def test_auth_chat_capability_probe_unreadable_core_is_inconclusive(
    monkeypatch,
) -> None:
    class UnreadableCoreFrame(FakeAuthFrame):
        def locator(self, selector: str):
            if selector == "body":
                class UnreadableBody:
                    async def inner_text(self, **_kwargs) -> str:
                        raise RuntimeError("Frame was detached")

                return UnreadableBody()
            return super().locator(selector)

    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        core = UnreadableCoreFrame(
            url=(
                "https://air.1688.com/app/ocms-fusion-components-1688/"
                "def_cbu_web_im_core/index.html"
            ),
        )
        probe = FakeAuthPage(frames=(core,))
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "inconclusive"
        assert result.reason == "webim_core_body_unreadable"
        assert probe.actions[-1] == "close"

    asyncio.run(run())


def test_auth_chat_capability_probe_maps_login_redirect_to_reauth_required(
    monkeypatch,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage(
            body_text="密码登录 短信登录",
            goto_final_url="https://login.1688.com/member/signin.htm",
        )
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "reauth_required"
        assert result.preserve_probe_pages is True
        assert "close" not in probe.actions

    asyncio.run(run())


def test_auth_chat_capability_probe_maps_security_challenge_without_connected(
    monkeypatch,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        probe = FakeAuthPage(
            body_text="为确认是你本人操作，请完成以下验证",
        )
        FakeAuthContext(primary, probe_pages=(probe,))

        result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )

        assert result.outcome == "security_challenge"
        assert result.detection is not None
        assert result.detection.status == "security_verification_required"
        assert result.preserve_probe_pages is True
        assert "close" not in probe.actions

    asyncio.run(run())


def test_auth_chat_capability_probe_missing_core_and_timeout_are_inconclusive(
    monkeypatch,
) -> None:
    async def run() -> None:
        primary = FakeAuthPage()
        primary.url = "https://www.1688.com/"
        missing_core = FakeAuthPage(body_text="WebIM shell")
        FakeAuthContext(primary, probe_pages=(missing_core,))
        missing_result = await broker_module._probe_authenticated_1688_chat_capability(
            primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )
        assert missing_result.outcome == "inconclusive"
        assert missing_result.reason == "webim_core_frame_missing"
        assert missing_core.actions[-1] == "close"

        timeout_primary = FakeAuthPage()
        timeout_primary.url = "https://www.1688.com/"
        timeout_probe = FakeAuthPage()

        async def timeout_goto(*_args, **_kwargs):
            raise TimeoutError("bounded test timeout")

        timeout_probe.goto = timeout_goto
        FakeAuthContext(timeout_primary, probe_pages=(timeout_probe,))
        timeout_result = await broker_module._probe_authenticated_1688_chat_capability(
            timeout_primary,
            sleep=lambda _seconds: asyncio.sleep(0),
        )
        assert timeout_result.outcome == "inconclusive"
        assert timeout_result.reason == "navigation_timeout"
        assert timeout_probe.actions == ["close"]

    asyncio.run(run())


def test_auth_chat_capability_probe_has_no_sender_or_negotiation_dependencies() -> None:
    functions = (
        broker_module._probe_authenticated_1688_chat_capability,
        broker_module._auth_chat_capability_terminal_result,
        broker_module._auth_chat_capability_webim_core_result,
        broker_module._auth_chat_capability_visible_contenteditable_count,
        broker_module._auth_chat_capability_input_count,
    )
    names = set().union(*(set(function.__code__.co_names) for function in functions))
    assert "click" not in names
    assert "fill" not in names
    assert "press" not in names
    assert "keyboard" not in names
    assert not any("send" in name.casefold() for name in names)
    assert not any("negotiat" in name.casefold() for name in names)
    assert not any("supplier" in name.casefold() for name in names)
    assert "task_id" not in names
    assert "offer_id" not in names
    assert not any("profile_lock" in name.casefold() for name in names)
    assert "open_persistent_1688_context_for_profile" not in names
    assert "new_page" in broker_module._probe_authenticated_1688_chat_capability.__code__.co_consts


def test_auth_chat_capability_probe_result_marks_connected_only_after_guarded_transition(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=508,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        transitions: list[tuple[object, dict[str, object]]] = []

        async def guarded(_subject, transition, *_args, **kwargs):
            transitions.append((transition, kwargs))
            return SimpleNamespace(applied=True)

        monkeypatch.setattr(broker, "_guarded_transition", guarded)
        await broker._apply_auth_chat_capability_probe_result(
            runtime,
            broker_module._AuthChatCapabilityProbeResult(
                outcome="connected",
                reason="authenticated_air_chat_route_and_dom",
            ),
        )

        assert runtime.status == "connected"
        assert runtime.login_detection_reason == "authenticated_chat_capability_verified"
        assert transitions == [
            (
                broker_module.mark_auth_session_connected,
                {
                    "runtime_owned": True,
                    "completed_at": transitions[0][1]["completed_at"],
                    "production_verified": True,
                },
            )
        ]

    asyncio.run(run())


def test_raw_chrome_terminal_webim_connection_finalizes_owner_and_preserves_status(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage(title_text="1688 Homepage")
        owner_started = asyncio.Event()
        owner_finalized = asyncio.Event()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=510,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
            interactive_display=":99",
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        class FinalizingOwner:
            def __init__(self, **_kwargs) -> None:
                pass

            async def run(self, **kwargs):
                await kwargs["set_controlled_page"](page)
                owner_started.set()
                while await kwargs["should_continue"]():
                    await asyncio.sleep(0)
                # A late owner observation cannot undo terminal WebIM proof.
                await kwargs["observe"](
                    SimpleNamespace(
                        verification=SimpleNamespace(
                            production_connected=False,
                            reason="authentication_unproven",
                            evidence_category="unproven",
                        ),
                        screenshot_png=None,
                    )
                )
                await kwargs["set_controlled_page"](None)
                owner_finalized.set()
                return SimpleNamespace(status="cancelled")

        async def guarded(subject, transition, *_args, **_kwargs):
            assert subject is runtime
            return runtime if transition is None else SimpleNamespace(applied=True)

        monkeypatch.setattr(broker_module, "InteractiveChromeConnectOwner", FinalizingOwner)
        monkeypatch.setattr(broker, "_guarded_transition", guarded)
        runtime.task = asyncio.create_task(broker._run_commercial_raw_chrome(runtime))
        await asyncio.wait_for(owner_started.wait(), timeout=1)
        assert runtime.page is page

        await broker._apply_auth_chat_capability_probe_result(
            runtime,
            broker_module._AuthChatCapabilityProbeResult(
                outcome="connected",
                reason="authenticated_webim_core_composer_and_inputs",
            ),
        )
        await asyncio.wait_for(owner_finalized.wait(), timeout=1)
        await runtime.task

        assert runtime.terminal_connected_owner_cleanup_requested.is_set()
        assert runtime.page is None
        assert runtime.status == "connected"
        assert runtime.error is None
        assert runtime.login_detection_reason == "authenticated_chat_capability_verified"
        assert runtime.cold_verification_requested is False

    asyncio.run(run())


def test_raw_chrome_genuine_stale_cancellation_does_not_preserve_connected(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        class CancellingOwner:
            async def run(self, **kwargs):
                assert await kwargs["should_continue"]() is False
                return SimpleNamespace(status="cancelled")

        broker = User1688AuthBrowserBroker(interactive_connect_owner=CancellingOwner())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=511,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
        )
        replacement = broker_module._AuthBrowserRuntime(
            auth_session_id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42_replacement").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = replacement

        async def stale(*_args, **_kwargs):
            return None

        monkeypatch.setattr(broker, "_guarded_transition", stale)
        await broker._run_commercial_raw_chrome(runtime)

        assert runtime.status == "stale_runtime"
        assert not runtime.terminal_connected_owner_cleanup_requested.is_set()
        assert replacement.status == "waiting"

    asyncio.run(run())


def test_nonconnected_chat_capability_results_do_not_request_raw_owner_finalization(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=512,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def guarded(*_args, **_kwargs):
            return SimpleNamespace(applied=True)

        async def apply_page_detection(*_args, **_kwargs):
            return None

        monkeypatch.setattr(broker, "_guarded_transition", guarded)
        monkeypatch.setattr(broker, "_apply_page_detection", apply_page_detection)
        results = (
            broker_module._AuthChatCapabilityProbeResult(
                outcome="reauth_required",
                reason="login_or_registration_gate_detected",
            ),
            broker_module._AuthChatCapabilityProbeResult(
                outcome="security_challenge",
                reason="security_challenge_detected",
                detection=AuthPageDetection(
                    status="security_verification_required",
                    current_url="https://www.1688.com/",
                    qr_scanned=False,
                    phone_confirmation_pending=False,
                    reason="security_challenge_detected",
                ),
            ),
            broker_module._AuthChatCapabilityProbeResult(
                outcome="inconclusive",
                reason="webim_core_auth_evidence_missing",
            ),
        )
        for result in results:
            await broker._apply_auth_chat_capability_probe_result(runtime, result)
            assert not runtime.terminal_connected_owner_cleanup_requested.is_set()

    asyncio.run(run())


def test_stale_webim_connected_result_cannot_request_new_runtime_owner_finalization(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        stale_runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=513,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42_stale").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
        )
        current_runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=stale_runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=(tmp_path / "client_42_current").resolve(strict=False),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting",
            connect_engine="raw_chrome",
        )
        broker._runtimes[stale_runtime.auth_session_id] = current_runtime

        async def applied(*_args, **_kwargs):
            return SimpleNamespace(applied=True)

        monkeypatch.setattr(broker, "_guarded_transition", applied)
        await broker._apply_auth_chat_capability_probe_result(
            stale_runtime,
            broker_module._AuthChatCapabilityProbeResult(
                outcome="connected",
                reason="authenticated_webim_core_composer_and_inputs",
            ),
        )

        assert not stale_runtime.terminal_connected_owner_cleanup_requested.is_set()
        assert current_runtime.status == "waiting"
        assert not current_runtime.terminal_connected_owner_cleanup_requested.is_set()

    asyncio.run(run())


def test_manual_chat_capability_probe_fails_closed_when_runtime_changes_after_probe(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage()
        page.url = "https://www.1688.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=509,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            page=page,
            task=task,
            connect_engine="raw_chrome",
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        inspection = broker_module._AuthPageInspection(
            page=page,
            detection=AuthPageDetection(
                status="waiting",
                current_url=page.url,
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="authenticated_state_unproven",
            ),
            screenshot_png=None,
            qr_expired=False,
            pages_count=1,
        )
        checks = iter((True, True, False))

        async def is_current(*_args, **_kwargs):
            return next(checks)

        async def no_processes(_user_id: int):
            return ()

        async def probe(*_args, **_kwargs):
            return broker_module._AuthChatCapabilityProbeResult(
                outcome="connected",
                reason="authenticated_air_chat_route_and_dom",
            )

        async def forbidden_apply(*_args, **_kwargs):
            raise AssertionError("stale runtime must not apply probe evidence")

        monkeypatch.setattr(broker, "_manual_check_runtime_is_current", is_current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(
            broker,
            "_inspect_runtime_context",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=inspection),
        )
        monkeypatch.setattr(broker, "_run_auth_chat_capability_probe", probe)
        monkeypatch.setattr(broker, "_apply_auth_chat_capability_probe_result", forbidden_apply)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=runtime.telegram_user_id,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "stale_runtime"
        assert status.last_error == "auth_session_no_longer_active"

    asyncio.run(run())


def test_status_polling_never_runs_auth_chat_capability_probe(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        session = SimpleNamespace(
            id=510,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )

        async def forbidden_probe(*_args, **_kwargs):
            raise AssertionError("status polling must not run a capability probe")

        monkeypatch.setattr(broker, "_run_auth_chat_capability_probe", forbidden_probe)
        status = await broker.get_status(session)
        assert status.status == "waiting"

    asyncio.run(run())


def test_manual_check_reuses_stabilization_and_keeps_incomplete_workspace_open(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(
            sleep=lambda _seconds: asyncio.sleep(0)
        )
        page = FakeAuthPage(
            body_text="1688 header buyer@example.com account-id-123",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "private-cookie"}],
            ready_state="complete",
            body_child_count=2,
            header_present=True,
        )
        page.url = (
            "https://work.1688.com/home"
            "?spm=workspace.navigation"
        )
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=404,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="login_required",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            public_id="private-session-identifier",
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_workspace_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "workspace_verification_pending"
        assert (
            status.login_detection_reason
            == "work_1688_workspace_incomplete_or_unconfirmed"
        )
        assert runtime.cold_verification_requested is False
        assert runtime.page is page
        assert not any(action.startswith("goto:") for action in page.actions)
        assert "qr_click" not in page.actions
        diagnostic_logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        assert '"inspection_attempt":7' in diagnostic_logs
        assert '"document_ready_state":"complete"' in diagnostic_logs
        assert '"visible_content_region":"header_only"' in diagnostic_logs
        assert (
            '"selected_final_reason":'
            '"work_1688_workspace_incomplete_or_unconfirmed"'
        ) in diagnostic_logs
        for forbidden in (
            "workspace.navigation",
            "private-cookie",
            "buyer@example.com",
            "account-id-123",
            "private-session-identifier",
            "https://work.1688.com",
        ):
            assert forbidden not in diagnostic_logs

    asyncio.run(run())


def test_manual_check_accepts_normalized_workspace_target_without_rejection(
    monkeypatch,
    caplog,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        page = _buyer_workspace_page(
            body_text=(
                "\u4e70\u5bb6\u5de5\u4f5c\u53f0 \u6211\u76841688 \u6211\u7684\u8ba2\u5355 "
                "buyer@example.com account-id-123"
            ),
            url=(
                "https://work.1688.com/HOME//page/%69ndex.htm/"
                "?spm=workspace.navigation"
            ),
        )
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=405,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="workspace_verification_pending",
            page=page,
            task=task,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            public_id="private-session-identifier",
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_workspace_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting"
        assert status.login_detection_reason == "cold_verification_pending"
        assert runtime.cold_verification_requested is True
        assert runtime.cold_workspace_target is not None
        assert (
            runtime.cold_workspace_target.workspace_path_rule_category
            == "buyer_workspace_home_page_index"
        )
        assert not any(action.startswith("goto:") for action in page.actions)
        logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        assert '"event":"manual_check_warm_inspection"' in logs
        assert '"event":"cold_workspace_target_selected"' in logs
        assert '"event":"cold_workspace_target_rejected"' not in logs
        assert '"workspace_path_rule_category":"buyer_workspace_home_page_index"' in logs
        assert '"workspace_path_normalization_category":"combined_safe_normalization"' in logs
        for forbidden in (
            "workspace.navigation",
            "buyer@example.com",
            "account-id-123",
            "private-session-identifier",
            "https://work.1688.com",
            "%69",
            "index.htm",
        ):
            assert forbidden not in logs

    asyncio.run(run())


def test_workspace_reinspection_stops_when_session_becomes_stale_during_wait(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        sleeps: list[float] = []

        async def bounded_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        broker = User1688AuthBrowserBroker(sleep=bounded_sleep)
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=408,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="workspace_verification_pending",
            page=page,
            task=task,
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        revalidations = 0

        async def current(subject, transition, *_args, **_kwargs):
            nonlocal revalidations
            assert transition is None
            revalidations += 1
            return subject if revalidations < 5 else None

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.check_workspace_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "stale_runtime"
        assert status.last_error == "auth_session_no_longer_active"
        assert sleeps == [2.0]
        assert runtime.cold_verification_requested is False
        assert not any(action.startswith("goto:") for action in page.actions)

    asyncio.run(run())


def test_expired_qr_overrides_positive_success_text() -> None:
    async def run() -> None:
        page = FakeAuthPage(
            body_text=(
                "\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u7801\u767b\u5f55 "
                "\u626b\u63cf\u6210\u529f \u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55 "
                "\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u767b\u5f55\u6210\u529f"
            )
        )
        page.url = "https://login.taobao.com/"

        detection = await inspect_1688_auth_page(page, auth_flow_started=True)

        assert detection.status == "waiting_for_scan"
        assert detection.reason == "qr_expired"

    asyncio.run(run())


def test_status_and_check_login_reconcile_scan_success_to_uc_verification_pending(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_phone_confirm.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        login_page = FakeAuthPage(
            body_text="\u5bc6\u7801\u767b\u5f55 \u77ed\u4fe1\u767b\u5f55 \u626b\u7801\u767b\u5f55"
        )
        login_page.url = "https://login.taobao.com/"
        connected_page = FakeAuthPage(
            body_text="\u626b\u63cf\u6210\u529f \u8bf7\u5728\u624b\u673a\u4e0a\u786e\u8ba4\u767b\u5f55"
        )
        connected_page.url = "https://login.taobao.com/"
        context = FakeAuthContext(login_page, connected_page)
        cold_page = _buyer_workspace_page()
        contexts = iter((context, FakeAuthContext(cold_page)))

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            try:
                yield next(contexts)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        poll_waiting = asyncio.Event()
        release_poll = asyncio.Event()

        async def controlled_sleep(seconds: float) -> None:
            if seconds < 1:
                poll_waiting.set()
                await release_poll.wait()

        async def require_session(_raw_token: str):
            return consumed.session

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=controlled_sleep)
        monkeypatch.setattr(auth_1688_route, "_require_reconcilable_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", broker)

        try:
            await broker.start(consumed.session)
            await asyncio.wait_for(poll_waiting.wait(), timeout=1)

            waiting_response = await auth_1688_route.get_1688_auth_status("safe-token")
            waiting_payload = json.loads(waiting_response.body)
            assert waiting_payload["status"] == "waiting_for_phone_confirm"
            assert waiting_payload["qr_scanned"] is True
            assert waiting_payload["phone_confirmation_pending"] is True
            assert "login_detection_reason" not in waiting_payload
            assert "pages_count" not in waiting_payload
            assert "qr_state_text" not in waiting_payload
            internal_waiting = await broker.get_runtime_state(consumed.session)
            assert internal_waiting.login_detection_reason == "qr_scanned_waiting_phone_confirmation"
            assert internal_waiting.pages_count == 2
            assert "\u626b\u63cf\u6210\u529f" in (internal_waiting.qr_state_text or "")

            async with Session() as db_session:
                waiting_auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
                waiting_user_session = await get_user_1688_session(42, session=db_session)
            assert waiting_auth_record is not None
            assert waiting_auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert waiting_auth_record.completed_at is None
            assert waiting_user_session is not None
            assert waiting_user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
            assert waiting_user_session.auth_completed_at is None

            login_page.body_text = (
                "\u90ae\u7bb1\u9a8c\u8bc1\u7801\u9a8c\u8bc1 "
                "\u4e3a\u786e\u8ba4\u662f\u4f60\u672c\u4eba\u64cd\u4f5c\uff0c\u8bf7\u5b8c\u6210\u4ee5\u4e0b\u9a8c\u8bc1 "
                "\u70b9\u51fb\u514d\u8d39\u83b7\u53d6 6\u4f4d\u6570\u5b57 \u786e\u5b9a"
            )
            login_page.url = "https://login.taobao.com/security/email"
            challenge_response = await auth_1688_route.check_1688_login("safe-token")
            challenge_payload = json.loads(challenge_response.body)
            assert challenge_payload["status"] == "email_verification_required"
            assert challenge_payload["phone_confirmation_pending"] is False
            assert "security_challenge_detected" not in challenge_payload
            assert "email_challenge_detected" not in challenge_payload
            assert broker._runtimes[consumed.session.id].page is login_page
            assert broker._runtimes[consumed.session.id].cold_verification_requested is False
            assert broker._runtimes[consumed.session.id].security_challenge_detected is True
            assert broker._runtimes[consumed.session.id].email_challenge_detected is True
            async with Session() as db_session:
                challenged_record = await db_session.get(User1688AuthSession, consumed.session.id)
            assert challenged_record is not None
            assert challenged_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert challenged_record.completed_at is None

            login_page.body_text = "public tab"
            login_page.url = "about:blank"
            connected_page.body_text = (
                "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
            )
            connected_page.title_text = "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0"
            connected_page.url = "https://work.1688.com/home"
            connected_response = await auth_1688_route.check_1688_login("safe-token")
            connected_payload = json.loads(connected_response.body)

            assert connected_payload["status"] == "waiting"
            assert "last_error" not in connected_payload
            assert "login_detection_reason" not in connected_payload
            assert broker._runtimes[consumed.session.id].login_detection_reason == "cold_verification_pending"
            async with Session() as db_session:
                candidate_record = await db_session.get(User1688AuthSession, consumed.session.id)
                candidate_user = await get_user_1688_session(42, session=db_session)
            assert candidate_record is not None
            assert candidate_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert candidate_user is not None
            assert candidate_user.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value

            release_poll.set()
            await broker.wait_until_complete(consumed.session.id)
            final_status = await broker.get_runtime_state(consumed.session)
            assert final_status.status == "workspace_verification_pending"
            assert final_status.login_detection_reason == "production_uc_verification_required"
            async with Session() as db_session:
                auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
                user_session = await get_user_1688_session(42, session=db_session)
            assert auth_record is not None
            assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
            assert user_session is not None
            assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        finally:
            release_poll.set()
            await broker.shutdown()
            await engine.dispose()

    asyncio.run(run())


def test_auth_browser_refresh_qr_clicks_live_page_and_updates_screenshot(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_refresh_qr.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        page = FakeAuthPage(body_text="\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u5237\u65b0\u4e8c\u7ef4\u7801")

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            try:
                yield FakeAuthContext(page)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        poll_waiting = asyncio.Event()
        release_poll = asyncio.Event()

        async def controlled_sleep(seconds: float) -> None:
            if seconds < 1:
                poll_waiting.set()
                await release_poll.wait()

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        broker = User1688AuthBrowserBroker(poll_interval_seconds=0.05, sleep=controlled_sleep)

        try:
            await broker.start(consumed.session)
            await asyncio.wait_for(poll_waiting.wait(), timeout=1)
            before = await broker.get_status(consumed.session)
            assert before.qr_expired is True

            refreshed = await broker.refresh_qr(consumed.session)

            assert refreshed.status == "waiting_for_scan"
            assert refreshed.screenshot_available is True
            assert refreshed.qr_expired is False
            assert "qr_refresh_click" in page.actions
            assert page.actions.count("screenshot") >= 2
        finally:
            release_poll.set()
            await broker.shutdown()
            await engine.dispose()

    asyncio.run(run())


def test_refresh_missing_control_uses_safe_navigation_fallback(monkeypatch) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker(sleep=lambda _seconds: asyncio.sleep(0))
        page = FakeAuthPage(
            body_text="\u4e8c\u7ef4\u7801\u5df2\u5931\u6548 \u5237\u65b0\u4e8c\u7ef4\u7801"
        )
        page.url = "https://login.taobao.com/"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=304,
            telegram_user_id=42,
            profile_dir=Path("unused"),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="waiting_for_scan",
            page=page,
            task=task,
            qr_expired=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def missing_refresh(_page) -> bool:
            return False

        monkeypatch.setattr(broker_module, "_click_qr_refresh", missing_refresh)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )
        try:
            status = await broker.refresh_qr_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting_for_scan"
        assert status.login_detection_reason == "qr_refresh_fallback_navigation"
        assert "goto:https://login.1688.com/member/signin.htm" in page.actions

    asyncio.run(run())


def test_explicit_fresh_qr_reuses_current_exact_profile_runtime(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(
            sleep=lambda _seconds: asyncio.sleep(0)
        )
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=405,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="workspace_verification_pending",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
            phone_confirmation_pending=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        monkeypatch.setattr(broker, "_guarded_transition", current)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            status = await broker.start_fresh_qr_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert status.status == "waiting_for_scan"
        assert status.runtime_active is True
        assert status.qr_scanned is False
        assert runtime.qr_scanned_seen is False
        assert runtime.phone_confirmation_pending is False
        assert broker._runtimes == {runtime.auth_session_id: runtime}
        assert runtime.task is task
        assert (
            "goto:https://login.1688.com/member/signin.htm" in page.actions
        )
        assert "qr_click" in page.actions

    asyncio.run(run())


def test_explicit_fresh_qr_rejects_parallel_and_rapid_repeat_requests(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker(
            sleep=lambda _seconds: asyncio.sleep(0)
        )
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=409,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="workspace_verification_pending",
            page=page,
            task=task,
        )
        broker._runtimes[runtime.auth_session_id] = runtime
        navigation_started = asyncio.Event()
        release_navigation = asyncio.Event()

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        async def blocked_navigation(received_page, url: str) -> None:
            assert received_page is page
            assert url == "https://login.1688.com/member/signin.htm"
            navigation_started.set()
            await release_navigation.wait()
            page.url = url
            page.title_text = "1688 login"
            page.body_text = "\u626b\u7801\u767b\u5f55"

        monkeypatch.setattr(broker, "_guarded_transition", current)
        monkeypatch.setattr(
            broker_module,
            "_navigate_to_fresh_qr_login",
            blocked_navigation,
        )
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        first = asyncio.create_task(
            broker.start_fresh_qr_login_for_session(session)
        )
        await navigation_started.wait()
        try:
            with pytest.raises(AuthBrowserQrRefreshError) as parallel:
                await broker.start_fresh_qr_login_for_session(session)
            assert parallel.value.code == "fresh_qr_navigation_in_progress"
        finally:
            release_navigation.set()
        await first

        with pytest.raises(AuthBrowserQrRefreshError) as rapid_repeat:
            await broker.start_fresh_qr_login_for_session(session)
        assert rapid_repeat.value.code == "fresh_qr_rate_limited"
        assert runtime.fresh_qr_navigation_in_progress is False
        keep_active.set()
        await task

    asyncio.run(run())


def test_explicit_fresh_qr_navigation_failure_is_safe_and_keeps_runtime(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        page = FakeAuthPage(
            body_text="1688 header",
            title_text="1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0",
            cookies=[{"name": "tracknick", "value": "hint-only"}],
            header_present=True,
        )
        page.url = "https://work.1688.com/home"
        FakeAuthContext(page)

        async def failed_goto(_url: str, **_kwargs) -> None:
            raise RuntimeError("private navigation detail")

        page.goto = failed_goto
        keep_active = asyncio.Event()
        task = asyncio.create_task(keep_active.wait())
        runtime = broker_module._AuthBrowserRuntime(
            auth_session_id=410,
            telegram_user_id=42,
            profile_dir=profile_dir,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            status="workspace_verification_pending",
            page=page,
            task=task,
            qr_scanned=True,
            qr_scanned_seen=True,
            phone_confirmation_pending=True,
        )
        broker._runtimes[runtime.auth_session_id] = runtime

        async def current(subject, transition, *_args, **_kwargs):
            assert transition is None
            return subject

        monkeypatch.setattr(broker, "_guarded_transition", current)
        session = SimpleNamespace(
            id=runtime.auth_session_id,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )
        try:
            with pytest.raises(AuthBrowserQrRefreshError) as failed:
                await broker.start_fresh_qr_login_for_session(session)
        finally:
            keep_active.set()
            await task

        assert failed.value.code == "fresh_qr_navigation_failed"
        assert failed.value.recoverable is True
        assert runtime.fresh_qr_navigation_in_progress is False
        assert runtime.qr_scanned_seen is True
        assert runtime.phone_confirmation_pending is True
        assert broker._runtimes == {runtime.auth_session_id: runtime}

    asyncio.run(run())


def test_explicit_fresh_qr_never_starts_a_missing_runtime(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        profile_dir = (profile_root / "client_42").resolve(strict=False)
        profile_dir.mkdir(parents=True)
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        broker = User1688AuthBrowserBroker()
        session = SimpleNamespace(
            id=406,
            telegram_user_id=42,
            profile_dir=str(profile_dir),
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
            is_expired=False,
        )

        with pytest.raises(AuthBrowserQrRefreshError) as exc_info:
            await broker.start_fresh_qr_login_for_session(session)

        assert exc_info.value.code == "fresh_qr_runtime_not_active"
        assert broker._runtimes == {}

    asyncio.run(run())


@pytest.mark.parametrize(
    "login_url",
    [
        "http://login.1688.com/member/signin.htm",
        "https://example.invalid/login",
        "https://login.1688.com/member/signin.htm?token=secret",
        "https://login.1688.com/member/signin.htm#fragment",
        "https://login.1688.com:444/member/signin.htm",
        "https://login.1688.com/not-the-approved-entry",
        "https://user@login.1688.com/member/signin.htm",
    ],
)
def test_explicit_fresh_qr_accepts_only_approved_login_entry(
    monkeypatch,
    login_url: str,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_AUTH_LOGIN_URL", login_url)

    with pytest.raises(ValueError):
        broker_module._approved_fresh_qr_login_url()


def test_explicit_fresh_qr_allows_only_known_query_free_https_entries(
    monkeypatch,
) -> None:
    for login_url in (
        "https://login.1688.com/member/signin.htm",
        "https://login.taobao.com/member/login.jhtml",
    ):
        monkeypatch.setenv("SUPPLIER_1688_AUTH_LOGIN_URL", login_url)
        assert broker_module._approved_fresh_qr_login_url() == login_url


def test_explicit_fresh_qr_route_calls_only_existing_runtime_action(
    monkeypatch,
) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=17)

        async def require_session(raw_token: str):
            assert raw_token == "safe-token"
            return session

        class FakeBroker:
            def __init__(self) -> None:
                self.calls = []

            async def start_fresh_qr_login_for_session(self, received_session):
                self.calls.append(received_session)
                return AuthBrowserStatusView(
                    17,
                    "waiting_for_scan",
                    True,
                    runtime_active=True,
                )

        broker = FakeBroker()
        monkeypatch.setattr(
            auth_1688_route,
            "_require_accessible_auth_session",
            require_session,
        )
        monkeypatch.setattr(
            auth_1688_route,
            "user_1688_auth_browser_broker",
            broker,
        )

        response = await auth_1688_route.start_fresh_1688_qr_login(
            "safe-token",
            _email_otp_request(
                action="fresh-qr",
                origin="https://auth.example.com",
            ),
        )

        assert response.status_code == 200
        assert json.loads(response.body) == {
            "ok": True,
            "fresh_qr_started": True,
            "status": "waiting_for_scan",
            "screenshot_available": True,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert broker.calls == [session]

    asyncio.run(run())


def test_explicit_fresh_qr_route_is_post_only_and_requires_same_origin_action(
    monkeypatch,
) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=17)
        broker_calls: list[object] = []

        async def require_session(_raw_token: str):
            return session

        class FakeBroker:
            async def start_fresh_qr_login_for_session(self, received_session):
                broker_calls.append(received_session)
                return AuthBrowserStatusView(
                    17,
                    "waiting_for_scan",
                    True,
                    runtime_active=True,
                )

        monkeypatch.setattr(
            auth_1688_route,
            "_require_accessible_auth_session",
            require_session,
        )
        monkeypatch.setattr(
            auth_1688_route,
            "user_1688_auth_browser_broker",
            FakeBroker(),
        )

        route = next(
            route
            for route in auth_1688_route.router.routes
            if getattr(route, "path", "")
            == "/auth/1688/{raw_token}/start-fresh-qr"
        )
        assert route.methods == {"POST"}

        with pytest.raises(Exception) as missing_csrf:
            await auth_1688_route.start_fresh_1688_qr_login(
                "safe-token",
                _email_otp_request(csrf=False, action="fresh-qr"),
            )
        assert getattr(missing_csrf.value, "status_code", None) == 403

        with pytest.raises(Exception) as wrong_action:
            await auth_1688_route.start_fresh_1688_qr_login(
                "safe-token",
                _email_otp_request(action="email-otp"),
            )
        assert getattr(wrong_action.value, "status_code", None) == 403

        with pytest.raises(Exception) as cross_origin:
            await auth_1688_route.start_fresh_1688_qr_login(
                "safe-token",
                _email_otp_request(
                    action="fresh-qr",
                    origin="https://evil.example",
                ),
            )
        assert getattr(cross_origin.value, "status_code", None) == 403
        assert broker_calls == []

    asyncio.run(run())


def test_check_workspace_route_uses_read_only_broker_action(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=17)

        async def require_session(raw_token: str):
            assert raw_token == "safe-token"
            return session

        class FakeBroker:
            def __init__(self) -> None:
                self.calls = []

            async def check_workspace_for_session(self, received_session):
                self.calls.append(received_session)
                return AuthBrowserStatusView(
                    17,
                    "workspace_verification_pending",
                    True,
                    runtime_active=True,
                )

        broker = FakeBroker()
        monkeypatch.setattr(
            auth_1688_route,
            "_require_accessible_auth_session",
            require_session,
        )
        monkeypatch.setattr(
            auth_1688_route,
            "user_1688_auth_browser_broker",
            broker,
        )

        response = await auth_1688_route.check_1688_workspace("safe-token")

        payload = json.loads(response.body)
        assert response.status_code == 200
        assert payload["status"] == "workspace_verification_pending"
        assert payload["message"] == (
            "1688 opened the Buyer Workspace, but login could not yet be "
            "confirmed because the page did not finish loading or the "
            "authenticated controls were unavailable."
        )
        assert broker.calls == [session]

    asyncio.run(run())


def test_auth_status_and_refresh_routes_expose_qr_state_and_call_broker(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=17, status="waiting_for_login", is_expired=False)

        async def require_session(raw_token: str):
            assert raw_token == "safe-token"
            return session

        class FakeBroker:
            def __init__(self) -> None:
                self.refresh_calls = []

            async def get_status(self, received_session):
                assert received_session is session
                return AuthBrowserStatusView(
                    17,
                    "waiting_for_scan",
                    True,
                    qr_expired=True,
                    runtime_active=True,
                )

            async def refresh_qr(self, received_session):
                self.refresh_calls.append(received_session)
                return AuthBrowserStatusView(
                    17,
                    "waiting_for_scan",
                    True,
                    qr_expired=False,
                    runtime_active=True,
                )

        broker = FakeBroker()
        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "_require_reconcilable_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", broker)

        status_response = await auth_1688_route.get_1688_auth_status("safe-token")
        refresh_response = await auth_1688_route.refresh_1688_qr("safe-token")

        assert json.loads(status_response.body) == {
            "status": "waiting_for_scan",
            "screenshot_available": True,
            "qr_expired": True,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert json.loads(refresh_response.body) == {
            "ok": True,
            "status": "waiting_for_scan",
            "screenshot_available": True,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "message": None,
        }
        assert broker.refresh_calls == [session]

    asyncio.run(run())


def test_refresh_qr_route_returns_clear_error_when_runtime_is_inactive(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=17)

        async def require_session(_raw_token: str):
            return session

        class InactiveBroker:
            async def refresh_qr(self, _session):
                raise AuthBrowserQrRefreshError("auth_browser_runtime_not_active")

        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", InactiveBroker())

        response = await auth_1688_route.refresh_1688_qr("safe-token")

        assert response.status_code == 409
        assert json.loads(response.body) == {
            "ok": False,
            "error": "auth_browser_runtime_not_active",
            "status": None,
            "recoverable": False,
            "message": "The auth browser request could not be completed.",
        }

    asyncio.run(run())


def test_auth_browser_html_has_separate_qr_refresh_and_full_screenshot_link() -> None:
    html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status="waiting_for_scan",
        screenshot_available=True,
        qr_expired=True,
    )

    assert "Refresh status" in html
    assert "Refresh 1688 QR" in html
    assert "Open full screenshot" in html
    assert "safe-token" not in html
    assert "const authBasePath=window.location.pathname" in html
    assert "const screenshotUrl=authBasePath+'/screenshot'" in html
    assert "const refreshQrUrl=authBasePath+'/refresh-qr'" in html
    assert "const freshQrUrl=authBasePath+'/start-fresh-qr'" in html
    assert "const restartUrl=authBasePath+'/restart'" in html
    assert "const checkLoginUrl=authBasePath+'/check-login'" in html
    assert "const checkWorkspaceUrl=authBasePath+'/check-workspace'" in html
    assert '>Check login now</button>' in html
    assert "I confirmed login on my phone / Check login now" in html
    assert "I completed phone binding / Check login now" in html
    assert "Check verification status" in html
    assert "Check workspace again" in html
    assert "Start fresh QR login" in html
    assert "checkLoginButton.textContent=checkLoginLabel(currentState.status)" in html
    assert "postAction(checkLoginUrl,checkLoginButton)" in html
    assert "workspace_verification_pending'?checkWorkspaceUrl" not in html
    assert "Restart auth browser" in html
    assert "Request verification code" in html
    assert "Enter 6-digit code" in html
    assert "Confirm code" in html
    assert "requestEmailCodeUrl=authBasePath+'/email-verification/request-code'" in html
    assert "submitEmailCodeUrl=authBasePath+'/email-verification/submit-code'" in html
    assert "X-1688-Auth-Action" in html
    assert "'fresh-qr'" in html
    assert "method:'POST'" in html
    assert "let actionError=''" in html
    assert "else if(actionError)" in html
    assert "data.status!==previousStatus){actionError='';}" in html
    assert (
        "if(!response.ok){if(data.status){render(data);}"
        "otpActionError=errorDetail(data);messageNode.textContent=otpActionError;"
        "messageNode.className='warning';return;}"
    ) in html
    assert "messageNode.textContent=otpActionError||emailVerificationMessage" in html
    assert "messageNode.textContent=otpActionError||currentState.message||phoneBindingRequiredMessage" in html
    assert "messageNode.textContent=otpActionError||securityVerificationMessage" in html
    assert "messageNode.textContent=otpActionError||'QR scanned. Confirm login on your phone.'" in html
    assert "Taobao requires an email verification code." in html
    assert (
        "Alibaba requires you to bind a mobile phone before login can finish. "
        "Complete this manually in the open browser, then click Check login now."
    ) in html
    assert "Browser process IDs" not in html
    assert "runtime_active" not in html
    assert "current_url" not in html
    assert "login_detection_reason" not in html
    assert "last_error" not in html

    pending_html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status="workspace_verification_pending",
        screenshot_available=True,
    )
    assert (
        "1688 opened the Buyer Workspace, but login could not yet be confirmed "
        "because the page did not finish loading or the authenticated controls "
        "were unavailable."
    ) in pending_html
    assert '>Check workspace again</button>' in pending_html
    assert 'id="start-fresh-qr" type="button" style=""' in pending_html
    assert (
        'id="refresh-qr" type="button" style="display:none"'
        in pending_html
    )

    email_html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status="email_verification_required",
        screenshot_available=True,
        masked_email="b***r@example.com",
    )
    assert "b***r@example.com" in email_html
    assert 'id="email-verification" style=""' in email_html
    assert 'id="auth-shot"' in email_html and 'style="display:none"' in email_html
    phone_binding_html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status="phone_binding_required",
        screenshot_available=True,
        post_otp_reason_code="email_otp_post_submit_phone_binding_required",
    )
    assert "I completed phone binding / Check login now" in phone_binding_html
    assert 'id="auth-shot"' in phone_binding_html
    assert 'style="display:none"' in phone_binding_html
    assert "buyer@example.com" not in auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status="email_verification_required",
        screenshot_available=False,
        masked_email="buyer@example.com",
    )


@pytest.mark.parametrize(
    ("status", "expected_label"),
    [
        (
            "waiting_for_phone_confirm",
            "I confirmed login on my phone / Check login now",
        ),
        (
            "phone_binding_required",
            "I completed phone binding / Check login now",
        ),
        ("security_verification_required", "Check verification status"),
        ("workspace_verification_pending", "Check workspace again"),
        ("waiting_for_scan", "Check login now"),
    ],
)
def test_check_login_button_uses_state_specific_public_wording(
    status: str,
    expected_label: str,
) -> None:
    html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0017",
        initial_status=status,
        screenshot_available=False,
    )

    assert auth_1688_route._check_login_button_label(status) == expected_label
    assert f'>{expected_label}</button>' in html


def test_status_with_missing_runtime_starts_browser_again(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=23, status="waiting_for_login", is_expired=False)

        async def require_session(_raw_token: str):
            return session

        class MissingRuntimeBroker:
            def __init__(self) -> None:
                self.start_calls = []

            async def get_runtime_state(self, received_session):
                assert received_session is session
                return AuthBrowserStatusView(23, "waiting", False, runtime_active=False)

            async def start(self, received_session):
                self.start_calls.append(received_session)
                return AuthBrowserStatusView(23, "browser_starting", False, runtime_active=True)

        broker = MissingRuntimeBroker()
        monkeypatch.setattr(auth_1688_route, "_require_reconcilable_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", broker)

        response = await auth_1688_route.get_1688_auth_status("safe-token")

        assert response.status_code == 200
        assert json.loads(response.body)["status"] == "browser_starting"
        assert "runtime_active" not in json.loads(response.body)
        assert broker.start_calls == [session]

    asyncio.run(run())


def test_failed_session_hides_internal_error_in_status_html_and_screenshot(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=31, status="failed", is_expired=False)
        failed = AuthBrowserStatusView(
            31,
            "failed",
            False,
            runtime_active=False,
            last_error="browser launch failed: profile lock remained",
        )

        async def require_session(_raw_token: str):
            return session

        class FailedBroker:
            async def get_runtime_state(self, _session):
                return failed

            async def get_screenshot(self, _session):
                return None

        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "_require_reconcilable_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", FailedBroker())

        status_response = await auth_1688_route.get_1688_auth_status("safe-token")
        screenshot_response = await auth_1688_route.get_1688_auth_screenshot("safe-token")
        html = auth_1688_route._auth_browser_page(
            raw_token="safe-token",
            masked_profile="client_****0031",
            initial_status=failed.status,
            screenshot_available=False,
            runtime_active=False,
        )

        assert "last_error" not in json.loads(status_response.body)
        assert failed.last_error not in status_response.body.decode("utf-8")
        assert screenshot_response.status_code == 409
        assert json.loads(screenshot_response.body) == {
            "ok": False,
            "status": "failed",
            "screenshot_available": False,
            "qr_expired": False,
            "qr_scanned": False,
            "phone_confirmation_pending": False,
            "masked_email": None,
            "email_code_request_cooldown_seconds": 0,
            "error": "auth_browser_failed",
            "message": "The auth browser failed. Restart it or create a new login link.",
        }
        assert failed.last_error not in html
        assert "Restart auth browser" in html

    asyncio.run(run())


def test_refresh_missing_runtime_restarts_valid_session(monkeypatch) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        session = SimpleNamespace(
            id=41,
            telegram_user_id=42,
            profile_dir="unused",
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            last_error=None,
            is_expired=False,
        )
        restart_calls = []

        async def fake_restart(received_session):
            restart_calls.append(received_session)
            return AuthBrowserStatusView(41, "browser_starting", False, runtime_active=True)

        async def no_processes(_user_id: int):
            return ()

        monkeypatch.setattr(broker, "restart_runtime_for_session", fake_restart)
        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)

        status = await broker.refresh_qr_for_session(session)

        assert status.status == "browser_starting"
        assert status.runtime_active is True
        assert restart_calls == [session]

    asyncio.run(run())


def test_manual_check_missing_runtime_without_browser_starts_runtime(monkeypatch) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        session = SimpleNamespace(
            id=45,
            telegram_user_id=42,
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )
        start_calls = []

        async def no_processes(_user_id: int):
            return ()

        async def fake_start(received_session):
            start_calls.append(received_session)
            return AuthBrowserStatusView(45, "browser_starting", False, runtime_active=True)

        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "start", fake_start)

        status = await broker.check_login_for_session(session)

        assert status.status == "browser_starting"
        assert status.runtime_active is True
        assert start_calls == [session]

    asyncio.run(run())


@pytest.mark.parametrize(
    "cold_status",
    [
        "workspace_verification_pending",
        "login_required",
        "security_verification_required",
    ],
)
def test_status_polling_does_not_restart_inactive_cold_result(
    monkeypatch,
    cold_status: str,
) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=24, status="waiting_for_login", is_expired=False)
        start_calls = []
        suppression_logs = []

        async def require_session(_raw_token: str):
            return session

        class InactiveColdBroker:
            async def get_runtime_state(self, received_session):
                assert received_session is session
                return AuthBrowserStatusView(
                    24,
                    cold_status,
                    False,
                    runtime_active=False,
                    login_detection_reason="cold_verification_pending",
                )

            async def start(self, received_session):
                start_calls.append(received_session)
                raise AssertionError("status polling restarted the auth browser")

        def record_suppression(received_session, status) -> None:
            suppression_logs.append((received_session, status.status))

        monkeypatch.setattr(
            auth_1688_route,
            "_require_reconcilable_auth_session",
            require_session,
        )
        monkeypatch.setattr(
            auth_1688_route,
            "user_1688_auth_browser_broker",
            InactiveColdBroker(),
        )
        monkeypatch.setattr(
            auth_1688_route,
            "log_automatic_warm_relaunch_suppressed",
            record_suppression,
        )

        response = await auth_1688_route.get_1688_auth_status("safe-token")

        assert response.status_code == 200
        assert json.loads(response.body)["status"] == cold_status
        assert start_calls == []
        assert suppression_logs == [(session, cold_status)]

    asyncio.run(run())


def test_workspace_reinspection_missing_runtime_never_starts_browser(
    monkeypatch,
) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()

        async def no_processes(_user_id: int):
            return ()

        async def forbidden_start(_session):
            raise AssertionError("workspace reinspection must not start a runtime")

        monkeypatch.setattr(broker_module, "_profile_process_ids", no_processes)
        monkeypatch.setattr(broker, "start", forbidden_start)
        session = SimpleNamespace(
            id=47,
            telegram_user_id=42,
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )

        status = await broker.check_workspace_for_session(session)

        assert status.status == "waiting"
        assert status.runtime_active is False
        assert broker._runtimes == {}

    asyncio.run(run())


def test_manual_check_missing_runtime_with_profile_browser_is_explicit_and_non_destructive(
    monkeypatch,
) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        session = SimpleNamespace(
            id=46,
            telegram_user_id=42,
            status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value,
            last_error=None,
        )

        async def profile_processes(_user_id: int):
            return (701, 702)

        async def must_not_start(_session):
            raise AssertionError("busy missing runtime must not start or clean the profile")

        monkeypatch.setattr(broker_module, "_profile_process_ids", profile_processes)
        monkeypatch.setattr(broker, "start", must_not_start)

        status = await broker.check_login_for_session(session)

        assert status.status == "stale_runtime"
        assert status.runtime_active is False
        assert status.browser_process_ids == (701, 702)
        assert status.last_error == "auth_runtime_missing_profile_busy"
        assert status.login_detection_reason == "auth_runtime_missing_profile_busy"

    asyncio.run(run())


def test_restart_endpoint_calls_broker_restart_method(monkeypatch) -> None:
    async def run() -> None:
        session = SimpleNamespace(id=51)

        async def require_session(_raw_token: str):
            return session

        class RestartBroker:
            def __init__(self) -> None:
                self.calls = []

            async def restart_runtime_for_session(self, received_session):
                self.calls.append(received_session)
                return AuthBrowserStatusView(51, "browser_starting", False, runtime_active=True)

        broker = RestartBroker()
        monkeypatch.setattr(auth_1688_route, "_require_accessible_auth_session", require_session)
        monkeypatch.setattr(auth_1688_route, "user_1688_auth_browser_broker", broker)

        response = await auth_1688_route.restart_1688_auth_browser("safe-token")

        assert response.status_code == 200
        assert json.loads(response.body)["restarted"] is True
        assert "runtime_active" not in json.loads(response.body)
        assert broker.calls == [session]

    asyncio.run(run())


def test_connect_cleanup_stops_old_runtime_then_cleans_exact_profile(monkeypatch) -> None:
    async def run() -> None:
        previous_session = SimpleNamespace(id=61)
        calls = []

        class CleanupBroker:
            async def stop_runtime_for_session(self, session):
                calls.append(("stop", session))

            async def cleanup_profile_runtime(self, profile_dir):
                calls.append(("cleanup", profile_dir))

        monkeypatch.setattr(
            broker_module,
            "user_1688_auth_browser_broker",
            CleanupBroker(),
        )

        await session_module._cleanup_existing_auth_runtime(
            previous_session=previous_session,
            profile_dir="C:/profiles/client_61",
        )

        assert calls == [
            ("stop", previous_session),
            ("cleanup", "C:/profiles/client_61"),
        ]

    asyncio.run(run())


def test_connected_detection_requires_authenticated_signal() -> None:
    async def run() -> None:
        public_product = FakeAuthPage(body_text="product price")
        public_product.url = "https://detail.1688.com/offer/123.html"
        connected_product = FakeAuthPage(
            body_text="product price",
            cookies=[{"name": "cookie2", "value": "authenticated"}],
        )
        connected_product.url = "https://detail.1688.com/offer/123.html"

        assert await detect_1688_auth_page_state(public_product) == "login_required"
        detection = await inspect_1688_auth_page(connected_product)
        assert detection.status == "login_required"
        assert detection.reason == "authenticated_cookie_hint_only"

    asyncio.run(run())


def test_browser_runtime_failure_persists_useful_last_error(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_failed.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        @asynccontextmanager
        async def failing_context(_profile_dir: Path, *, strict_close_result=None):
            raise RuntimeError("chromium launch failed for exact profile")
            yield  # pragma: no cover

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", failing_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        broker = User1688AuthBrowserBroker()

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert status.status == "failed"
        assert "RuntimeError" in (status.last_error or "")
        assert "chromium launch failed for exact profile" in (status.last_error or "")
        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.FAILED.value
        assert "chromium launch failed for exact profile" in (auth_record.last_error or "")
        await engine.dispose()

    asyncio.run(run())


def test_browser_display_failure_persists_only_safe_reason(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_display_failed.db")
        async with Session() as db_session:
            created = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token)
        assert consumed.session is not None

        sensitive_detail = (
            "Missing X server or $DISPLAY "
            "--user-data-dir=/private/client_42 token=do-not-log"
        )

        @asynccontextmanager
        async def failing_context(_profile_dir: Path, *, strict_close_result=None):
            raise RuntimeError(sensitive_detail)
            yield  # pragma: no cover

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", failing_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        broker = User1688AuthBrowserBroker()

        with caplog.at_level(logging.ERROR):
            await broker.start(consumed.session)
            await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert status.status == "failed"
        assert status.last_error == "auth_browser_display_unavailable"
        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.FAILED.value
        assert auth_record.last_error == "auth_browser_display_unavailable"
        assert "final_safe_reason=auth_browser_display_unavailable" in caplog.text
        assert sensitive_detail not in caplog.text
        assert "/private/client_42" not in caplog.text
        assert "do-not-log" not in caplog.text
        await engine.dispose()

    asyncio.run(run())


def test_display_failure_public_message_is_safe_and_specific() -> None:
    status = AuthBrowserStatusView(
        71,
        "failed",
        False,
        runtime_active=False,
        last_error="auth_browser_display_unavailable",
    )

    payload = auth_1688_route._status_payload(status)
    html = auth_1688_route._auth_browser_page(
        raw_token="safe-token",
        masked_profile="client_****0071",
        initial_status="failed",
        screenshot_available=False,
        initial_error_code="auth_browser_display_unavailable",
    )

    expected = (
        "The authentication browser display is unavailable. "
        "Please retry after the service is restored."
    )
    assert payload["message"] == expected
    assert "last_error" not in payload
    assert expected in html
    assert ":99" not in html
    assert "/tmp/.X11-unix" not in html


def test_stale_runtime_failure_cannot_overwrite_revoked_session(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_stale_failure.db")
        async with Session() as db_session:
            old = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed_old = await consume_user_1688_auth_session_token(old.raw_token)
        assert consumed_old.session is not None

        await session_module.revoke_user_1688_auth_sessions(42)
        async with Session() as db_session:
            new = await create_user_1688_auth_session(42, session=db_session)
            await db_session.commit()
        consumed_new = await consume_user_1688_auth_session_token(new.raw_token)
        assert consumed_new.session is not None

        transition = await session_module.mark_auth_session_failed(
            consumed_old.session.id,
            error="stale API runtime exited",
        )

        async with Session() as db_session:
            old_record = await db_session.get(User1688AuthSession, consumed_old.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
        assert old_record is not None
        assert transition.applied is False
        assert old_record.status == User1688AuthSessionStatus.REVOKED.value
        assert old_record.last_error is None
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        assert user_session.last_auth_error is None
        await engine.dispose()

    asyncio.run(run())


def test_stopping_runtime_object_cannot_write_failed(monkeypatch) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        runtime = broker_module._AuthBrowserRuntime(1, 42, Path("profile"), datetime.now(timezone.utc) + timedelta(minutes=5), stopping=True)
        broker._runtimes[1] = runtime
        writes = []

        async def fake_mark(*args, **kwargs):
            writes.append((args, kwargs))

        monkeypatch.setattr(broker_module, "mark_auth_session_failed", fake_mark)
        await broker._fail(runtime, "stale runtime")
        assert writes == []

    asyncio.run(run())


def test_registry_runtime_identity_mismatch_cannot_write_connected(monkeypatch) -> None:
    async def run() -> None:
        broker = User1688AuthBrowserBroker()
        registered = broker_module._AuthBrowserRuntime(1, 42, Path("profile"), datetime.now(timezone.utc) + timedelta(minutes=5))
        stale = broker_module._AuthBrowserRuntime(1, 42, Path("profile"), registered.expires_at)
        broker._runtimes[1] = registered
        writes = []

        async def fake_mark(*args, **kwargs):
            writes.append((args, kwargs))

        monkeypatch.setattr(broker_module, "mark_auth_session_connected", fake_mark)
        await broker._apply_page_detection(stale, detection=AuthPageDetection("connected", "https://m.1688.com", False, False, "connected"), screenshot_png=None, qr_expired=False, pages_count=1)
        assert writes == []

    asyncio.run(run())


def test_old_session_start_or_restart_does_not_stop_newer_runtime_or_delete_profile(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        root = tmp_path / "profiles"
        profile = root / "client_42"
        profile.mkdir(parents=True)
        cookie_marker = profile / "Cookies"
        cookie_marker.write_text("keep", encoding="utf-8")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(root))
        old = SimpleNamespace(id=1, telegram_user_id=42, profile_dir=str(profile), status=User1688AuthSessionStatus.WAITING_FOR_LOGIN.value, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), last_error=None, is_expired=False)
        broker = User1688AuthBrowserBroker()
        newer = broker_module._AuthBrowserRuntime(2, 42, profile, old.expires_at)
        broker._runtimes[2] = newer
        stop_calls = []
        cleanup_calls = []

        async def is_current(auth_session_id, *_args, **_kwargs):
            return auth_session_id == 2

        async def fake_stop(*args, **kwargs):
            stop_calls.append((args, kwargs))

        async def fake_cleanup(*args, **kwargs):
            cleanup_calls.append((args, kwargs))

        monkeypatch.setattr(broker_module, "_auth_session_is_current", is_current)
        monkeypatch.setattr(broker, "_stop_profile_runtimes", fake_stop)
        monkeypatch.setattr(broker, "cleanup_profile_runtime", fake_cleanup)
        assert (await broker.start(old)).status == "stale_runtime"
        with pytest.raises(AuthBrowserQrRefreshError):
            await broker.restart_runtime_for_session(old)
        assert broker._runtimes[2] is newer
        assert stop_calls == cleanup_calls == []
        assert cookie_marker.read_text(encoding="utf-8") == "keep"

    asyncio.run(run())


def test_expired_session_cannot_complete_cold_verification(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_expiry_connected.db")
        base_time = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        async with Session() as db_session:
            created = await create_user_1688_auth_session(
                42,
                now=base_time,
                expires_in=timedelta(seconds=1),
                session=db_session,
            )
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token, now=base_time)
        assert consumed.session is not None

        page = _buyer_workspace_page(
            cookies=[{"name": "tracknick", "value": "buyer42"}],
        )

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            try:
                yield FakeAuthContext(page)
            finally:
                _finish_strict_shutdown(strict_close_result)

        async def fake_cleanup(_user_id: int):
            return SimpleNamespace(final_busy=False)

        initial_navigation_urls: list[str] = []

        async def keep_authenticated_page(_page, url: str):
            initial_navigation_urls.append(url)
            return broker_module._InitialLoginNavigationResult(
                preserve_page_state=True,
            )

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(
            broker_module,
            "_navigate_to_initial_login",
            keep_authenticated_page,
        )
        broker = User1688AuthBrowserBroker(clock=lambda: base_time + timedelta(seconds=2))

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        async with Session() as db_session:
            auth_record = await db_session.get(User1688AuthSession, consumed.session.id)
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record is not None
        assert status.status != "connected"
        assert initial_navigation_urls == [
            "https://login.1688.com/member/signin.htm"
        ]
        assert all("?" not in url for url in initial_navigation_urls)
        assert all("/home" not in url for url in initial_navigation_urls)
        assert auth_record.status == User1688AuthSessionStatus.WAITING_FOR_LOGIN.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.WAITING_FOR_LOGIN.value
        await engine.dispose()

    asyncio.run(run())


def test_auth_browser_timeout_closes_context_cleans_profile_and_marks_expired(monkeypatch, tmp_path: Path) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv("PUBLIC_1688_AUTH_BASE_URL", "https://auth.example.com/auth/1688")
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(tmp_path, monkeypatch, "broker_timeout.db")
        base_time = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        async with Session() as db_session:
            created = await create_user_1688_auth_session(
                42,
                now=base_time,
                expires_in=timedelta(seconds=1),
                session=db_session,
            )
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token, now=base_time)
        assert consumed.session is not None

        page = FakeAuthPage()
        context_closed = False

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                self.held = False

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            return lease

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal context_closed
            try:
                yield FakeAuthContext(page)
            finally:
                context_closed = True
                _finish_strict_shutdown(strict_close_result)

        cleanup_calls: list[int] = []

        async def fake_cleanup(user_id: int):
            cleanup_calls.append(user_id)
            return SimpleNamespace(final_busy=False)

        current_time = [base_time]

        def clock() -> datetime:
            return current_time[0]

        async def advance_time(_seconds: float) -> None:
            current_time[0] = base_time + timedelta(seconds=2)

        async def waiting_state(_page, **_kwargs):
            return AuthPageDetection(
                status="waiting_for_scan",
                current_url=str(_page.url),
                qr_scanned=False,
                phone_confirmation_pending=False,
                reason="login_form_visible",
            )

        monkeypatch.setattr(broker_module, "open_persistent_1688_context_for_profile", fake_context)
        monkeypatch.setattr(broker_module, "acquire_1688_browser_profile_lock", fake_acquire)
        monkeypatch.setattr(broker_module, "_cleanup_profile", fake_cleanup)
        monkeypatch.setattr(broker_module, "inspect_1688_auth_page", waiting_state)
        broker = User1688AuthBrowserBroker(
            poll_interval_seconds=0.05,
            clock=clock,
            sleep=advance_time,
        )

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        assert context_closed is True
        assert cleanup_calls == [42, 42]
        assert lease.held is False

        async with Session() as db_session:
            auth_record = (
                await db_session.execute(select(User1688AuthSession).where(User1688AuthSession.id == consumed.session.id))
            ).scalar_one()
            user_session = await get_user_1688_session(42, session=db_session)
        assert auth_record.status == User1688AuthSessionStatus.EXPIRED.value
        assert user_session is not None
        assert user_session.auth_status == User1688AuthStatus.EXPIRED.value
        await engine.dispose()

    asyncio.run(run())


def test_normal_entry_is_approved_bare_login_and_not_historical_home(
    monkeypatch,
) -> None:
    monkeypatch.setenv(
        "SUPPLIER_1688_AUTH_LOGIN_URL",
        "https://login.1688.com/member/signin.htm",
    )

    entry = broker_module._approved_fresh_qr_login_url()
    historical_home = broker_module._canonical_initial_workspace_entry_url()
    historical_rule = broker_module._work_1688_buyer_workspace_route_rule(
        historical_home
    )

    assert entry == "https://login.1688.com/member/signin.htm"
    assert "?" not in entry
    assert "/home" not in entry
    assert all(
        parameter not in entry
        for parameter in ("Done=", "target=", "return_url=", "redirect_url=")
    )
    assert historical_home == "https://work.1688.com/home"
    assert historical_rule.accepted is True
    assert historical_rule.rule_category == "buyer_workspace_home"


@pytest.mark.parametrize(
    "configured_entry",
    [
        "http://work.1688.com/home",
        "https://example.invalid/home",
        "https://user@work.1688.com/home",
        "https://work.1688.com/home#fragment",
        "https://work.1688.com/home?spm=workspace.navigation",
        "https://work.1688.com/",
    ],
    ids=[
        "non-https",
        "wrong-host",
        "credentials",
        "fragment",
        "query",
        "root",
    ],
)
def test_blank_login_target_rejects_noncanonical_workspace_entry(
    monkeypatch,
    configured_entry: str,
) -> None:
    monkeypatch.setenv("SUPPLIER_1688_AUTH_VERIFY_URL", configured_entry)

    with pytest.raises(
        ValueError,
        match="canonical Buyer Workspace entry is not approved",
    ):
        broker_module._canonical_initial_workspace_entry_url()


def test_initial_bare_login_navigation_preserves_server_workspace_page() -> None:
    async def run() -> None:
        page = _buyer_workspace_page()
        FakeAuthContext(page)
        page.url = "about:blank"

        async def server_redirect(url: str, **_kwargs):
            page.actions.append(f"goto:{url}")
            page.url = (
                "https://work.1688.com/?tracelog="
                f"{_SERVER_BLANK_LOGIN_TRACE}"
            )
            return None

        page.goto = server_redirect

        result = await broker_module._navigate_to_initial_login(
            page,
            broker_module._approved_fresh_qr_login_url(),
        )

        assert result.terminal_failure_reason is None
        assert result.preserve_page_state is True
        assert page.actions == ["goto:https://login.1688.com/member/signin.htm"]
        assert not any(action.startswith("reload") for action in page.actions)

    asyncio.run(run())


def test_loaded_initial_http_404_is_not_retried_and_remains_workspace_error() -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="")
        FakeAuthContext(page)
        calls = 0

        async def loaded_404(_url: str, **_kwargs):
            nonlocal calls
            calls += 1
            page.url = "https://work.1688.com/error/404.htm"
            page.body_text = "not found"
            return SimpleNamespace(status=404)

        page.goto = loaded_404

        result = await broker_module._navigate_to_initial_login(
            page,
            broker_module._approved_fresh_qr_login_url(),
        )
        metadata = broker_module._safe_auth_url_metadata(page.url)
        target, status_category = broker_module._validated_cold_workspace_target(
            page.url
        )

        assert calls == 1
        assert result.terminal_failure_reason is None
        assert result.preserve_page_state is False
        assert metadata["path_category"] == "workspace_error"
        assert metadata["workspace_path_rule_category"] == "workspace_error"
        assert target is None
        assert status_category == "rejected_unapproved_path"

    asyncio.run(run())


def test_initial_login_navigation_retries_one_transient_timeout_on_same_page(
    monkeypatch,
    caplog,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="")
        context = FakeAuthContext(page)
        calls: list[tuple[int, int, str]] = []

        async def sequenced_goto(url: str, **_kwargs):
            calls.append((id(page), id(page.context), url))
            page.actions.append("initial_goto")
            if len(calls) == 1:
                raise RuntimeError(
                    "Page.goto: net::ERR_TIMED_OUT at "
                    "https://login.invalid/?token=raw-token-value "
                    "buyer@example.com +15551234567 account-42 client_42"
                )
            page.url = url
            page.body_text = "\u626b\u7801\u767b\u5f55"
            return None

        async def browser_must_not_be_created(*_args, **_kwargs):
            raise AssertionError("initial retry must not create another browser")

        page.goto = sequenced_goto
        monkeypatch.setattr(
            broker_module,
            "_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS",
            0,
        )
        monkeypatch.setattr(
            broker_module,
            "open_persistent_1688_context_for_profile",
            browser_must_not_be_created,
        )
        caplog.set_level("INFO", logger=broker_module._auth_event_logger.name)

        result = await broker_module._navigate_to_initial_login(
            page,
            broker_module._approved_fresh_qr_login_url(),
        )

        assert result.terminal_failure_reason is None
        assert len(calls) == 2
        assert calls == [
            (id(page), id(context), "https://login.1688.com/member/signin.htm"),
            (id(page), id(context), "https://login.1688.com/member/signin.htm"),
        ]
        assert context.pages == [page]
        logs = "\n".join(
            record.getMessage()
            for record in caplog.records
            if record.name == broker_module._auth_event_logger.name
        )
        assert '"event":"initial_login_navigation_transient_failure"' in logs
        assert '"event":"initial_login_navigation_retry_scheduled"' in logs
        assert '"event":"initial_login_navigation_recovered"' in logs
        assert logs.count('"event":"initial_login_navigation_started"') == 2
        for secret in (
            "https://",
            "raw-token-value",
            "buyer@example.com",
            "+15551234567",
            "account-42",
            "client_42",
            "ERR_TIMED_OUT",
        ):
            assert secret not in logs

    asyncio.run(run())


@pytest.mark.parametrize(
    ("surface", "preserve_page_state"),
    [
        ("qr", False),
        ("challenge", True),
        ("workspace", True),
    ],
)
def test_initial_login_partial_navigation_evidence_suppresses_retry(
    monkeypatch,
    surface: str,
    preserve_page_state: bool,
) -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="")
        FakeAuthContext(page)
        calls = 0

        async def partial_goto(_url: str, **_kwargs):
            nonlocal calls
            calls += 1
            if surface == "qr":
                page.url = "https://login.1688.com/member/signin.htm"
                page.body_text = "\u626b\u7801\u767b\u5f55"
            elif surface == "challenge":
                page.url = "https://aq.taobao.com/"
                page.body_text = "\u4eba\u673a\u9a8c\u8bc1"
            else:
                page.url = "https://work.1688.com/home"
                page.title_text = "1688-\u4e70\u5bb6\u5de5\u4f5c\u53f0"
                page.body_text = (
                    "\u4e70\u5bb6\u5de5\u4f5c\u53f0 "
                    "\u6211\u76841688 \u6211\u7684\u8ba2\u5355"
                )
            raise RuntimeError("Page.goto: net::ERR_CONNECTION_RESET")

        page.goto = partial_goto
        monkeypatch.setattr(
            broker_module,
            "_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS",
            0,
        )

        result = await broker_module._navigate_to_initial_login(
            page,
            "https://login.1688.com/member/signin.htm",
        )

        assert result.terminal_failure_reason is None
        assert result.preserve_page_state is preserve_page_state
        assert calls == 1

    asyncio.run(run())


def test_initial_login_two_transient_failures_are_terminal_and_clean(
    monkeypatch,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        profile_root = tmp_path / "browser_profiles_commercial"
        monkeypatch.setenv(
            "PUBLIC_1688_AUTH_BASE_URL",
            "https://auth.example.com/auth/1688",
        )
        monkeypatch.setenv("SUPPLIER_1688_PROFILE_ROOT", str(profile_root))
        engine, Session = await _make_db(
            tmp_path,
            monkeypatch,
            "initial_navigation_exhausted.db",
        )
        now = datetime.now(timezone.utc)
        async with Session() as db_session:
            created = await create_user_1688_auth_session(
                42,
                now=now,
                expires_in=timedelta(minutes=5),
                session=db_session,
            )
            await db_session.commit()
        consumed = await consume_user_1688_auth_session_token(created.raw_token, now=now)
        assert consumed.session is not None

        page = FakeAuthPage(body_text="")
        context_open_count = 0
        context_closed = False
        goto_calls = 0

        async def failed_goto(_url: str, **_kwargs):
            nonlocal goto_calls
            goto_calls += 1
            raise RuntimeError("Page.goto: net::ERR_NETWORK_CHANGED")

        page.goto = failed_goto

        class FakeLease:
            acquired = True
            held = True

            def release(self) -> None:
                self.held = False

        lease = FakeLease()

        async def fake_acquire(**_kwargs):
            return lease

        @asynccontextmanager
        async def fake_context(_profile_dir: Path, *, strict_close_result=None):
            nonlocal context_open_count, context_closed
            context_open_count += 1
            try:
                yield FakeAuthContext(page)
            finally:
                context_closed = True
                _finish_strict_shutdown(strict_close_result)

        broker = User1688AuthBrowserBroker(clock=lambda: now)
        cleanup_calls: list[Path] = []

        async def fake_cleanup(profile_dir: Path):
            cleanup_calls.append(profile_dir)

        monkeypatch.setattr(
            broker_module,
            "_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS",
            0,
        )
        monkeypatch.setattr(
            broker_module,
            "open_persistent_1688_context_for_profile",
            fake_context,
        )
        monkeypatch.setattr(
            broker_module,
            "acquire_1688_browser_profile_lock",
            fake_acquire,
        )
        monkeypatch.setattr(broker, "cleanup_profile_runtime", fake_cleanup)

        await broker.start(consumed.session)
        await broker.wait_until_complete(consumed.session.id)
        status = await broker.get_runtime_state(consumed.session)

        assert status.status == "failed"
        assert status.last_error == "initial_login_navigation_transient_failure"
        assert status.runtime_active is False
        assert goto_calls == 2
        assert context_open_count == 1
        assert context_closed is True
        assert len(cleanup_calls) == 2
        assert lease.held is False
        async with Session() as db_session:
            auth_record = await db_session.get(
                User1688AuthSession,
                consumed.session.id,
            )
        assert auth_record is not None
        assert auth_record.status == User1688AuthSessionStatus.FAILED.value
        assert (
            auth_record.last_error
            == "initial_login_navigation_transient_failure"
        )

        start_calls = []

        async def forbidden_start(session):
            start_calls.append(session)
            raise AssertionError("GET status must not restart a failed runtime")

        async def require_session(_raw_token: str):
            return consumed.session

        monkeypatch.setattr(broker, "start", forbidden_start)
        monkeypatch.setattr(
            auth_1688_route,
            "_require_reconcilable_auth_session",
            require_session,
        )
        monkeypatch.setattr(
            auth_1688_route,
            "user_1688_auth_browser_broker",
            broker,
        )
        response = await auth_1688_route.get_1688_auth_status("safe-token")
        assert response.status_code == 200
        assert json.loads(response.body)["status"] == "failed"
        assert start_calls == []
        await engine.dispose()

    asyncio.run(run())


def test_initial_login_non_transient_error_is_not_retried(monkeypatch) -> None:
    async def run() -> None:
        page = FakeAuthPage(body_text="")
        FakeAuthContext(page)
        calls = 0

        async def failed_goto(_url: str, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID")

        page.goto = failed_goto
        monkeypatch.setattr(
            broker_module,
            "_INITIAL_LOGIN_NAVIGATION_RETRY_BACKOFF_SECONDS",
            0,
        )

        result = await broker_module._navigate_to_initial_login(
            page,
            "https://login.1688.com/member/signin.htm",
        )

        assert calls == 1
        assert (
            result.terminal_failure_reason
            == "initial_login_navigation_non_transient_failure"
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Page.goto: net::ERR_TIMED_OUT", "net_timeout"),
        ("Page.goto: net::ERR_CONNECTION_RESET", "connection_reset"),
        ("Page.goto: net::ERR_CONNECTION_CLOSED", "connection_closed"),
        ("Page.goto: net::ERR_NETWORK_CHANGED", "network_changed"),
        ("Page.goto: net::ERR_NAME_NOT_RESOLVED", "temporary_dns_failure"),
        ("Page.goto: net::ERR_CERT_AUTHORITY_INVALID", None),
        ("Page.goto: net::ERR_CONNECTION_REFUSED", None),
    ],
)
def test_initial_login_retryable_error_policy_is_allowlisted(
    message: str,
    expected: str | None,
) -> None:
    assert (
        broker_module._initial_login_navigation_error_category(
            RuntimeError(message)
        )
        == expected
    )
