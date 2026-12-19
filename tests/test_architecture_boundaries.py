"""Mechanical AST guardrails for pc-control layer boundaries and invariants."""

from __future__ import annotations

import ast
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
_SKIP_PARTS = {".venv", "venv", "__pycache__", ".git", ".cache", "build", "dist", "backups", "data", "logs"}

CLI_PRINT_ALLOWLIST: frozenset[str] = frozenset()
ENV_READ_ALLOWLIST: frozenset[str] = frozenset({"core/runtime_config.py"})
# Ratchet: pre-existing legacy debt (shrink-only)
LEGACY_ENV_READ_ALLOWLIST: frozenset[str] = frozenset(
    {
        "agent.py",
        "boot_agent.py",
        "core/antigravity/db_reader.py",
        "core/antigravity/native_store.py",
        "core/antigravity/oauth_refresh.py",
        "core/antigravity/process.py",
        "core/antigravity/quota_cache.py",
        "core/antigravity/service.py",
        "core/antigravity/settings.py",
        "core/antigravity/writers.py",
        "core/app_emoji_manager.py",
        "core/command_auth.py",
        "core/media_defaults.py",
        "desktop/action_dispatcher.py",
        "desktop/codex_launch.py",
        "desktop/os_events.py",
        "desktop/sensors.py",
        "system/action_dispatcher.py",
        "system/hardware_monitor.py",
        "system/process_manager.py",
        "vds_bot/bot.py",
        "vds_bot/dashboard_refresher.py",
        "vds_bot/monitoring.py",
        "vds_bot/mqtt_dispatcher.py",
        "vds_bot/player_manager.py",
        "vds_bot/power_scheduler.py",
        "vds_bot/power_state.py",
    }
)
LEGACY_OVERSIZED_ALLOWLIST: frozenset[str] = frozenset(
    {
        "agent.py",
        "boot_agent.py",
        "core/antigravity/quota_client.py",
        "core/antigravity/writers.py",
        "core/stealth_guard.py",
        "desktop/launcher.py",
        "desktop/telemetry.py",
        "vds_bot/antigravity_ui.py",
        "vds_bot/bot.py",
        "vds_bot/health_engine.py",
        "vds_bot/monitoring.py",
        "vds_bot/mqtt_dispatcher.py",
        "vds_bot/mqtt_gateway.py",
        "vds_bot/power_flow.py",
        "vds_bot/routers/antigravity_router.py",
        "vds_bot/routers/power_router.py",
        "vds_bot/workspace_runner.py",
    }
)
LEGACY_UNITTEST_ALLOWLIST: frozenset[str] = frozenset(
    {
        "tests/test_activity_db.py",
        "tests/test_activity_logger.py",
        "tests/test_agent_payloads.py",
        "tests/test_console.py",
        "tests/test_launch_app_env.py",
        "tests/test_media_player_ui.py",
        "tests/test_pc_state_machine.py",
        "tests/test_physical_button.py",
    }
)

FORBIDDEN_LAYER_IMPORTS: dict[str, tuple[str, ...]] = {
    "core": ("desktop", "system", "vds_bot"),
    "desktop": ("vds_bot",),
    "system": ("vds_bot",),
}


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
    allowed = ENV_READ_ALLOWLIST | LEGACY_ENV_READ_ALLOWLIST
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
        if rel in LEGACY_UNITTEST_ALLOWLIST:
            continue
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
