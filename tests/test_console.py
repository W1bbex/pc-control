import os
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from vds_bot.console_service import ConsoleService
from vds_bot.routers.command_router import route_message
from vds_bot.routers.console_router import route_console_callback

# Ensure repo root is on sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

_ORIG_ALLOWED_USER_ID = os.environ.get("TELEGRAM_ALLOWED_USER_ID")
os.environ.setdefault("TELEGRAM_ALLOWED_USER_ID", "123456789")
try:
    from vds_bot.bot import ALLOWED_USER_ID, PcControlBotApp
    from vds_bot.telegram_ui import TelegramBotApi
finally:
    if _ORIG_ALLOWED_USER_ID is None:
        os.environ.pop("TELEGRAM_ALLOWED_USER_ID", None)
    else:
        os.environ["TELEGRAM_ALLOWED_USER_ID"] = _ORIG_ALLOWED_USER_ID


class TestConsoleUI(unittest.TestCase):
    def setUp(self):
        self.ui = TelegramBotApi("test_token")

    def test_console_card_text_idle(self):
        text = self.ui.templates.console_card_text(target="desktop", shell="powershell", is_executing=False)
        self.assertIn("Консоль Windows", text)
        self.assertIn("Desktop (User)", text)
        self.assertIn("PowerShell", text)
        self.assertIn("Готова к вводу", text)
        self.assertIn("/cmd", text)
        self.assertIn("/ps", text)
        self.assertIn("/exit", text)

    def test_console_card_text_executing(self):
        text = self.ui.templates.console_card_text(
            target="system", shell="cmd", last_cmd="taskkill /F /IM test.exe", is_executing=True
        )
        self.assertIn("SYSTEM (Admin)", text)
        self.assertIn("CMD", text)
        self.assertIn("Выполняется...", text)
        self.assertIn("taskkill /F /IM test.exe", text)

    def test_console_menu_markup(self):
        markup = self.ui.templates.console_menu_markup(target="desktop", shell="powershell")
        buttons = markup["inline_keyboard"]
        self.assertEqual(len(buttons), 4)

        # Row 1: Toggles
        r1 = buttons[0]
        self.assertEqual(r1[0]["callback_data"], "console_toggle_shell")
        self.assertIn("PowerShell", r1[0]["text"])
        self.assertEqual(r1[1]["callback_data"], "console_toggle_target")
        self.assertIn("Desktop", r1[1]["text"])

        # Row 2 & 3: Quick commands
        quick_cmds = [b["callback_data"] for row in (buttons[1], buttons[2]) for b in row]
        self.assertIn("console_quick:whoami", quick_cmds)
        self.assertIn("console_quick:ipconfig", quick_cmds)
        self.assertIn("console_quick:tasklist", quick_cmds)
        self.assertIn("console_quick:dir", quick_cmds)

        # Row 4: Close button
        r4 = buttons[3]
        self.assertEqual(r4[0]["callback_data"], "console_close")
        self.assertIn("icon_custom_emoji_id", r4[0])

    def test_apps_menu_markup_contains_console(self):
        markup = self.ui.templates.apps_menu_markup()
        console_btns = [
            btn
            for row in markup["inline_keyboard"]
            for btn in row
            if btn["callback_data"] == "console_open"
        ]
        self.assertEqual(len(console_btns), 1)
        self.assertIn("icon_custom_emoji_id", console_btns[0])

    def test_settings_menu_markup_contains_console(self):
        markup = self.ui.templates.settings_menu_markup()
        all_cbs = [
            btn["callback_data"]
            for row in markup["inline_keyboard"]
            for btn in row
        ]
        self.assertIn("console_open", all_cbs)


