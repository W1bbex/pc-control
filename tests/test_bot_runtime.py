"""Domain tests for PcControlBotApp runtime, polling, locks, Telegram API transport, and state persistence."""

import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil

import scripts.auto_backup as auto_backup
import scripts.deploy_vds as deploy_vds
from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import PCState
from vds_bot.history import TelemetryHistory
from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.telegram_client import TelegramBotApi

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_bot_single_instance_lock_creates_and_releases_file(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    monkeypatch.setenv("BOT_LOCK_PATH", str(lock_file))

    app = PcControlBotApp.create_for_tests()
    app._acquire_lock()
    assert lock_file.exists()
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())

    app._release_lock()
    app2 = PcControlBotApp.create_for_tests()
    app2._acquire_lock()
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    app2._release_lock()



def test_bot_acquire_lock_overwrites_pid_owned_by_unrelated_process(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    lock_file.write_text("99999", encoding="utf-8")
    monkeypatch.setenv("BOT_LOCK_PATH", str(lock_file))

    bot = PcControlBotApp.create_for_tests()
    mock_proc = MagicMock()
    mock_proc.name.return_value = "redis-server"
    mock_proc.cmdline.return_value = ["/usr/bin/redis-server"]

    with patch("psutil.pid_exists", return_value=True), \
         patch("psutil.Process", return_value=mock_proc), \
         patch("sys.exit") as mock_exit:
        bot._acquire_lock()
        assert not mock_exit.called
        assert lock_file.read_text(encoding="utf-8") == str(os.getpid())



def test_bot_acquire_lock_recovers_when_stale_pid_disappears(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    lock_file.write_text("999999", encoding="utf-8")
    monkeypatch.setenv("BOT_LOCK_PATH", str(lock_file))

    app = PcControlBotApp.create_for_tests()
    with patch("psutil.pid_exists", return_value=True), \
         patch("psutil.Process", side_effect=psutil.NoSuchProcess(999999)):
        app._acquire_lock()
        assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())



def test_bot_register_commands_registers_all_slash_commands():
    app = PcControlBotApp.create_for_tests(ui=MagicMock())

    app.register_commands()
    assert app.ui.call.called
    call_args = app.ui.call.call_args
    assert call_args[0][0] == "setMyCommands"
    registered_cmds = [c["command"] for c in call_args[0][1]["commands"]]
    for expected in ("menu", "player", "stealth", "activity", "antigravity", "esc", "console", "cmd", "ps", "shutdown", "start"):
        assert expected in registered_cmds



def test_bot_uses_dedicated_polling_session_without_unused_base64():
    import requests

    import vds_bot.bot as bot_mod

    assert not hasattr(bot_mod, "base64")
    ui_mock = MagicMock()
    ui_mock.session = requests.Session()
    app = PcControlBotApp.create_for_tests(ui=ui_mock)
    app.polling_session = requests.Session()
    app.save_state = MagicMock()
    app._dispatch_update = MagicMock()
    try:
        mock_res = MagicMock(status_code=200)
        mock_res.json.return_value = {"ok": True, "result": []}
        with patch.object(app.polling_session, "post", return_value=mock_res) as post_mock, \
             patch.object(app.ui.session, "post") as ui_post_mock:
            app.poll_updates()
        assert app.polling_session is not app.ui.session
        post_mock.assert_called_once()
        ui_post_mock.assert_not_called()
        app._dispatch_update.assert_not_called()
    finally:
        app.ui.session.close()
        app.polling_session.close()



def test_poll_updates_continues_remaining_updates_after_exception():
    app = PcControlBotApp.create_for_tests(offset=100)
    app.polling_session = MagicMock()
    app.save_state = MagicMock()

    fake_updates = [
        {"update_id": 100, "message": {"text": "bad"}},
        {"update_id": 101, "message": {"text": "good"}},
    ]
    app.polling_session.post.return_value.status_code = 200
    app.polling_session.post.return_value.json.return_value = {"ok": True, "result": fake_updates}

    processed = []

    def fake_handle_message(msg):
        if msg.get("text") == "bad":
            raise ValueError("Boom!")
        processed.append(msg.get("text"))

    app.handle_message = fake_handle_message
    app.poll_updates()

    assert processed == ["good"]
    assert app.offset == 102
    assert app.save_state.called



def test_bot_ignores_group_commands_from_unauthorized_users():
    from vds_bot.bot_state import PlayerCardState

    bot = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), player_state=PlayerCardState())
    bot.player.send_player_card = MagicMock()

    bot.handle_message({
        "chat": {"id": -100999999, "type": "supergroup"},
        "from": {"id": 9999999},
        "text": "/player",
    })
    bot.player.send_player_card.assert_not_called()



