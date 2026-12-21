"""VDS cross-platform lifecycle, state-transition, and deploy preflight guards."""

import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from vds_bot.health_engine import HealthEngine
from vds_bot.routers.command_router import route_message


def test_health_engine_preserves_graceful_shutdown_on_same_boot_id():
    engine = HealthEngine()
    engine.update("windows_system", "online", boot_id="boot-100", ts=100.0)
    engine.set_graceful_shutdown(ts=105.0, ttl=3600.0)

    assert engine.graceful_shutdown_until > 0.0

    # Incoming packet with the same boot_id and older timestamp should not cancel graceful shutdown
    engine.update("windows_system", "online", boot_id="boot-100", ts=102.0)
    assert engine.graceful_shutdown_until > 0.0

    # Only a confirmed reboot with a different boot_id should cancel graceful shutdown
    engine.update("windows_system", "online", boot_id="boot-200", ts=110.0)
    assert engine.graceful_shutdown_until == 0.0


def test_bot_env_empty_string_conversion_safety():
    import subprocess

    env = dict(os.environ)
    env.update({
        "TELEGRAM_BOT_TOKEN": "test_token_dummy",
        "TELEGRAM_ALLOWED_USER_ID": "",
        "MQTT_PORT": "",
    })
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import vds_bot.bot as bot; assert bot.ALLOWED_USER_ID == 0; assert bot.MQTT_PORT == 1883",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_command_router_null_text_safety():
    mock_app = MagicMock()
    mock_app.allowed_user_id = 12345
    message = {
        "chat": {"id": 12345, "type": "private"},
        "from": {"id": 12345},
        "text": None,
    }

    # Should not raise AttributeError when message['text'] is None
    res = route_message(mock_app, message)
    assert res is None
    mock_app.ui.send_message.assert_not_called()


def test_power_scheduler_stale_status_shutdown_detection():
    from types import SimpleNamespace

    from vds_bot.bot_state import ShutdownState
    from vds_bot.power_scheduler import PowerScheduler

    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "stale"
    mqtt.desktop_status = "stale"
    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 30.0
    app = SimpleNamespace(
        shutdown=ShutdownState(
            pending_cmd_id="cmd-123",
            acknowledged=True,
            offline_detected_at=None,
            pending_started_at=100.0,
        ),
        mqtt=mqtt,
        monitoring=monitoring,
        ui=MagicMock(),
    )

    sched = PowerScheduler(app)
    sched.check_shutdown_confirmation(now=105.0)

    # Criteria should be met and sustain window started
    assert app.shutdown.offline_detected_at == 105.0


def test_mqtt_gateway_progress_ack_extends_ttl():
    from vds_bot.mqtt_gateway import MqttGateway

    gw = MqttGateway("user", "pass")
    gw.pending_commands["cmd-prog"] = {"action": "launch_app", "expires": 1000, "timeout": 60, "target": "desktop"}

    gw._handle_ack({"id": "cmd-prog", "result": "progress"})
    assert "cmd-prog" in gw.pending_commands
    assert gw.pending_commands["cmd-prog"]["expires"] > 1000

    gw._handle_ack({"id": "cmd-prog", "result": "executed"})
    assert "cmd-prog" not in gw.pending_commands


def test_physical_button_thread_safe_gesture_buffer():
    from vds_bot.physical_button import PhysicalButtonManager

    ui = MagicMock()
    mqtt = MagicMock()
    mgr = PhysicalButtonManager(ui, mqtt)

    assert hasattr(mgr, "_lock")
    mock_lock = MagicMock()
    mgr._lock = mock_lock

    mgr.revoke_morse_eligibility()
    assert mock_lock.__enter__.called


def test_power_flow_thread_safe_transitions(tmp_path):
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    with patch("vds_bot.power_flow.FLOW_STATE_PATH", tmp_path / "flow_state.json"):
        ui = MagicMock()
        mqtt = MagicMock()
        mqtt.system_session = "locked"
        mqtt.system_status = "online"
        mgr = PowerFlowManager(ui, mqtt)

        mgr.start_reboot_flow(chat_id=123, message_id=456, unlock=True)
        assert mgr.stage == PowerFlowStage.REBOOTING

        mgr.reset_flow()
        assert mgr.stage == PowerFlowStage.IDLE


def test_history_render_chart_closes_figure_on_plot_error(tmp_path):
    from vds_bot.history import TelemetryHistory

    store = TelemetryHistory(tmp_path / "telemetry.db")
    now = int(time.time())
    fake_rows = [
        (now - 120, 10.0, 40.0, 20.0, 50.0, 30.0, 35.0, 45.0, 5.0, 2.0, 1.0),
        (now - 60, 12.0, 41.0, 22.0, 51.0, 31.0, 36.0, 45.0, 6.0, 3.0, 1.0),
    ]

    fake_fig = MagicMock()
    fake_ax = MagicMock()
    fake_ax.plot.side_effect = RuntimeError("Matplotlib plotting error")
    fake_axes = [fake_ax, MagicMock(), MagicMock(), MagicMock()]

    mock_plt = MagicMock()
    mock_plt.subplots.return_value = (fake_fig, fake_axes)

    with patch.object(store, "rows", return_value=fake_rows):
        with patch("vds_bot.history.HAS_MATPLOTLIB", True):
            with patch("vds_bot.history.plt", mock_plt, create=True):
                with patch("vds_bot.history.mdates", MagicMock(), create=True):
                    with pytest.raises(RuntimeError, match="Matplotlib plotting error"):
                        store.render_chart(3600, "1 час")
                    mock_plt.close.assert_called_once_with(fake_fig)


def test_deploy_vds_preflight_includes_routers():
    from scripts import deploy_vds

    captured_cmds = []

    def fake_run_ssh(cmd, **kwargs):
        captured_cmds.append(cmd)
        res = MagicMock()
        res.stdout = "ALL_MODULES_IMPORTED_OK\n"
        res.stderr = ""
        return res

    with patch.object(deploy_vds, "run_ssh", side_effect=fake_run_ssh):
        deploy_vds.run_preflight("/opt/pc-control-bot/releases/test")

    assert len(captured_cmds) == 2
    import_cmd = captured_cmds[1]
    for router_name in (
        "antigravity_router",
        "command_router",
        "console_router",
        "monitoring_router",
        "physical_router",
        "player_router",
        "power_router",
        "workspace_router",
    ):
        assert router_name in import_cmd


