"""Mechanical AST guardrails for pc-control layer boundaries and invariants."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROD_TARGETS: tuple[Path, ...] = (
    ROOT / "core",
    ROOT / "desktop",
    ROOT / "system",
    ROOT / "vds_bot",
    ROOT / "agent.py",
    ROOT / "boot_agent.py",
)
INTERNAL_PACKAGES: frozenset[str] = frozenset({"core", "desktop", "system", "vds_bot"})
TESTS_ROOT = ROOT / "tests"
MAX_MODULE_LOC = 500
MAX_FUNCTION_LOC = 80
_SKIP_PARTS = {".venv", "venv", "__pycache__", ".git", ".cache", "build", "dist", "backups", "data", "logs"}

CLI_PRINT_ALLOWLIST: frozenset[str] = frozenset()
ENV_READ_ALLOWLIST: frozenset[str] = frozenset(
    {
        "core/runtime_config.py",
        "vds_bot/config.py",
        "core/command_auth.py",  # Standalone VDS-deployed HMAC module (no Windows runtime_config dep)
    }
)
LEGACY_OVERSIZED_ALLOWLIST: frozenset[str] = frozenset()

FORBIDDEN_LAYER_IMPORTS: dict[str, tuple[str, ...]] = {
    "core": ("desktop", "system", "vds_bot"),
    "desktop": ("vds_bot",),
    "system": ("vds_bot",),
}

FORBIDDEN_UI_MODULES: frozenset[str] = frozenset(
    {"sqlite3", "requests", "history", "mqtt_gateway", "mqtt_dispatcher"}
)


def _iter_prod_files() -> list[Path]:
    files: list[Path] = []
    for target in PROD_TARGETS:
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(
                p for p in target.rglob("*.py")
                if not any(part in _SKIP_PARTS for part in p.parts)
            )
    return sorted(set(files))


def test_no_cross_module_private_imports() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = node.module or ""
            top = mod.split(".", 1)[0]
            if node.level == 0 and top not in INTERNAL_PACKAGES:
                continue
            for alias in node.names:
                name = alias.name
                if name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
                    violations.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} imports {name}")
    assert not violations, f"Cross-module private imports found: {violations}"


def test_no_disallowed_print_calls() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in CLI_PRINT_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Disallowed print() calls: {violations}"


def test_env_reads_confined_to_config() -> None:
    allowed = ENV_READ_ALLOWLIST
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and node.attr in {"environ", "getenv"}
            ):
                violations.append(f"{rel}:{node.lineno} uses os.{node.attr}")
    assert not violations, f"os.environ/getenv outside config: {violations}"


def test_no_unittest_testcase_in_tests() -> None:
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "TestCase":
                        violations.append(f"{rel}:{node.lineno} {node.name}")
    assert not violations, f"Use pure pytest instead of unittest.TestCase: {violations}"


def test_module_size_within_limit() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in LEGACY_OVERSIZED_ALLOWLIST:
            continue
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > MAX_MODULE_LOC:
            violations.append(f"{rel} ({loc} LOC > {MAX_MODULE_LOC})")
    assert not violations, f"Oversized modules: {violations}"


def test_layer_import_boundaries() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        parts = path.relative_to(ROOT).parts
        layer = next((part for part in parts[:-1] if part in FORBIDDEN_LAYER_IMPORTS), None)
        if layer is None:
            continue
        forbidden = FORBIDDEN_LAYER_IMPORTS[layer]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                if any(name == bad or name.startswith(bad + ".") for bad in forbidden):
                    violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"Layer boundary violations: {violations}"


def _is_vds_ui_module(rel: str) -> bool:
    if not rel.startswith("vds_bot/"):
        return False
    name = Path(rel).name
    return name.startswith("ui_") or name.endswith("_ui.py")


def _extract_imported_roots(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    names: list[str] = []
    if node.module:
        names.append(node.module)
    if node.level > 0:
        names.extend(alias.name for alias in node.names)
    return names


def _matches_forbidden_ui_module(name: str) -> bool:
    parts = name.split(".")
    if parts[0] in FORBIDDEN_UI_MODULES:
        return True
    return parts[0] == "vds_bot" and len(parts) > 1 and parts[1] in FORBIDDEN_UI_MODULES


def test_vds_ui_modules_do_not_import_storage_or_transport() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if not _is_vds_ui_module(rel):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            for name in _extract_imported_roots(node):
                if _matches_forbidden_ui_module(name):
                    violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"UI module storage/transport import violations: {violations}"


def test_conftest_ignores_windows_modules_on_non_win32(monkeypatch) -> None:
    import importlib.util

    conftest_path = ROOT / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("pc_control_test_conftest", conftest_path)
    assert spec is not None and spec.loader is not None
    conftest_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest_mod)

    monkeypatch.setattr(conftest_mod.sys, "platform", "linux")
    for win_name in ("test_media_player.py", "test_windows_lifecycle_guards.py", "test_session0_and_unlock.py"):
        assert conftest_mod.pytest_ignore_collect(ROOT / "tests" / win_name, None) is True
    for cross_name in ("test_vds_history.py", "test_bot_runtime.py"):
        assert conftest_mod.pytest_ignore_collect(ROOT / "tests" / cross_name, None) is None

    monkeypatch.setattr(conftest_mod.sys, "platform", "win32")
    assert conftest_mod.pytest_ignore_collect(ROOT / "tests" / "test_media_player.py", None) is None


def test_no_sys_modules_test_shims() -> None:
    forbidden_targets = {"agent", "boot_agent"}
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "modules"
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == "sys"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in forbidden_targets
            ):
                violations.append(f"{rel}:{node.lineno} uses sys.modules.get({node.args[0].value!r})")
    assert not violations, f"sys.modules test shims found: {violations}"


def _is_silent_fallback_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    if isinstance(stmt, ast.Return):
        if stmt.value is None:
            return True
        if isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, False, "", 0):
            return True
    return False


def _is_broad_exception_type(exc_type: ast.expr | None) -> str | None:
    if exc_type is None:
        return "bare except"
    if isinstance(exc_type, ast.Name) and exc_type.id in {"Exception", "BaseException"}:
        return f"except {exc_type.id}"
    if isinstance(exc_type, ast.Tuple):
        for elt in exc_type.elts:
            if isinstance(elt, ast.Name) and elt.id in {"Exception", "BaseException"}:
                return f"except ({elt.id}, ...)"
    return None


def test_no_silent_broad_except_pass() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if len(node.body) != 1 or not _is_silent_fallback_stmt(node.body[0]):
                continue
            kind = _is_broad_exception_type(node.type)
            if kind is not None:
                violations.append(f"{rel}:{node.lineno} {kind}: {ast.unparse(node.body[0])}")
    assert not violations, f"Silent broad except fallback found: {violations}"


def test_no_import_time_get_env_calls() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for node in ast.walk(stmt):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "get_env"
                ):
                    violations.append(f"{rel}:{node.lineno} calls get_env() at import time")
    assert not violations, f"Import-time get_env() calls found: {violations}"


def test_no_global_statements() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Global):
                violations.append(f"{rel}:{node.lineno} global {', '.join(node.names)}")
    assert not violations, f"global statements found in prod code: {violations}"


def test_function_size_within_limit() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.end_lineno is None:
                continue
            loc = node.end_lineno - node.lineno + 1
            if loc > MAX_FUNCTION_LOC:
                violations.append(f"{rel}:{node.lineno} {node.name} ({loc} LOC > {MAX_FUNCTION_LOC})")
    assert not violations, f"Oversized functions: {violations}"


def test_future_annotations_present() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            continue
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(text, filename=str(path))
        has_future = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        if not has_future:
            violations.append(rel)
    assert not violations, f"Missing 'from __future__ import annotations': {violations}"


def test_antigravity_router_has_no_raw_emoji_literals() -> None:
    raw_emoji_re = re.compile(r"[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b50]")
    router_path = ROOT / "vds_bot" / "routers" / "antigravity_router.py"
    tree = ast.parse(router_path.read_text(encoding="utf-8"), filename=str(router_path))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and raw_emoji_re.search(node.value):
            violations.append(f"antigravity_router.py:{node.lineno} contains raw emoji literal {node.value!r}")
    assert not violations, f"Raw emoji literals in antigravity_router.py: {violations}"
