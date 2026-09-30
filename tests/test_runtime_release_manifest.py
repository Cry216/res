from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "deploy/runtime/techno1688-runtime-manifest.txt"
BASELINE_COMMIT = "b0a36b9fcd5cbeb60c6918769ba09d80e6ebe8d5"
TARGET_COMMIT = "0f75ec9bed3801ee182c879558f3bd345bcb131f"

# This is the exact incomplete Gate F release list. Keeping it here makes the
# production failure reproducible and prevents a one-file-at-a-time repair.
OLD_INCOMPLETE_MANIFEST = (
    "app/api/access_log_privacy.py",
    "app/api/main.py",
    "app/api/routes/auth_1688.py",
    "app/bot/admin_logs.py",
    "app/browser/uc_profile_session.py",
    "app/core/config.py",
    "app/db/repositories.py",
    "app/services/interactive_connect_access.py",
    "app/services/interactive_display_lease.py",
    "app/services/production_1688_auth_service.py",
    "app/services/send_1688_reply_service.py",
    "app/services/uc_connect_service.py",
    "app/services/user_1688_auth_browser_service.py",
    "app/services/user_1688_session_service.py",
    "requirements.txt",
    "scripts/commercial/run_api_vps.sh",
)

EXPECTED_SYSTEMD_FILES = (
    "deploy/systemd/techno1688-api-recovery.service.d/secure-edge.conf",
    "deploy/systemd/techno1688-bot-recovery.service.d/secure-edge.conf",
)
EXPECTED_NGINX_FILES = (
    "deploy/nginx/techno1688-http-bootstrap.conf",
    "deploy/nginx/techno1688.conf",
)
EXPECTED_CERTBOT_FILES = (
    "deploy/certbot/renewal-hooks/deploy/techno1688-nginx-reload",
)
ENTRYPOINT_IMPORTS = {
    "api": "app.api.main",
    "bot": "run_bot",
    "uc_connect": "app.services.uc_connect_service",
    "auth_verifier": "app.services.production_1688_auth_service",
    "browser_status": "app.bot.admin_logs",
    "diagnostic": "app.services.chat_open_diagnostic_service",
    "send": "app.services.send_1688_reply_service",
    "manual_reply_check": "app.services.check_1688_reply_service",
    "reply_watch": "app.services.watch_1688_reply_service",
}


