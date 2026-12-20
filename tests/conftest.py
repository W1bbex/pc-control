import ast
import os
import sys
from pathlib import Path

import pytest

_orig_allowed_user_id = os.environ.get("TELEGRAM_ALLOWED_USER_ID")
os.environ.setdefault("TELEGRAM_ALLOWED_USER_ID", "123456789")


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_env():
    yield
    if _orig_allowed_user_id is None:
        os.environ.pop("TELEGRAM_ALLOWED_USER_ID", None)
    else:
        os.environ["TELEGRAM_ALLOWED_USER_ID"] = _orig_allowed_user_id

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Prevent module-level ensure_env_loaded() calls during pytest collection from leaking host .env into os.environ.
try:
    import core.runtime_config as _preloaded_runtime_cfg

    _preloaded_runtime_cfg._ENV_STATE.loaded = True
except ImportError:
    pass

# Pytest 9.x cleanup_dead_symlinks() stats Windows junctions like pytest-current, which raises WinError 5 here.
if sys.platform == "win32":
    try:
        import _pytest.pathlib

        _orig_cleanup_symlinks = _pytest.pathlib.cleanup_dead_symlinks
        _orig_cleanup_numbered = _pytest.pathlib.cleanup_numbered_dir

        def _safe_cleanup_symlinks(root):
            try:
                _orig_cleanup_symlinks(root)
            except PermissionError:
                pass

        def _safe_cleanup_numbered(root, prefix, keep, lock_timeout):
            try:
                _orig_cleanup_numbered(root, prefix, keep, lock_timeout)
            except PermissionError:
                pass

        _pytest.pathlib.cleanup_dead_symlinks = _safe_cleanup_symlinks
        _pytest.pathlib.cleanup_numbered_dir = _safe_cleanup_numbered
    except (ImportError, AttributeError):
        pass


@pytest.fixture(autouse=True)
def _isolate_vds_runtime_state(tmp_path, monkeypatch):
    for var in (
        "MQTT_HMAC_SECRET",
        "MQTT_REQUIRE_HMAC",
        "MQTT_HOST",
        "MQTT_PORT",
        "MQTT_FALLBACK_IP",
        "MQTT_USERNAME",
        "MQTT_PASSWORD",
        "WINDOWS_PASSWORD",
        "API_HOSTS_IP",
        "API_HOSTS_DOMAIN",
    ):
        monkeypatch.delenv(var, raising=False)

    runtime_cfg = sys.modules.get("core.runtime_config")
    if runtime_cfg is None:
        try:
            import core.runtime_config as runtime_cfg
        except ImportError:
            runtime_cfg = None
    if runtime_cfg is not None:
        monkeypatch.setattr(runtime_cfg._ENV_STATE, "loaded", True)

    flow_state = tmp_path / "flow_state.json"
    bot_state = tmp_path / "state.json"
    bot_lock = tmp_path / "bot.lock"
    history_db = tmp_path / "telemetry_history.db"

    monkeypatch.setenv("FLOW_STATE_PATH", str(flow_state))
    monkeypatch.setenv("STATE_PATH", str(bot_state))
    monkeypatch.setenv("BOT_LOCK_PATH", str(bot_lock))
    monkeypatch.setenv("TELEMETRY_HISTORY_DB_PATH", str(history_db))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    monkeypatch.setenv("ALLUSERSPROFILE", str(tmp_path / "ProgramData"))

    for mod_name in ("vds_bot.power_flow", "power_flow"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "FLOW_STATE_PATH", flow_state, raising=False)

    for mod_name in ("vds_bot.bot", "bot"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "STATE_PATH", bot_state, raising=False)
            monkeypatch.setattr(mod, "LOCK_PATH", bot_lock, raising=False)

    for mod_name in ("vds_bot.monitoring", "monitoring"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "HISTORY_DB_PATH", history_db, raising=False)


def _has_windows_pytestmark(path: Path) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
        ):
            if "mark.windows" in ast.unparse(node.value):
                return True
    return False


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    if sys.platform != "win32" and collection_path.suffix == ".py" and collection_path.name.startswith("test_"):
        if _has_windows_pytestmark(collection_path):
            return True
    return None



@pytest.fixture
def make_system_dispatcher():
    from threading import Lock
    from unittest.mock import MagicMock

    from system.action_dispatcher import ActionDispatcher

    def make(config=None):
        return ActionDispatcher(
            {} if config is None else config, Lock(),
            acknowledge=MagicMock(), collect_telemetry=MagicMock(),
            publish_status=MagicMock(), top_processes=MagicMock(),
            turn_off_led=MagicMock(), kill_process=MagicMock(),
            kill_process_by_pid=MagicMock(), restart_service=MagicMock(),
            restart_desktop_agent=MagicMock(),
        )

    return make