def test_bot_action_callback_does_not_overwrite_current_menu_view(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "12345")
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), allowed_user_id=12345, current_menu_view="main")

    callback = {
        "id": "cb1",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 999},
        "data": "kill_process:5432",
    }
    with patch("vds_bot.bot.route_power_callback", return_value=True):
        app.handle_callback(callback)

    assert app.current_menu_view == "main"



def test_bot_handle_callback_tolerates_none_message(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "12345")
    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=12345,
        current_menu_view="menu",
    )
    bot.save_state = MagicMock()
    bot._main_menu_markup = MagicMock(return_value={})

    bot.handle_callback({
        "id": "cb_999",
        "data": "menu",
        "message": None,
        "from": {"id": 12345},
    })
    bot.ui.answer_callback.assert_called_with("cb_999")



def test_scheduler_tick_discards_stale_scheduled_shutdown():
    from vds_bot.bot_state import ShutdownState

    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 100.0
    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        monitoring=monitoring,
        shutdown=ShutdownState(scheduled_ts=time.time() - 700.0),
        last_dashboard_refresh_at=time.time(),
        dashboard_refresh_interval=60.0,
    )
    bot.save_state = MagicMock()
    bot.scheduler.request_shutdown = MagicMock()

    bot.scheduler.scheduler_tick()
    assert bot.shutdown.scheduled_ts is None
    bot.save_state.assert_called_once()
    bot.scheduler.request_shutdown.assert_not_called()



def test_telegram_ui_configures_http_adapter_and_thread_local_sessions():
    api = TelegramBotApi("123456:FAKE_TOKEN")
    main_session = api.session
    assert "https://" in main_session.adapters
    adapter = main_session.adapters["https://"]
    assert getattr(adapter, "_pool_connections", 0) >= 10
    assert api.session is main_session

    worker_sessions = []

    def _collect():
        worker_sessions.append(api.session)

    t1 = threading.Thread(target=_collect)
    t2 = threading.Thread(target=_collect)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert len(worker_sessions) == 2
    assert worker_sessions[0] is not worker_sessions[1]
    assert worker_sessions[0] is not main_session
    assert worker_sessions[1] is not main_session

    override = MagicMock()
    api.session = override
    assert api.session is override
    api.session = None
    assert api.session is main_session
    api.close_sessions()



def test_bot_stop_closes_mqtt_and_telegram_sessions():
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), running=True)
    app._release_lock = MagicMock()

    app.stop()
    assert app.running is False
    app.mqtt.stop.assert_called_once()
    app.ui.close_sessions.assert_called_once()
    app._release_lock.assert_called_once()



def test_bot_stop_drains_executor_without_cancelling_futures():
    fake_executor = MagicMock()
    fake_executor._threads = []
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), executor=fake_executor, running=True)
    app._release_lock = MagicMock()

    app.stop()

    fake_executor.shutdown.assert_called_once_with(wait=False, cancel_futures=False)



def test_telegram_ui_sanitize_error_redacts_bot_token():
    ui = TelegramBotApi("123456:SECRET_TEST_TOKEN")
    err_msg = "Failed at https://api.telegram.org/bot123456:SECRET_TEST_TOKEN/sendMessage?chat_id=123"
    sanitized = ui.sanitize_error(err_msg)
    assert "SECRET_TEST_TOKEN" not in sanitized
    assert "[REDACTED_BOT_TOKEN]" in sanitized



def test_telegram_api_call_raw_and_call_redact_token_on_exception():
    fake_token = "9876543210:SECRET_TOKEN_ABCXYZ"
    api = TelegramBotApi(fake_token)

    with patch.object(api.session, "post", side_effect=Exception(f"ConnectionError to https://api.telegram.org/bot{fake_token}/getMe")):
        result = api.call_raw("getMe")
        assert result["ok"] is False
        assert fake_token not in result["description"]
        assert "[REDACTED_BOT_TOKEN]" in result["description"]

    with patch.object(api.session, "post", side_effect=Exception(f"Timeout connecting to /bot{fake_token}/sendMessage")):
        assert api.call("sendMessage", {"chat_id": 123, "text": "test"}) is None



