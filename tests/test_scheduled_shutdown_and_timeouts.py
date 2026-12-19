"""Domain tests for scheduled shutdowns, command timeouts, and lock-free scheduler disk I/O."""

"""Domain tests for PowerScheduler watchdog loops, scheduled shutdowns, and Auto-LED synchronization."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from vds_bot.bot_state import ConsoleState, PendingCommands, ShutdownState
from vds_bot.power_flow import PowerFlowStage


def test_player_manager_async_dashboard_dispatch_and_power_scheduler_timeout():
    from vds_bot.bot import PcControlBotApp

    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    monitoring = MagicMock()
    monitoring.dashboard_text.return_value = "new-text"
    monitoring.telemetry_age.return_value = None
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=123,
        async_dispatch=True,
        executor=ThreadPoolExecutor(max_workers=2),
        ui=MagicMock(),
        mqtt=mqtt,
        user_led_state="on",
        user_led_color=None,
        last_auto_led_state="on",
        monitoring=monitoring,
        active_main_menu_message_id=42,
        current_menu_view="main",
        power_flow=MagicMock(stage=PowerFlowStage.IDLE),
    )
    app.pending_activity_store.register("act-exp-1", 123, 99, time.time() - 20)
    app._main_menu_markup = MagicMock(return_value={})

    try:
        app.player.update_dashboard_on_media({})
        app.scheduler.scheduler_tick()
        time.sleep(0.2)
    finally:
        app._executor.shutdown(wait=True)

    assert len(app.pending_activity_store) == 0
    assert app.ui.send_message.call_count >= 2


def test_is_pc_online_for_auto_led_preserves_cooling_at_login_screen():
    """Verify cooling Auto-LED stays powered on at Windows login screen despite stale desktop telemetry."""
    from vds_bot.power_scheduler import is_pc_online_for_auto_led

    app = MagicMock()
    app.monitoring.telemetry_age.return_value = 120.0  # desktop agent not yet launched

    # When boot_agent is online in Session 0, cooler must stay ON
    pc_online, telem_age = is_pc_online_for_auto_led(app, "online", "offline", "login_screen")
    assert pc_online is True
    assert telem_age == 120.0

    # When PC is offline and session is unknown, stale telemetry turns cooler OFF
    pc_online, _ = is_pc_online_for_auto_led(app, "offline", "offline", "unknown")
    assert pc_online is False


def test_power_scheduler_tick_snapshot_protects_pending_structures():
    """Verify scheduler_tick iterates pending dicts safely and does not crash when modified concurrently."""
    from vds_bot.pending_activity import PendingActivityStore
    from vds_bot.power_scheduler import PowerScheduler

    now = time.time()
    activity_store = PendingActivityStore()
    activity_store.register("act-exp-2", 12345, None, now - 20.0)
    app = SimpleNamespace(
        state_lock=threading.Lock(),
        ui=MagicMock(),
        monitoring=SimpleNamespace(telemetry_age=MagicMock(return_value=1.0)),
        mqtt=SimpleNamespace(
            system_status="online",
            desktop_status="online",
            system_session="unlocked",
            health=MagicMock(),
        ),
        allowed_user_id=12345,
        user_led_state="off",
        last_auto_led_state="off",
        shutdown=ShutdownState(),
        console_state=ConsoleState(
            pending_cmds={"c1": {"started_at": now - 70.0, "chat_id": 12345, "command": "dir"}},
        ),
        pending=PendingCommands(
            screenshots={"s1": {"requested_at": now - 40.0, "chat_id": 12345}},
            telemetry_cmd_ids={"t1": "status"},
            antigravity_cmd_ids={"a1": "switch"},
            timestamps={"t1": now - 70.0, "a1": now - 70.0},
        ),
        pending_activity_store=activity_store,
    )
    PowerScheduler(app).scheduler_tick()

    assert "s1" not in app.pending.screenshots
    assert "c1" not in app.console_state.pending_cmds
    assert "t1" not in app.pending.telemetry_cmd_ids
    assert "a1" not in app.pending.antigravity_cmd_ids
    assert len(app.pending_activity_store) == 0
    assert app.ui.send_message.call_count >= 2


def test_power_scheduler_pending_antigravity_timeout_notification():
    """Verify scheduler_tick evicts timed-out antigravity commands and sends notification with back button."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import PendingCommands

    mock_ui = MagicMock()
    mock_ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "antigravity_menu"}]
    mock_mqtt = MagicMock()
    mock_mqtt.mqtt_online = True
    mock_mqtt.system_status = "online"
    mock_mqtt.desktop_status = "online"
    app = PcControlBotApp.create_for_tests(
        ui=mock_ui,
        mqtt=mock_mqtt,
        power_flow=MagicMock(),
        monitoring=MagicMock(),
        physical_btn=MagicMock(),
        pending=PendingCommands(
            antigravity_cmd_ids={"cmd-ag-stale": (123, 456, "switch")},
            timestamps={"cmd-ag-stale": time.time() - 75.0},
        ),
    )

    with patch("vds_bot.power_scheduler.sync_auto_led"):
        app.scheduler.scheduler_tick()

    assert "cmd-ag-stale" not in app.pending.antigravity_cmd_ids
    assert "cmd-ag-stale" not in app.pending.timestamps
    app.ui.send_message.assert_called_once()
    sent_text = app.ui.send_message.call_args[0][1]
    assert "Таймаут: переключение профиля" in sent_text


