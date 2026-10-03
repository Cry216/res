"""Phase 3a-1e guardrail: client-facing hint texts use short command aliases.

Sweeps string constants of the client-facing bot/formatter modules and
forbids long command names in client-visible strings.  Audit-journal
``command=`` kwargs and docstrings stay allowed: they are journal/operator
surfaces, not client-facing output.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Client-facing modules whose string constants must carry short aliases only.
MODULES = (
    "app/bot/handlers.py",
    "app/bot/negotiation_1688.py",
    "app/bot/deal_brief.py",
    "app/bot/supplier_chat.py",
    "app/bot/keyboards.py",
    "app/bot/formatters.py",
    "app/bot/command_menu.py",
    "app/bot/product_result_formatter.py",
    "app/services/watch_1688_reply_service.py",
    "app/services/negotiation_summary_service.py",
)

LONG_COMMANDS = (
    "/send_1688_initial",
    "/send_1688_reply",
    "/check_1688_reply",
    "/pending_1688_reply",
    "/summary_1688",
    "/negotiation_list",
    "/unwatch_1688",
)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _audit_command_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if (
                kw.arg == "command"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                ids.add(id(kw.value))
    return ids


def test_client_facing_hints_use_short_command_aliases() -> None:
    problems: list[str] = []
    for rel in MODULES:
        path = ROOT / rel
        assert path.exists(), f"missing client-facing module: {rel}"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _docstring_node_ids(tree) | _audit_command_node_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in skip:
                continue
            for long_name in LONG_COMMANDS:
                if long_name in node.value:
                    problems.append(f"{rel}: {long_name} inside {node.value[:80]!r}")
    assert not problems, (
        "long command names leaked into client-facing strings:\n" + "\n".join(problems)
    )