def test_dynamic_main_and_power_menu_buttons_by_pc_state():
    ui = TelegramBotApi("123456:TEST_TOKEN")

    unlocked_bottom = ui.templates.main_menu_markup(session="unlocked")["inline_keyboard"][-1][0]
    assert unlocked_bottom["callback_data"] == "shutdown_pc"
    assert "Выключить" in unlocked_bottom["text"]

    locked_bottom = ui.templates.main_menu_markup(session="locked")["inline_keyboard"][-1][0]
    assert locked_bottom["callback_data"] == "unlock_windows_manual"
    assert "Разблокировать" in locked_bottom["text"]

    login_bottom = ui.templates.main_menu_markup(session="login_screen")["inline_keyboard"][-1][0]
    assert login_bottom["callback_data"] == "unlock_windows_manual"
    assert "Разблокировать" in login_bottom["text"]

    offline_bottom = ui.templates.main_menu_markup(system_status="offline")["inline_keyboard"][-1][0]
    assert offline_bottom["callback_data"] == "power_on"
    assert "Включить" in offline_bottom["text"]

    main_callbacks = [btn["callback_data"] for row in ui.templates.main_menu_markup(session="unlocked")["inline_keyboard"] for btn in row]
    assert "workspace_start_direct" not in main_callbacks

    apps_first = ui.templates.apps_menu_markup()["inline_keyboard"][0][0]
    assert apps_first["callback_data"] == "workspace_start_direct"
    assert "рабочий сетап" in apps_first["text"].lower()

    pm_offline = ui.templates.power_menu_markup(system_status="offline")
    assert [btn["callback_data"] for row in pm_offline["inline_keyboard"] for btn in row] == ["power_on", "menu"]
    assert pm_offline["inline_keyboard"][0][0]["text"] == "Включить ПК"
    assert pm_offline["inline_keyboard"][0][0]["style"] == "success"

    pm_unlocked = ui.templates.power_menu_markup(session="unlocked", system_status="online")
    pm_unlocked_cbs = [btn["callback_data"] for row in pm_unlocked["inline_keyboard"] for btn in row]
    assert "shutdown_pc" in pm_unlocked_cbs
    assert "lock_windows" in pm_unlocked_cbs
    assert "power_on" not in pm_unlocked_cbs
    assert "unlock_windows_manual" not in pm_unlocked_cbs
    assert pm_unlocked["inline_keyboard"][0][0]["callback_data"] == "shutdown_pc"

    pm_locked = ui.templates.power_menu_markup(session="locked", system_status="online")
    pm_locked_cbs = [btn["callback_data"] for row in pm_locked["inline_keyboard"] for btn in row]
    assert "shutdown_pc" in pm_locked_cbs
    assert "unlock_windows_manual" in pm_locked_cbs
    assert "power_on" not in pm_locked_cbs
    assert "lock_windows" not in pm_locked_cbs

    mock_state = MagicMock()
    mock_state.state = PCState.SHUTDOWN_OBSERVED
    mock_state.session_status = "offline"
    mock_state.system_status = "offline"
    obs_bottom = ui.templates.main_menu_markup(pc_state=mock_state)["inline_keyboard"][-1][0]
    assert obs_bottom["callback_data"] == "power_on"
    assert "Включить" in obs_bottom["text"]



def test_history_records_ts_field_correctly(tmp_path):
    hist = TelemetryHistory(tmp_path / "telem.db")
    test_ts = int(time.time()) - 30
    hist.insert({"ts": test_ts, "host": "test-pc", "cpu": {"load_percent": 15.0}})

    conn = hist._connect()
    try:
        rows = conn.execute("SELECT ts, host, cpu_load FROM telemetry").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == test_ts
        assert rows[0][1] == "test-pc"
        assert rows[0][2] == 15.0
    finally:
        conn.close()