def test_request_shutdown_skips_led_off_on_mqtt_failure_and_graceful_shutdown_ts():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.health_engine import HealthEngine

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.publish_system_action.return_value = None
    mqtt.health.evaluate_pc_state.return_value = MagicMock(state="LOCKED")

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
    )
    assert app.scheduler.request_shutdown(123, "manual") is False
    mqtt.publish_esp_action.assert_not_called()

    health = HealthEngine()
    health.set_graceful_shutdown(ts="bad-ts")
    assert health.graceful_shutdown_until > time.time()
    health.set_graceful_shutdown(ts=float("nan"))
    assert health.graceful_shutdown_until > time.time()


def test_scheduled_shutdown_cancelled_mid_tick_does_not_execute():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    now = time.time()
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    mqtt.health.evaluate_pc_state.return_value = MagicMock(state="READY")

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
        shutdown=ShutdownState(scheduled_ts=now - 5.0, last_schedule_attempt_at=0.0),
        pending=PendingCommands(screenshots={"s1": {"chat_id": 123, "requested_at": now - 60.0}}),
    )

    def cancel_during_ui_send(*args, **kwargs):
        route_power_callback(app, "shutdown_schedule_cancel", chat_id=123, message_id=10, callback_id="cb-cancel")
        return {"message_id": 10}

    ui.send_message.side_effect = cancel_during_ui_send
    app.scheduler.scheduler_tick(now=now)

    mqtt.publish_system_action.assert_not_called()
    mqtt.publish_desktop_action.assert_not_called()
    assert app.shutdown.scheduled_ts is None


def test_scheduled_shutdown_rescheduled_mid_tick_is_not_clobbered():
    from vds_bot.bot import PcControlBotApp

    now = time.time()
    new_target = now + 3600.0
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"

    def reschedule_on_eval(*args, **kwargs):
        app.scheduler.set_shutdown_schedule(123, new_target)
        return MagicMock(state="SHUTDOWN_OBSERVED")

    mqtt.health.evaluate_pc_state.side_effect = reschedule_on_eval

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
        shutdown=ShutdownState(scheduled_ts=now - 5.0, last_schedule_attempt_at=0.0),
    )
    app.save_state = MagicMock(return_value=True)

    app.scheduler.scheduler_tick(now=now)

    mqtt.publish_system_action.assert_not_called()
    mqtt.publish_desktop_action.assert_not_called()
    assert app.shutdown.scheduled_ts == new_target


def test_set_shutdown_schedule_rolls_back_when_save_state_fails():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    old_target = time.time() + 1800.0
    new_target = time.time() + 3600.0
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        shutdown=ShutdownState(scheduled_ts=old_target),
    )
    app.save_state = MagicMock(return_value=False)
    seq_before = app.shutdown.seq

    ok = app.scheduler.set_shutdown_schedule(123, new_target, message_id=10)
    assert ok is False
    assert app.shutdown.scheduled_ts == old_target
    assert app.shutdown.seq > seq_before
    assert "state.json" in ui.send_message.call_args[0][1]

    ui.reset_mock()
    handled = route_power_callback(
        app,
        f"shutdown_schedule_confirm:{int(new_target)}",
        chat_id=123,
        message_id=11,
        callback_id="cb-fail",
    )
    assert handled is True
    assert app.shutdown.scheduled_ts == old_target
    ui.answer_callback.assert_called_once_with("cb-fail", "Не удалось установить таймер", alert=True)


def test_shutdown_schedule_cancel_warns_when_save_state_fails():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        shutdown=ShutdownState(scheduled_ts=time.time() + 3600.0),
    )
    app.save_state = MagicMock(return_value=False)

    handled = route_power_callback(
        app,
        "shutdown_schedule_cancel",
        chat_id=123,
        message_id=12,
        callback_id="cb-cancel-fail",
    )
    assert handled is True
    assert app.shutdown.scheduled_ts is None
    ui.answer_callback.assert_called_once_with(
        "cb-cancel-fail",
        "Таймер отменён, но state.json не сохранился",
        alert=True,
    )
    msg_text = ui.send_message.call_args[0][1]
    assert "state.json" in msg_text
    assert "перезапуска" in msg_text


def test_scheduler_tick_and_power_flow_save_state_do_not_hold_locks_during_disk_io():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.power_flow import PowerFlowManager

    app_lock_held_on_save = []
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        shutdown=ShutdownState(
            pending_cmd_id="sys-1",
            pending_started_at=100.0,
            acknowledged=True,
        ),
    )
    app.mqtt.system_status = "online"
    app.mqtt.desktop_status = "online"
    app.mqtt.system_session = "unlocked"
    app.monitoring.telemetry_age.return_value = 1.0
    app.monitoring.latest_received_at = 500.0

    def check_save():
        app_lock_held_on_save.append(app.state_lock._is_owned())
        return True

    app.save_state = check_save
    app.scheduler.scheduler_tick(now=500.0)
    assert app_lock_held_on_save == [False]
    assert app.shutdown.pending_cmd_id is None

    flow_lock_held = []
    pf = PowerFlowManager(MagicMock(), MagicMock())

    def fake_persist(data, path):
        flow_lock_held.append(pf._lock.locked())
        return True

    with patch("vds_bot.power_flow.save_persisted_flow_state", side_effect=fake_persist):
        assert pf.save_state() is True
    assert flow_lock_held == [False]