class TestConsoleApp(unittest.TestCase):
    def setUp(self):
        mqtt = MagicMock()
        mqtt.desktop_status = "online"
        mqtt.system_status = "online"
        self.app = PcControlBotApp.create_for_tests(
            ui=MagicMock(),
            mqtt=mqtt,
            monitoring=MagicMock(),
            allowed_user_id=ALLOWED_USER_ID,
        )
        self.addCleanup(self.app.stop)

    def test_security_unauthorized_user_blocked(self):
        # Non-allowed user message
        msg = {
            "chat": {"id": 999999999, "type": "private"},
            "from": {"id": 999999999},
            "text": "/cmd whoami",
        }
        self.app.handle_message(msg)
        self.app.ui.send_message.assert_called_with(999999999, "Доступ запрещён.")
        self.app.mqtt.publish_desktop_action.assert_not_called()

        # Non-allowed callback
        cb = {
            "id": "cb1",
            "message": {"chat": {"id": 999999999}, "message_id": 10},
            "from": {"id": 999999999},
            "data": "console_open",
        }
        self.app.handle_callback(cb)
        self.app.ui.answer_callback.assert_called_with("cb1", "Отказано", alert=True)

    def test_cmd_one_shot(self):
        self.app.mqtt.publish_desktop_action.return_value = "cmd-123"
        self.app.ui.send_message.return_value = {"message_id": 42}

        msg = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "/cmd ipconfig /all",
        }
        self.app.handle_message(msg)

        self.app.mqtt.publish_desktop_action.assert_called_once_with(
            "cmd",
            args={"command": "ipconfig /all", "timeout": 60, "shell": "cmd"},
            timeout=60,
        )
        self.assertIn("cmd-123", self.app.console_state.pending_cmds)
        pending = self.app.console_state.pending_cmds["cmd-123"]
        self.assertEqual(pending["command"], "ipconfig /all")
        self.assertEqual(pending["shell"], "cmd")
        self.assertEqual(pending["target"], "desktop")

    def test_ps_one_shot(self):
        self.app.console_state.target = "system"
        self.app.mqtt.publish_system_action.return_value = "sys-456"
        self.app.ui.send_message.return_value = {"message_id": 43}

        msg = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "/ps Get-Process | Select-Object -First 5",
        }
        self.app.handle_message(msg)

        self.app.mqtt.publish_system_action.assert_called_once_with(
            "powershell",
            args={"command": "Get-Process | Select-Object -First 5", "timeout": 60, "shell": "powershell"},
            timeout=60,
        )
        self.assertIn("sys-456", self.app.console_state.pending_cmds)
        pending = self.app.console_state.pending_cmds["sys-456"]
        self.assertEqual(pending["shell"], "powershell")
        self.assertEqual(pending["target"], "system")

    def test_interactive_console_mode_and_exit(self):
        # Open console via command
        msg = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "/console",
        }
        self.app.handle_message(msg)
        self.assertEqual(self.app.console_state.active_chat_id, ALLOWED_USER_ID)
        self.assertEqual(self.app.current_menu_view, "console")

        # In interactive mode, send plain text command without slash
        self.app.mqtt.publish_desktop_action.return_value = "cmd-789"
        self.app.ui.send_message.return_value = {"message_id": 44}
        msg_cmd = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "dir C:\\",
        }
        self.app.handle_message(msg_cmd)
        self.app.mqtt.publish_desktop_action.assert_called_once()
        self.assertIn("cmd-789", self.app.console_state.pending_cmds)

        # Exit interactive mode
        msg_exit = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "/exit",
        }
        self.app.handle_message(msg_exit)
        self.assertIsNone(self.app.console_state.active_chat_id)

    def test_toggles_and_callbacks(self):
        # Open console via callback
        cb_open = {
            "id": "cb2",
            "message": {"chat": {"id": ALLOWED_USER_ID}, "message_id": 50},
            "from": {"id": ALLOWED_USER_ID},
            "data": "console_open",
        }
        self.app.handle_callback(cb_open)
        self.assertEqual(self.app.console_state.active_chat_id, ALLOWED_USER_ID)

        # Toggle shell
        self.assertEqual(self.app.console_state.shell, "powershell")
        cb_shell = {
            "id": "cb3",
            "message": {"chat": {"id": ALLOWED_USER_ID}, "message_id": 50},
            "from": {"id": ALLOWED_USER_ID},
            "data": "console_toggle_shell",
        }
        self.app.handle_callback(cb_shell)
        self.assertEqual(self.app.console_state.shell, "cmd")

        # Toggle target
        self.assertEqual(self.app.console_state.target, "desktop")
        cb_target = {
            "id": "cb4",
            "message": {"chat": {"id": ALLOWED_USER_ID}, "message_id": 50},
            "from": {"id": ALLOWED_USER_ID},
            "data": "console_toggle_target",
        }
        self.app.handle_callback(cb_target)
        self.assertEqual(self.app.console_state.target, "system")

        # Quick command callback
        self.app.mqtt.publish_system_action.return_value = "cmd-quick"
        cb_quick = {
            "id": "cb5",
            "message": {"chat": {"id": ALLOWED_USER_ID}, "message_id": 50},
            "from": {"id": ALLOWED_USER_ID},
            "data": "console_quick:whoami",
        }
        self.app.handle_callback(cb_quick)
        self.app.mqtt.publish_system_action.assert_called_with(
            "cmd",
            args={"command": "whoami", "timeout": 60, "shell": "cmd"},
            timeout=60,
        )

        # Close console callback
        cb_close = {
            "id": "cb6",
            "message": {"chat": {"id": ALLOWED_USER_ID}, "message_id": 50},
            "from": {"id": ALLOWED_USER_ID},
            "data": "console_close",
        }
        self.app.handle_callback(cb_close)
        self.assertIsNone(self.app.console_state.active_chat_id)

    def test_offline_warning(self):
        self.app.mqtt.desktop_status = "offline"
        msg = {
            "chat": {"id": ALLOWED_USER_ID, "type": "private"},
            "from": {"id": ALLOWED_USER_ID},
            "text": "/cmd echo hello",
        }
        self.app.handle_message(msg)
        self.app.mqtt.publish_desktop_action.assert_not_called()
        args, _ = self.app.ui.send_message.call_args
        self.assertIn("Desktop-агент offline", args[1])

    def test_ack_handling_inline_short_output(self):
        pending = {
            "chat_id": ALLOWED_USER_ID,
            "message_id": 100,
            "command": "echo test",
            "target": "desktop",
            "shell": "cmd",
            "started_at": time.time() - 1.5,
        }
        ack_data = {
            "id": "cmd-test-1",
            "result": "executed",
            "data": {
                "exit_code": 0,
                "stdout": "test\n",
                "stderr": "",
            },
        }
        self.app.console.handle_console_ack(pending, ack_data)
        # Should call send_message with message_id=100
        self.app.ui.send_message.assert_called()
        call_args = self.app.ui.send_message.call_args
        text = call_args[0][1]
        self.assertIn("echo test", text)
        self.assertIn("test", text)
        self.assertIn("✅", text)
        self.app.ui.send_document.assert_not_called()

    def test_ack_handling_long_output_sends_document(self):
        pending = {
            "chat_id": ALLOWED_USER_ID,
            "message_id": 101,
            "command": "dir C:\\Windows",
            "target": "desktop",
            "shell": "powershell",
            "started_at": time.time() - 2.0,
        }
        long_stdout = "A" * 4000
        ack_data = {
            "id": "cmd-test-2",
            "result": "executed",
            "data": {
                "exit_code": 0,
                "stdout": long_stdout,
                "stderr": "",
            },
        }
        self.app.console.handle_console_ack(pending, ack_data)
        # Should call send_document because output > 3500 chars
        self.app.ui.send_document.assert_called_once()
        doc_args = self.app.ui.send_document.call_args
        self.assertEqual(doc_args[0][0], ALLOWED_USER_ID)
        self.assertEqual(doc_args[1]["filename"], "console_output.txt")
        self.assertEqual(len(doc_args[0][1]), 4000)

    def test_command_timeout_event(self):
        cmd_id = "cmd-timeout-1"
        self.app.console_state.pending_cmds[cmd_id] = {
            "chat_id": ALLOWED_USER_ID,
            "message_id": 102,
            "command": "sleep 100",
            "target": "desktop",
            "shell": "cmd",
            "started_at": time.time() - 60.0,
        }
        self.app.mqtt_dispatcher.on_mqtt_event("command_timeout", {"id": cmd_id})
        self.assertNotIn(cmd_id, self.app.console_state.pending_cmds)
        args, _ = self.app.ui.send_message.call_args
        self.assertIn("Таймаут выполнения команды", args[1])

    def test_handle_console_ack_string_data_graceful(self):
        pending = {
            "chat_id": ALLOWED_USER_ID,
            "message_id": 105,
            "command": "dir",
            "target": "desktop",
            "shell": "cmd",
            "started_at": time.time(),
        }
        ack_data = {
            "id": "cmd-str-1",
            "result": "failed",
            "data": "Process execution failed",
        }
        self.app.console.handle_console_ack(pending, ack_data)
        self.app.ui.send_message.assert_called()
        args, _ = self.app.ui.send_message.call_args
        self.assertIn("Process execution failed", args[1])