def test_auto_backup_imports_os_and_collects_code_files():
    assert hasattr(auto_backup, "os") and auto_backup.os is not None
    files = auto_backup.collect_local_code_files(auto_backup.BASE_DIR / "core")
    assert isinstance(files, list)



def test_auto_backup_excludes_env_files():
    from scripts import backup_collectors

    assert ".env" not in backup_collectors.CODE_EXTENSIONS
    assert ".env" in backup_collectors.EXCLUDE_FILES
    assert "*.env" in backup_collectors.EXCLUDE_FILES
    assert "pc-control-bot.env" not in backup_collectors.VDS_MANIFEST_FILES

    assert backup_collectors.is_excluded_file(Path(".env"))
    assert backup_collectors.is_excluded_file(Path("sub/.env"))
    assert backup_collectors.is_excluded_file(Path("config.env"))
    assert not backup_collectors.is_excluded_file(Path(".gitignore"))
    assert not backup_collectors.is_excluded_file(Path("pc-control-bot.env.example"))



def test_auto_backup_and_gitignore_exclude_secrets_and_firmware_builds():
    import subprocess

    from scripts import backup_collectors

    assert backup_collectors.is_excluded_file(Path("hardware/esp8266/pc_remote_mqtt/secrets.h"))
    assert backup_collectors.is_excluded_file(Path("data/activity.db"))
    proc = subprocess.run(
        [
            "git",
            "check-ignore",
            "hardware/esp8266/pc_remote_mqtt/secrets.h",
            "hardware/esp8266/pc_remote_mqtt/build/sketch.bin",
            "flow_state.json",
            "bot.lock",
            "data/admin-sensors.json",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    ignored = proc.stdout.replace("\\", "/")
    assert "hardware/esp8266/pc_remote_mqtt/secrets.h" in ignored
    assert "hardware/esp8266/pc_remote_mqtt/build/sketch.bin" in ignored
    assert "flow_state.json" in ignored
    assert "bot.lock" in ignored



def test_deploy_vds_manifest_includes_all_files_with_sha256():
    manifest = deploy_vds.compute_manifest()
    assert "timestamp" in manifest
    assert "files" in manifest
    for fn in deploy_vds.MANIFEST_FILES:
        assert fn in manifest["files"]
        meta = manifest["files"][fn]
        assert meta["size_bytes"] > 0
        assert len(meta["sha256"]) == 64



def test_poll_updates_sanitizes_telegram_token_in_error_log(caplog, monkeypatch):
    import logging

    secret_token = "99887766:AAFF_SECRET_TOKEN_XYZ"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret_token)
    app = PcControlBotApp.create_for_tests(ui=TelegramBotApi(secret_token))
    app.polling_session = MagicMock()
    app.polling_session.post.side_effect = RuntimeError(
        f"HTTPSConnectionPool(url='https://api.telegram.org/bot{secret_token}/getUpdates')"
    )

    with caplog.at_level(logging.ERROR), patch("time.sleep"):
        app.poll_updates()

    assert secret_token not in caplog.text
    assert "[REDACTED_BOT_TOKEN]" in caplog.text



def test_bot_stop_closes_polling_session_and_cancels_player_timer():
    mock_timer = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        executor=MagicMock(),
        running=True,
        _player_timer=mock_timer,
        _player_timer_running=True,
    )
    app.polling_session = MagicMock()

    with patch.object(app, "_release_lock"):
        app.stop()

    mock_timer.cancel.assert_called_once()
    app.polling_session.close.assert_called_once()
    app.ui.close_sessions.assert_called_once()
    assert app._player_timer is None
    assert app._player_timer_running is False



def test_player_manager_imports_with_empty_allowed_user_id_env(monkeypatch):
    import importlib

    import vds_bot.player_manager as pm

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "")
    reloaded = importlib.reload(pm)
    assert reloaded.ALLOWED_USER_ID == 0
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    importlib.reload(pm)