def _git_bytes(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def _manifest_paths() -> tuple[str, ...]:
    return tuple(
        line.strip()
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def _target_runtime_delta() -> set[str]:
    changed = _git_bytes(
        "diff",
        "--name-only",
        BASELINE_COMMIT,
        TARGET_COMMIT,
        "--",
        "app",
        "scripts/commercial",
        "requirements.txt",
    ).decode("utf-8").splitlines()
    return {
        path
        for path in changed
        if (path.startswith("app/") and path.endswith(".py"))
        or path == "requirements.txt"
        or path == "scripts/commercial/run_api_vps.sh"
    }


def _extract_baseline(destination: Path) -> None:
    archive = _git_bytes(
        "-c",
        "core.autocrlf=false",
        "archive",
        "--format=tar",
        BASELINE_COMMIT,
    )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        tar.extractall(destination, filter="data")


def _overlay_target(destination: Path, paths: tuple[str, ...]) -> None:
    for relative in paths:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_git_bytes("cat-file", "blob", f"{TARGET_COMMIT}:{relative}"))


def _synthetic_tree(tmp_path: Path, paths: tuple[str, ...]) -> Path:
    tree = tmp_path / "synthetic"
    tree.mkdir()
    _extract_baseline(tree)
    _overlay_target(tree, paths)
    return tree


def _import_environment(tree: Path) -> dict[str, str]:
    environment = os.environ.copy()
    inherited = environment.get("PYTHONPATH", "")
    environment.update(
        {
            "PYTHONPATH": os.pathsep.join(
                part for part in (str(tree), str(tree / "src"), inherited) if part
            ),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "PUBLIC_1688_AUTH_BASE_URL": "https://techno1688.duckdns.org/auth/1688",
            "SUPPLIER_1688_PROFILE_ROOT": str(tree / "synthetic_profiles"),
        }
    )
    return environment


def _import_module(tree: Path, module: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=tree,
        env=_import_environment(tree),
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )


def _module_path(tree: Path, module: str) -> Path | None:
    relative = Path(*module.split("."))
    module_file = tree / relative.with_suffix(".py")
    if module_file.is_file():
        return module_file
    package_file = tree / relative / "__init__.py"
    return package_file if package_file.is_file() else None


def _internal_import_closure(tree: Path) -> tuple[set[str], set[str]]:
    pending = list(ENTRYPOINT_IMPORTS.values())
    visited: set[str] = set()
    unresolved: set[str] = set()
    while pending:
        module = pending.pop()
        if module in visited:
            continue
        path = _module_path(tree, module)
        if path is None:
            unresolved.add(module)
            continue
        visited.add(module)
        parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        package_parts = (
            module.split(".")
            if path.name == "__init__.py"
            else module.split(".")[:-1]
        )
        for node in ast.walk(parsed):
            candidates: list[str] = []
            if isinstance(node, ast.Import):
                candidates.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    keep = len(package_parts) - (node.level - 1)
                    prefix = package_parts[: max(0, keep)]
                    suffix = (node.module or "").split(".") if node.module else []
                    base = ".".join(prefix + suffix)
                else:
                    base = node.module or ""
                if base:
                    candidates.append(base)
                    candidates.extend(
                        f"{base}.{alias.name}"
                        for alias in node.names
                        if alias.name != "*"
                    )
            for candidate in candidates:
                if not candidate.startswith(("app.", "src.")) and candidate not in {
                    "app",
                    "src",
                    "run_bot",
                }:
                    continue
                if _module_path(tree, candidate) is not None:
                    pending.append(candidate)
                elif candidate in {"app", "src"}:
                    unresolved.add(candidate)
    return visited, unresolved


def test_runtime_manifest_is_the_complete_target_delta() -> None:
    paths = _manifest_paths()
    assert len(paths) == len(set(paths))
    assert set(paths) == _target_runtime_delta()
    assert "app/browser/profile_identity.py" in paths
    assert "requirements.txt" in paths
    assert "scripts/commercial/run_api_vps.sh" in paths

    forbidden_parts = {
        "tests",
        "docs",
        "diagnostics",
        "browser_profiles",
        "browser_profiles_commercial",
        "data",
        "exports",
        "backups",
    }
    forbidden_names = {
        ".env",
        "cookies",
        "preferences",
        "local state",
        "secure preferences",
        "playwright_storage_state.json",
    }
    for relative in paths:
        path = Path(relative)
        assert not forbidden_parts.intersection(part.lower() for part in path.parts)
        assert path.name.lower() not in forbidden_names
        subprocess.run(
            ["git", "cat-file", "-e", f"{TARGET_COMMIT}:{relative}"],
            cwd=ROOT,
            check=True,
        )

    assert not set(paths).intersection(EXPECTED_SYSTEMD_FILES)
    assert not set(paths).intersection(EXPECTED_NGINX_FILES)
    assert not set(paths).intersection(EXPECTED_CERTBOT_FILES)


def test_old_manifest_reproduces_missing_profile_identity(tmp_path: Path) -> None:
    tree = _synthetic_tree(tmp_path, OLD_INCOMPLETE_MANIFEST)
    result = _import_module(tree, "app.api.main")

    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr
    assert "app.browser.profile_identity" in result.stderr


def test_corrected_manifest_supports_all_release_entrypoint_imports(tmp_path: Path) -> None:
    tree = _synthetic_tree(tmp_path, _manifest_paths())
    failures: dict[str, str] = {}
    for label, module in ENTRYPOINT_IMPORTS.items():
        result = _import_module(tree, module)
        if result.returncode:
            failures[label] = result.stderr
    assert not failures


def test_corrected_manifest_has_no_unresolved_internal_imports(tmp_path: Path) -> None:
    tree = _synthetic_tree(tmp_path, _manifest_paths())
    closure, unresolved = _internal_import_closure(tree)

    assert not unresolved
    assert set(ENTRYPOINT_IMPORTS.values()).issubset(closure)
    for required in (
        "app.browser.profile_identity",
        "app.browser.uc_profile_session",
        "app.services.interactive_connect_access",
        "app.services.interactive_display_lease",
        "app.services.production_1688_auth_service",
        "app.services.uc_connect_service",
    ):
        assert required in closure


def test_corrected_manifest_python_files_py_compile(tmp_path: Path) -> None:
    tree = _synthetic_tree(tmp_path, _manifest_paths())
    python_files = [str(tree / path) for path in _manifest_paths() if path.endswith(".py")]
    cache = tmp_path / "pycache"
    environment = _import_environment(tree)
    environment["PYTHONPYCACHEPREFIX"] = str(cache)
    result = subprocess.run(
        [sys.executable, "-m", "py_compile", *python_files],
        cwd=tree,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