if __name__ == "__main__":
    unittest.main()


def test_console_service_preview_escape_does_not_break_entities():
    """Verify large console output preview does not cut HTML entities in half."""
    ui = MagicMock()
    service = ConsoleService(SimpleNamespace(ui=ui))
    full_output = "<tag>&amp;special_chars&amp;</tag>\n" * 300
    service.handle_console_ack(
        pending_cmd={"chat_id": 123, "command": "test", "target": "desktop", "shell": "cmd"},
        data={"data": {"stdout": full_output, "exit_code": 0}},
    )

    assert ui.send_message.called
    sent_text = ui.send_message.call_args[0][1]
    assert "<pre><code>" in sent_text
    assert "&amp;" in sent_text
    assert "&am " not in sent_text

def test_command_and_console_router_clear_shutdown_prompt_and_track_menu_id():
    app = MagicMock()
    app.allowed_user_id = 123
    app.shutdown.awaiting_time_chat_id = 123
    app.player_state.latest_media = None
    app.console_state.active_chat_id = None
    app.active_main_menu_message_id = None
    app._main_menu_markup.return_value = {}

    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/console"})
    assert app.shutdown.awaiting_time_chat_id is None

    route_console_callback(app, "console_close", 123, 888, "cb1")
    assert app.active_main_menu_message_id == 888
    app.save_state.assert_called()

    from vds_bot.bot import resolve_menu_view
    assert resolve_menu_view("console_close") == "main"