def test_vds_imports_succeed_without_cryptography_or_wintypes():
    import subprocess
    import sys

    probe = (
        "import sys; "
        "sys.modules['cryptography'] = None; "
        "sys.modules['cryptography.hazmat'] = None; "
        "sys.modules['cryptography.hazmat.primitives'] = None; "
        "sys.modules['cryptography.hazmat.primitives.ciphers'] = None; "
        "sys.modules['cryptography.hazmat.primitives.ciphers.aead'] = None; "
        "sys.modules['ctypes.wintypes'] = None; "
        "from core.premium_checker import PremiumChecker; "
        "import vds_bot.bot; "
        "assert PremiumChecker is not None"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, res.stderr



def test_duplicate_ignored_ack_preserves_pending_state(tmp_path):
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import ShutdownState
    from vds_bot.mqtt_gateway import MqttGateway

    gw = MqttGateway.__new__(MqttGateway)
    gw.pending_lock = threading.Lock()
    gw.pending_commands = {"cmd-dup": {"action": "shutdown", "expires": 9999999999}}
    gw._handle_ack({"id": "cmd-dup", "result": "duplicate_ignored"})
    assert "cmd-dup" in gw.pending_commands
    gw._handle_ack({"id": "cmd-dup", "result": "executed"})
    assert "cmd-dup" not in gw.pending_commands

    ui = MagicMock()
    mqtt = MagicMock()
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=42,
        ui=ui,
        mqtt=mqtt,
        monitoring=MagicMock(),
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        shutdown=ShutdownState(
            pending_cmd_id="cmd-shut",
            pending_started_at=time.time(),
            acknowledged=False,
        ),
    )
    app.save_state = MagicMock()
    app.scheduler.clear_pending_shutdown = MagicMock()
    app._power_menu_markup = lambda: None
    app.power_flow.stage = PowerFlowStage.UNLOCKING
    app.power_flow.pending_unlock_command_id = "cmd-unl"
    app.physical_btn.pending_command_id = "cmd-esp"

    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": "cmd-shut", "result": "duplicate_ignored"})
    assert app.shutdown.pending_cmd_id == "cmd-shut"
    app.scheduler.clear_pending_shutdown.assert_not_called()
    app.ui.send_message.assert_not_called()

    app.power_flow.handle_ack({"id": "cmd-unl", "result": "duplicate_ignored"})
    assert app.power_flow.pending_unlock_command_id == "cmd-unl"

    app.physical_btn.handle_ack({"id": "cmd-esp", "result": "duplicate_ignored"}, 42)
    assert app.physical_btn.pending_command_id == "cmd-esp"



def test_bot_is_shutting_down_handles_malformed_timestamp_safely(tmp_path):
    """Verify is_shutting_down safely returns False if pending_shutdown_started_at is malformed."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.monitoring import MonitoringManager

    ui = MagicMock()
    mqtt = MagicMock()
    mon = MonitoringManager(ui, mqtt, history_db_path=tmp_path / "h.db")
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, monitoring=mon)
    try:
        app.shutdown.pending_cmd_id = "cmd-123"
        app.shutdown.pending_started_at = "corrupted_timestamp"

        assert app.monitoring.is_shutting_down() is False

        app.shutdown.pending_started_at = time.time()
        assert app.monitoring.is_shutting_down() is True
    finally:
        app.stop()



def test_bot_app_idempotent_stop_and_signal_handling():
    """Verify bot app stop() is idempotent and avoids redundant teardown."""
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), running=True)
    app._release_lock = MagicMock()

    app.stop()
    assert app.running is False
    assert getattr(app, "_stopped", False) is True
    assert app.mqtt.stop.call_count == 1

    # Second call must be a no-op
    app.stop()
    assert app.mqtt.stop.call_count == 1



def test_import_vds_bot_package_clean_resolution():
    """Verify vds_bot and monitoring modules resolve internal imports cleanly when imported as a package."""
    import vds_bot
    import vds_bot.bot
    import vds_bot.monitoring

    assert hasattr(vds_bot.monitoring, "MonitoringManager")
    assert hasattr(vds_bot.bot, "PcControlBotApp")


def test_bot_app_physical_unlock_and_workspace_trigger_branches():
    """Verify physical unlock gestures across unlocked, login_screen, and offline PC states."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.power_flow import PowerFlowStage

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 500}
    mqtt = MagicMock()
    power_flow = MagicMock()
    power_flow.stage = PowerFlowStage.IDLE
    power_flow.start_direct_setup.return_value = "ws-1"
    workspace = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui, mqtt=mqtt, power_flow=power_flow, allowed_user_id=100,
    )
    app.workspace = workspace

    # Already unlocked -> info message, no unlock call
    mqtt.system_session = "unlocked"
    mqtt.system_status = "online"
    app.handle_physical_unlock_trigger(100)
    assert "уже разблокирована" in ui.send_message.call_args.args[1]
    assert app.last_unlock_gesture_msg_id == 500

    # Unlocked + workspace gesture -> direct setup
    app.handle_physical_unlock_and_workspace_trigger(100)
    power_flow.start_direct_setup.assert_called_once()
    workspace.start_async_workspace_setup.assert_called_once_with(100, workspace_id="ws-1")

    # Already running workspace -> skips duplicate launch
    workspace.reset_mock()
    power_flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    app.handle_physical_unlock_and_workspace_trigger(100)
    workspace.start_async_workspace_setup.assert_not_called()

    # Online login screen -> manual unlock / workspace flag
    power_flow.stage = PowerFlowStage.IDLE
    mqtt.system_session = "login_screen"
    app.handle_physical_unlock_trigger(100)
    power_flow.start_manual_unlock.assert_called_with(100)
    app.handle_physical_unlock_and_workspace_trigger(100)
    power_flow.start_manual_unlock.assert_called_with(100, auto_launch_workspace=True)

    power_flow.stage = PowerFlowStage.UNLOCKING
    app.handle_physical_unlock_and_workspace_trigger(100)
    power_flow.set_auto_launch_workspace.assert_called_with(True, chat_id=100)

    # Offline system -> prepare_unlock_waiting
    mqtt.system_status = "offline"
    mqtt.system_session = "unknown"
    app.handle_physical_unlock_trigger(100)
    power_flow.prepare_unlock_waiting.assert_called_with(100, auto_launch_workspace=False)
    app.handle_physical_unlock_and_workspace_trigger(100)
    power_flow.prepare_unlock_waiting.assert_called_with(100, auto_launch_workspace=True)


