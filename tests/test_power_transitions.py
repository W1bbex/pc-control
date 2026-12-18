"""Standalone unit tests for pure FSM rules and startup recovery planning (zero Telegram/MQTT I/O)."""

from vds_bot.power_state import PowerFlowStage, PowerFlowState, plan_startup_recovery
from vds_bot.power_transitions import (
    ALLOWED_STAGE_TRANSITIONS,
    can_start_power_on,
    decide_graceful_shutdown,
    decide_reboot_ack,
    decide_reboot_session,
    is_flow_expired,
    is_valid_stage_transition,
)


def test_plan_startup_recovery_handles_expired_workspace_unlocking_and_active():
    assert plan_startup_recovery(PowerFlowState(stage=PowerFlowStage.POWERING_ON, expires_at=90.0), now=100.0).action == "reset_expired"
    assert plan_startup_recovery(PowerFlowState(stage=PowerFlowStage.WORKSPACE_RUNNING, expires_at=200.0), now=100.0).action == "reset_workspace_lost"

    unlock_with_card = plan_startup_recovery(
        PowerFlowState(stage=PowerFlowStage.UNLOCKING, chat_id=1, message_id=2, expires_at=200.0),
        now=100.0,
    )
    assert unlock_with_card.action == "pause_unlock_failed"
    assert unlock_with_card.notify_unlock_interrupted is True

    unlock_headless = plan_startup_recovery(
        PowerFlowState(stage=PowerFlowStage.UNLOCKING, chat_id=None, message_id=None, expires_at=200.0),
        now=100.0,
    )
    assert unlock_headless.action == "pause_unlock_failed"
    assert unlock_headless.notify_unlock_interrupted is False

    assert plan_startup_recovery(PowerFlowState(stage=PowerFlowStage.REBOOTING, expires_at=200.0), now=100.0).action == "apply"


def test_can_start_power_on_blocks_active_stages_and_resets_expired_waiting():
    assert can_start_power_on(PowerFlowStage.IDLE, 0.0, 100.0, starting_power_on=False) == (True, False)
    assert can_start_power_on(PowerFlowStage.IDLE, 0.0, 100.0, starting_power_on=True) == (False, False)
    assert can_start_power_on(PowerFlowStage.UNLOCKING, 200.0, 100.0, starting_power_on=False) == (False, False)
    assert can_start_power_on(PowerFlowStage.WAITING_WORKSPACE_DECISION, 200.0, 100.0, starting_power_on=False) == (False, False)
    assert can_start_power_on(PowerFlowStage.WAITING_WORKSPACE_DECISION, 90.0, 100.0, starting_power_on=False) == (True, True)


def test_decide_reboot_ack_and_graceful_shutdown_rules():
    assert decide_reboot_ack("executed", {}) == ("clear_cmd", None)
    assert decide_reboot_ack("progress", {}) == ("ignore", None)
    assert decide_reboot_ack("duplicate_ignored", {}) == ("ignore", None)
    assert decide_reboot_ack("failed", {"error": "Access denied"}) == ("fail", "Access denied")
    assert decide_reboot_ack("failed", {}) == ("fail", "Ответ агента: failed")

    assert decide_graceful_shutdown(PowerFlowStage.IDLE, 100.0, 0.0, 105.0) == "noop"
    assert decide_graceful_shutdown(PowerFlowStage.UNLOCKING, 100.0, 0.0, 80.0) == "ignore_stale"
    assert decide_graceful_shutdown(PowerFlowStage.REBOOTING, 100.0, 105.0, 106.0) == "mark_reboot_offline"
    assert decide_graceful_shutdown(PowerFlowStage.UNLOCKING, 100.0, 0.0, 106.0) == "reset_flow"


def test_decide_reboot_session_offline_boot_id_and_unlock_transitions():
    assert decide_reboot_session(
        "offline", "unknown", mqtt_online=True, was_offline=False, elapsed=2.0,
        boot_id_changed=False, same_boot_id=False, reboot_with_unlock=True,
    ) == ("wait", True)

    assert decide_reboot_session(
        "online", "login_screen", mqtt_online=True, was_offline=True, elapsed=12.0,
        boot_id_changed=True, same_boot_id=False, reboot_with_unlock=True,
    ) == ("reboot_unlock_wait", False)

    assert decide_reboot_session(
        "online", "unlocked", mqtt_online=True, was_offline=True, elapsed=15.0,
        boot_id_changed=True, same_boot_id=False, reboot_with_unlock=True,
    ) == ("unlock_success", False)

    assert decide_reboot_session(
        "online", "login_screen", mqtt_online=True, was_offline=True, elapsed=15.0,
        boot_id_changed=True, same_boot_id=False, reboot_with_unlock=False,
    ) == ("reboot_done", False)

    assert is_flow_expired(PowerFlowStage.IDLE, 10.0, 100.0) is False
    assert is_flow_expired(PowerFlowStage.POWERING_ON, 90.0, 100.0) is True


def test_allowed_stage_transitions_table_covers_all_power_flow_stages():
    assert set(ALLOWED_STAGE_TRANSITIONS.keys()) == set(PowerFlowStage)
    assert is_valid_stage_transition(PowerFlowStage.IDLE, PowerFlowStage.POWERING_ON) is True
    assert is_valid_stage_transition(PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING) is True
    assert is_valid_stage_transition(PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING) is False
    assert is_valid_stage_transition("UNKNOWN_STAGE", PowerFlowStage.IDLE) is False
