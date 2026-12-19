# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.1.1] - 2026-12-19

### Added
- Extracted cohesive modules: `core/media_defaults.py`, `core/media_yandex.py`, `core/antigravity/native_store.py`, `desktop/vpn_probes.py`, `scripts/backup_collectors.py`, `scripts/backup_manifest.py`, `vds_bot/card_ownership.py`, `vds_bot/pending_activity.py`, `vds_bot/physical_morse.py`, `vds_bot/physical_events.py`, and `vds_bot/player_ui.py`.
- Typed `PcControlBotApp` runtime state dataclasses (`ShutdownState`, `PlayerCardState`, `ConsoleState`, `PendingCommands`) in `vds_bot/bot_state.py`.

### Changed
- Unified atomic file writes in `core/atomic_files.py` with exclusive binary creation, strict permission checks, and optional readback verification; registered it in `scripts/vds_manifest.py`.
- Removed `TelegramBotApi.__getattr__` delegation, legacy `_synced_*` compatibility syncing in `CardOwnership`, pass-through wrappers in `PowerFlowManager`, dead proxies in `ui_templates.py`/`ui_markups.py`, router import cycles, and private cross-module imports.
- Grouped runtime mutations in `vds_bot` services, routers, and tests onto the new dataclasses and `navigate_card()`, preserving the `state.json` schema and single lock ownership in `PowerFlowManager`.
- Decomposed complex branches in `desktop/launcher.py`, `desktop/action_dispatcher.py`, `desktop/vpn_manager.py`, `vds_bot/health_engine.py`, `vds_bot/physical_button.py`, and `scripts/auto_backup.py`.

### Fixed
- Narrowed broad silent exception handlers across agents, core modules, desktop helpers, and scripts with targeted catches and debug logging.
- Added explicit positive integer PID validation before calling `taskkill` in `core/process_utils.py`.
- Accepted the subscribed MQTT readiness log line in `scripts/deploy_vds.py` post-deploy verification to avoid false warnings.

## [2.1.0] - 2026-12-18

### Added
- Unified VDS release and backup file manifest in `scripts/vds_manifest.py` with automated coverage checks (`tests/test_vds_manifest_sync.py`).
- Typed flow state load results (`FlowStateLoadResult`) and startup recovery planner (`StartupRecoveryPlan`, `plan_startup_recovery`) in `vds_bot/power_state.py`.
- Centralized FSM transition rules (`ALLOWED_STAGE_TRANSITIONS`, `is_valid_stage_transition`) in `vds_bot/power_transitions.py` with standalone unit tests (`tests/test_power_transitions.py`).
- Dedicated `vds_bot` modules: `auto_led.py`, `dashboard_refresher.py`, `pending_timeouts.py`, `antigravity_ack.py`, `mqtt_notifications.py`, and `power_effects.py`.
- Dedicated Antigravity quota modules: `core/antigravity/quota_cache.py` and `core/antigravity/quota_view.py`.
- Enforced McCabe cyclomatic complexity check (`C901`, `max-complexity = 20`) in `pyproject.toml`.

### Changed
- Converted `PowerFlowStage` to `str, Enum`, unified persisted field parsing/serialization into a single schema specification, and rejected string coercion of boolean flags.
- Simplified high-complexity routers, desktop/system action dispatchers, Yandex catalog resolution, activity logging loops, emoji uploads, and launch card formatting using dispatch tables and flat helpers.
- Split `PowerScheduler`, `MqttDispatcher`, `PowerFlowManager`, and `quota_client` into cohesive single-responsibility modules while preserving compatibility delegates and re-exports.
- Tightened `PcControlBotApp` runtime attribute annotations for `mypy 2.5.0` and replaced suppressed `except Exception: pass` handlers in target modules with narrow catches and debug logging.
- Captured and reused genuine Antigravity 2.0 native Vault tokens (`native_tokens.json`), expanded switch leeway, and refreshed active vault tokens preemptively.

### Fixed
- Deleted corrupt `flow_state.json` payloads (including non-object JSON and unknown FSM stages) during startup recovery while preserving persisted state on transient `OSError` read failures.
- Enforced delivery-time `CardOwnership` guards for queued card edits and pending activity timeout notifications.
- Recorded processed media command IDs only after successful execution so transient failures do not suppress retries.
- Suppressed console window flashing and detached stdio when launching Antigravity IDE from background agents.

## [2.0.0] - 2026-12-17

### Added
- Baseline `v2.0.0` release covering Telegram remote control bot, Windows system/desktop agents, ESP8266 hardware power/button MQTT bridge, and Antigravity account/quota management.