def test_bot_handle_callback_fails_closed_on_null_data_missing_id_and_invalid_owner():
    from vds_bot.bot_state import sanitize_callback_for_log

    ui = MagicMock()
    bot = PcControlBotApp.create_for_tests(ui=ui, allowed_user_id=0)
    bot.handle_callback({"id": "cb1", "from": {"id": 0}, "data": "menu"})
    ui.answer_callback.assert_called_with("cb1", "Отказано", alert=True)

    ui.reset_mock()
    bot.allowed_user_id = None  # type: ignore[assignment]
    bot.handle_callback({"id": "cb2", "from": None, "data": "menu"})
    ui.answer_callback.assert_called_with("cb2", "Отказано", alert=True)

    ui.reset_mock()
    bot.allowed_user_id = 12345
    bot.handle_callback({"from": {"id": 12345}, "data": "menu"})
    ui.answer_callback.assert_not_called()

    ui.reset_mock()
    with patch("vds_bot.bot.route_power_callback", return_value=False) as mock_power:
        bot.handle_callback({
            "id": "cb3",
            "from": {"id": 12345},
            "message": {"chat": {"id": 99999}, "message_id": 10},
            "business_connection_id": "biz-1",
            "data": None,
        })
        mock_power.assert_not_called()
        ui.answer_callback.assert_called_with("cb3", "Доступ запрещён", alert=True)

    ui.reset_mock()
    with patch("vds_bot.bot.route_power_callback", return_value=True) as mock_power:
        bot.handle_callback({
            "id": "cb4",
            "from": {"id": 12345},
            "message": {"chat": {"id": 99999}, "message_id": 11},
            "business_connection_id": "biz-1",
            "data": "power_menu",
        })
        mock_power.assert_not_called()
        ui.answer_callback.assert_called_with("cb4", "Доступ запрещён", alert=True)

    ui.reset_mock()
    with patch("vds_bot.bot.route_player_callback", return_value=True) as mock_player:
        bot.handle_callback({
            "id": "cb5",
            "from": {"id": 12345},
            "message": {"chat": {"id": 99999}, "message_id": 12},
            "business_connection_id": "biz-1",
            "data": "player_toggle_play",
        })
        mock_player.assert_called_once()

    assert sanitize_callback_for_log("unlock_pat_add:H") == "unlock_pat_add:<redacted>"
    assert sanitize_callback_for_log("physical_add:C") == "physical_add:<redacted>"
