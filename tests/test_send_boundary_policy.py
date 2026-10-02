from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

from app.bot.hello_1688 import hello_1688_handler
from app.browser.hello_1688 import run_hello_1688
from app.services.supplier_chat.negotiation_service import SupplierNegotiationService
from src.services.negotiator_agent import SupplierNegotiatorAgent


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_HANDLER_CALLS = {
    "send_1688_message_with_uc",
    "send_saved_1688_chat_message_with_uc",
    "send_message_in_open_1688_chat",
    "send_keys",
    "fill",
    "press",
    "paste",
    "click",
}


def _run_async(test):
    @wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return wrapper


def _registered_router_modules() -> set[str]:
    runner_tree = ast.parse((ROOT / "app" / "bot" / "runner.py").read_text(encoding="utf-8"))
    aliases: dict[str, str] = {}
    included_aliases: set[str] = set()
    for node in ast.walk(runner_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for imported in node.names:
                if imported.name == "router":
                    aliases[imported.asname or imported.name] = node.module
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "router_names" for target in node.targets
        ):
            if isinstance(node.value, ast.List):
                for item in node.value.elts:
                    if isinstance(item, ast.Tuple) and len(item.elts) == 2 and isinstance(item.elts[1], ast.Name):
                        included_aliases.add(item.elts[1].id)
    return {aliases[alias] for alias in included_aliases}


def _module_path(module_name: str) -> Path:
    return ROOT.joinpath(*module_name.split(".")).with_suffix(".py")


def _registered_handlers() -> dict[str, tuple[str, ast.AsyncFunctionDef]]:
    handlers: dict[str, tuple[str, ast.AsyncFunctionDef]] = {}
    for module_name in _registered_router_modules():
        tree = ast.parse(_module_path(module_name).read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                    continue
                if decorator.func.attr == "message" and decorator.args:
                    command_call = decorator.args[0]
                    if (
                        isinstance(command_call, ast.Call)
                        and isinstance(command_call.func, ast.Name)
                        and command_call.func.id == "Command"
                        and command_call.args
                        and isinstance(command_call.args[0], ast.Constant)
                        and isinstance(command_call.args[0].value, str)
                    ):
                        handlers[f"/{command_call.args[0].value}"] = (module_name, node)
                elif decorator.func.attr == "callback_query" and "send" in node.name:
                    handlers[f"callback:{node.name}"] = (module_name, node)
    return handlers


def _call_names(function: ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
    return names


def test_actual_registered_supplier_message_boundaries_are_classified_and_no_handler_drives_dom() -> None:
    handlers = _registered_handlers()
    supplier_boundary_names = {
        name
        for name in handlers
        if name.startswith("callback:")
        or name
        in {
            "/hello_1688",
            "/negotiate",
            "/open_chat",
            "/negotiation_reply",
            "/send_1688_reply",
            "/new",
            "/send_1688_initial",
            "/negotiate_1688",
            "/supplier_chat",
            "/supplier_prepare_message",
            "/supplier_send_message",
        }
    }
    classifications = {
        "/hello_1688": "fails_closed",
        "/negotiate": "legacy_worker_fails_closed",
        "/open_chat": "manual_browser_only",
        "/negotiation_reply": "draft_only",
        "/send_1688_reply": "canonical_claimed_approval",
        "/new": "draft_only",
        "/send_1688_initial": "canonical_claimed_approval",
        "/negotiate_1688": "draft_only",
        "/supplier_chat": "analysis_only",
        "/supplier_prepare_message": "retired",
        "/supplier_send_message": "fails_closed",
        "callback:supplier_send_approve_callback": "fails_closed",
        "callback:supplier_send_cancel_callback": "cancel_only",
        "callback:watch_send_callback": "canonical_claimed_approval",
    }
    assert classifications.keys() == supplier_boundary_names

    for route_name, (module_name, function) in handlers.items():
        direct_calls = _call_names(function) & FORBIDDEN_HANDLER_CALLS
        assert not direct_calls, f"{route_name} in {module_name} directly invokes {sorted(direct_calls)}"

    # 3a-1b: the claimed approval send lives in the shared core used by both
    # the /send_1688_reply command and the notification [Send] button.
    def _module_function(module_name: str, function_name: str) -> ast.AsyncFunctionDef:
        tree = ast.parse(_module_path(module_name).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name:
                return node
        raise AssertionError(f"{module_name}.{function_name} not found")

    assert "_send_latest_pending_reply_core" in _call_names(handlers["/send_1688_reply"][1])
    assert "_send_latest_pending_reply_core" in _call_names(
        handlers["callback:watch_send_callback"][1]
    )
    core_calls = _call_names(
        _module_function("app.bot.negotiation_1688", "_send_latest_pending_reply_core")
    )
    assert "send_latest_pending_reply" in core_calls
    assert "issue_pending_1688_send_approval" in core_calls
    assert "send_latest_pending_reply" in _call_names(handlers["/send_1688_initial"][1])
    assert "send_first_message" in _call_names(handlers["/new"][1])
    assert "send_first_message" in _call_names(handlers["/negotiate_1688"][1])


@_run_async
async def test_hello_and_legacy_service_surfaces_fail_closed_without_browser_sender() -> None:
    answers: list[str] = []

    class FakeMessage:
        async def answer(self, text: str, **kwargs) -> None:
            answers.append(text)

    await hello_1688_handler(FakeMessage())  # type: ignore[arg-type]
    assert "/new" in answers[-1]

    hello_result = await run_hello_1688("https://detail.1688.com/offer/1.html", 1)
    assert hello_result.message_sent is False
    assert hello_result.error == "explicit_approval_required"

    class ExplodingBrowser:
        async def send_message(self, **kwargs):
            raise AssertionError("legacy service must not reach a browser sender")

        async def open_chat_session(self, **kwargs):
            raise AssertionError("legacy worker must not open a browser")

    legacy_service = SupplierNegotiationService(browser_controller=ExplodingBrowser())
    blocked = await legacy_service.send_message_for_url(
        telegram_id=1,
        username="buyer",
        supplier_url="https://detail.1688.com/offer/1.html",
        request_text="price",
    )
    assert blocked.sent is False
    assert blocked.blocked_reason == "legacy_supplierchat_retired"
    approval = await legacy_service.approve_pending_send(telegram_id=1, username="buyer")
    assert approval.sent is False

    worker_result = await SupplierNegotiatorAgent(
        browser=ExplodingBrowser(),
        llm=SimpleNamespace(),
    ).run(telegram_id=1, product_url="https://detail.1688.com/offer/1.html")
    assert worker_result.status == "PENDING_HUMAN_REVIEW"


def test_fail_closed_surfaces_contain_no_irreversible_browser_call_symbols() -> None:
    sources = "\n".join(
        textwrap.dedent(source)
        for source in (
            inspect.getsource(SupplierNegotiationService.send_message_for_url),
            inspect.getsource(SupplierNegotiationService.approve_pending_send),
            inspect.getsource(SupplierNegotiationService.process_supplier_url),
            inspect.getsource(SupplierNegotiationService.send_first_contact_message_for_url),
            inspect.getsource(SupplierNegotiatorAgent.run),
        )
    )
    tree = ast.parse(sources)
    all_calls = {
        (node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
    }
    assert not (
        all_calls
        & {
            "send_1688_message_with_uc",
            "send_saved_1688_chat_message_with_uc",
            "send_message_in_open_1688_chat",
            "send_message",
        }
    )