def test_console_service_respects_html_escaped_4096_limit():
    svc = ConsoleService(MagicMock(ui=MagicMock()))
    raw_output = "<&>" * 1500  # Escapes to > 6000 chars
    pending = {"chat_id": 123, "command": "echo hi", "target": "desktop", "shell": "powershell", "started_at": time.time()}
    svc.handle_console_ack(pending, {"result": "executed", "data": {"exit_code": 0, "stdout": raw_output}})
    sent_text = svc.app.ui.send_message.call_args[0][1]
    assert len(sent_text) <= 4096
    svc.app.ui.send_document.assert_called_once()

def test_power_scheduler_evicts_stale_console_commands():
    """Verify scheduler_tick evicts pending_console_cmds older than 60s and notifies the user."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import ConsoleState

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        state_lock=threading.Lock(),
        console_state=ConsoleState(
            pending_cmds={
                "cmd-stale": {
                    "chat_id": 111,
                    "message_id": 222,
                    "command": "dir /s",
                    "started_at": time.time() - 90.0,
                },
                "cmd-fresh": {
                    "chat_id": 111,
                    "message_id": 333,
                    "command": "echo 1",
                    "started_at": time.time() - 10.0,
                },
            }
        ),
        power_flow=MagicMock(),
    )

    app.scheduler.scheduler_tick(time.time())

    assert "cmd-stale" not in app.console_state.pending_cmds
    assert "cmd-fresh" in app.console_state.pending_cmds
    app.ui.send_message.assert_called_once()
    args, kwargs = app.ui.send_message.call_args
    assert "Таймаут выполнения команды" in args[1]
    assert kwargs.get("message_id") == 222

def test_command_router_russian_commands_before_console_input():
    """Verify Russian bot commands (плеер, активность) take precedence over console command execution."""
    from vds_bot.routers.command_router import route_message

    app = MagicMock()
    app.allowed_user_id = 12345
    app.console_state.active_chat_id = 12345
    app.console_state.target = "desktop"
    app.console_state.shell = "cmd"
    app.mqtt.desktop_status = "online"
    app.mqtt.query_activity.return_value = True

    # User types "активность" while in console mode: should query activity, NOT execute shell command
    msg = {"message_id": 99, "chat": {"id": 12345}, "text": "активность"}
    route_message(app, msg)
    app.console.execute_console_command.assert_not_called()
    app.mqtt.query_activity.assert_called_once()

def test_command_router_exit_updates_main_menu_message_id():
    """Verify /exit updates active_main_menu_message_id and calls save_state."""
    from vds_bot.routers.command_router import route_message

    app = MagicMock()
    app.allowed_user_id = 12345
    app.console_state.active_chat_id = 12345
    app.ui.send_message.return_value = {"message_id": 777}

    msg = {"message_id": 100, "chat": {"id": 12345}, "text": "/exit"}
    route_message(app, msg)

    assert app.console_state.active_chat_id is None
    assert app.active_main_menu_message_id == 777
    app.save_state.assert_called_once()

def test_power_scheduler_escapes_console_timeout_html():
    """Verify power_scheduler escapes html in command timeout notifications."""
    from vds_bot.bot_state import ConsoleState, PendingCommands, ShutdownState
    from vds_bot.power_scheduler import PowerScheduler

    app = SimpleNamespace(
        console_state=ConsoleState(
            pending_cmds={
                "cmd-1": {
                    "started_at": time.time() - 70.0,
                    "chat_id": 123,
                    "message_id": 456,
                    "command": "dir <test> & more",
                }
            }
        ),
        pending=PendingCommands(),
        shutdown=ShutdownState(),
        ui=MagicMock(),
        mqtt=MagicMock(),
        _dashboard_refresh_in_flight=False,
    )
    PowerScheduler(app).scheduler_tick()

    app.ui.send_message.assert_called_once()
    args, kwargs = app.ui.send_message.call_args
    sent_text = args[1]
    assert "&lt;test&gt;" in sent_text
    assert "&amp;" in sent_text
    assert "<test>" not in sent_text

def test_mqtt_dispatcher_pop_console_command_under_state_lock():
    """Verify console command response handling safely pops from pending_console_cmds under state_lock."""
    from vds_bot.bot_state import ConsoleState, PendingCommands, ShutdownState
    from vds_bot.mqtt_dispatcher import MqttDispatcher

    app = SimpleNamespace(
        state_lock=threading.RLock(),
        console_state=ConsoleState(pending_cmds={"cmd-1": {"chat_id": 123, "command": "dir", "target": "desktop"}}),
        pending=PendingCommands(),
        shutdown=ShutdownState(),
        ui=MagicMock(),
        allowed_user_id=12345,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        console=MagicMock(),
    )
    dispatcher = MqttDispatcher(app)

    dispatcher.on_mqtt_event("command_timeout", {"id": "cmd-1"})
    assert "cmd-1" not in app.console_state.pending_cmds
    app.ui.send_message.assert_called_once()

    app.ui.send_message.reset_mock()
    dispatcher.on_mqtt_event("command_timeout", {"id": "cmd-already-gone"})
    app.ui.send_message.assert_not_called()

def test_console_service_command_header_truncation():
    """Verify ConsoleService safely truncates long command lines in Telegram header to prevent message overflow."""
    from vds_bot.console_service import ConsoleService

    console = ConsoleService(SimpleNamespace(ui=MagicMock(), state_lock=threading.Lock()))
    pending = {
        "chat_id": 123,
        "message_id": 456,
        "command": "powershell " + ("Get-Process -Name TestProcessVeryLongName " * 20),
        "started_at": time.time() - 1.0,
        "target": "desktop",
        "shell": "powershell",
    }
    data = {"id": "cmd-long", "result": "executed", "data": {"exit_code": 0, "stdout": "Success output"}}
    console.handle_console_ack(pending, data)

    console.app.ui.send_message.assert_called_once()
    sent_text = console.app.ui.send_message.call_args[0][1]
    assert "..." in sent_text
    assert len(sent_text) < 4096

def test_console_command_resolves_fast_early_ack():
    """Verify execute_console_command immediately processes an ACK that arrived early during dispatch."""
    from vds_bot.bot_state import ConsoleState
    from vds_bot.console_service import ConsoleService

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 555}
    mqtt = MagicMock()
    mqtt.desktop_status = "online"
    app = SimpleNamespace(
        ui=ui,
        mqtt=mqtt,
        console_state=ConsoleState(),
        state_lock=threading.RLock(),
    )
    console = ConsoleService(app)
    console.handle_console_ack = MagicMock()

    def mock_publish(action, args=None, timeout=60):
        # Simulate fast ACK arriving on MQTT thread during publish
        app.console_state.early_acks["cmd-fast-1"] = {"result": "executed", "data": {"stdout": "Fast result"}}
        return "cmd-fast-1"

    app.mqtt.publish_desktop_action.side_effect = mock_publish

    console.execute_console_command(chat_id=123, cmd_text="Get-Process", target="desktop", shell="powershell")

    # The early ACK must have been processed immediately without waiting in pending_console_cmds
    console.handle_console_ack.assert_called_once()
    assert "cmd-fast-1" not in app.console_state.pending_cmds
    assert "cmd-fast-1" not in app.console_state.early_acks

def test_console_command_cleans_up_when_mqtt_publish_fails():
    """Verify execute_console_command does not register pending_console_cmds entry when MQTT returns None."""
    from vds_bot.bot_state import ConsoleState
    from vds_bot.console_service import ConsoleService

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 555}
    mqtt = MagicMock()
    mqtt.desktop_status = "online"
    mqtt.publish_desktop_action.return_value = None
    app = SimpleNamespace(
        ui=ui,
        mqtt=mqtt,
        console_state=ConsoleState(),
        state_lock=threading.RLock(),
    )
    ConsoleService(app).execute_console_command(chat_id=123, cmd_text="dir", target="desktop")

    assert len(app.console_state.pending_cmds) == 0


def test_console_open_and_close_update_state_before_answer_callback():
    """Verify console state transitions happen before blocking answer_callback network I/O."""
    observed = []
    ui = MagicMock()

    def _record_answer(_cb_id):
        observed.append((app.console_state.active_chat_id, app.current_menu_view))

    ui.answer_callback.side_effect = _record_answer
    from vds_bot.bot_state import ConsoleState, ShutdownState

    app = SimpleNamespace(
        ui=ui,
        monitoring=MagicMock(),
        state_lock=threading.RLock(),
        console_state=ConsoleState(active_chat_id=None, target="desktop", shell="powershell"),
        shutdown=ShutdownState(),
        current_menu_view="main",
        active_main_menu_message_id=None,
        _main_menu_markup=MagicMock(return_value={}),
        save_state=MagicMock(),
    )

    assert route_console_callback(app, "console_open", chat_id=777, message_id=50, callback_id="cb1") is True
    assert route_console_callback(app, "console_close", chat_id=777, message_id=50, callback_id="cb2") is True
    assert observed == [(777, "console"), (None, "main")]


def test_console_long_output_reports_truthfully_when_send_document_fails():
    """Verify console handler does not claim file attachment succeeded when send_document returns None."""
    from vds_bot.bot_state import ConsoleState
    from vds_bot.console_service import ConsoleService

    ui = MagicMock()
    ui.send_document.return_value = None
    app = SimpleNamespace(ui=ui, mqtt=MagicMock(), console_state=ConsoleState(), state_lock=threading.RLock())
    pending = {"chat_id": 123, "message_id": 50, "command": "dir C:\\", "target": "desktop", "shell": "cmd"}
    ack_data = {"id": "c-long", "result": "executed", "data": {"exit_code": 0, "stdout": "X" * 4500, "stderr": ""}}

    ConsoleService(app).handle_console_ack(pending, ack_data)
    sent_text = ui.send_message.call_args[0][1]
    assert "прикрепить файл не удалось" in sent_text
    assert "полный вывод прикреплён файлом" not in sent_text.lower()
