# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.2.1] - 2026-12-24

### Added
- Added optional TLS configuration (`MQTT_USE_TLS`, `MQTT_CA_CERTS`, auto-TLS on port `8883`) in `vds_bot/config.py` and `vds_bot/mqtt_gateway.py`.
- Added strict `mypy` checks with `types-psutil` and narrow Win32 overrides across both Windows and Linux VDS targets.

### Fixed
- Hardened child process env sanitization (`TELEGRAM_USER_ID`, `codex_launch`, `vpn_manager`, `sensors`), callback authentication (`bot.py`), business payload guards (`bot_lifecycle.py`), gesture log redaction (`unlock_pat_add:`), screenshot ID correlation, and backup tar/SSH quoting plus ACL Owner SID checks.
- Fixed Antigravity reliability: inline `authStateWithContextSentinelKey` JSON validation rejecting `NaN`/`Infinity`, non-finite quota/expiry guards, locked CAS updates for `native_tokens.json`, `switch_all` rollback on failure, DB token preservation, `home` scoping in `BackgroundQuotaWorker`, and full quota cache persistence after warmup.
- Fixed VDS runtime stability: thread-local MQTT publish outcomes, `disconnect()` before `loop_stop()`, `boot_id` propagation and pure `evaluate_pc_state()`, `OperationToken` ownership guards in `workspace_runner` and `power_flow`, scheduled shutdown timestamp recovery on rejected publishes, `AUTO_LED_SEND_LOCK` serialization for manual LED calls, safe raw-text truncation before HTML escaping in Antigravity cards, `CardLease` capture for slash-command cards, poller `Retry-After`/JSON validation, bounded client retries, and bounded `TelegramDelivery` slot waits.
- Fixed `desktop/launcher` cancel identity pops, `launch_plan` warning preservation, `window_utils` `EnumWindows` signature locking, `premium_checker` atomic writes, `agent_common` rollback of busy command IDs, `deploy_vds` release marker ordering and binary `pull_remote()`, restart script UAC quoting and Program Files matching, ESP8266 `network_diagnostics.h` line drain, and comment-aware brace parsing in `check_esp_timeouts.py`.

## [2.2.0] - 2026-12-21

### Added
- Parallelized independent workspace launch steps in `desktop/launch_plan.py` so Telegram, Yandex Music, and VPN start concurrently before VPN-dependent apps (`chrome`, `antigravity`, `codex`) launch together with cancellation support.
- Added `VdsBotSettings` / `load_settings()` in `vds_bot/config.py` and eliminated import-time `get_env()` reads across `vds_bot/` and `core/antigravity/oauth_refresh.py`.
- Added strict AST guards in `tests/test_architecture_boundaries.py` enforcing `<= 80 LOC` per function, no import-time `get_env()`, narrowed exception handling, and `from __future__ import annotations` in non-empty `__init__.py` modules.

### Changed
- Removed all `mypy` overrides and legacy `C901`/`E402` lint ignores from `pyproject.toml`, lowering `max-complexity` to `10` across all 127 production modules.
- Renamed `vds_bot/telegram_ui.py` to `vds_bot/telegram_client.py` and removed the `UI_TRANSPORT_EXEMPT` boundary exception.
- Split oversized production modules (`<= 500 LOC` each) and updated `scripts/vds_manifest.py` with `core/antigravity/warmup_client.py`, `core/stealth_process.py`, `desktop/agent_bootstrap.py`, `desktop/audio_control.py`, `system/bootstrap.py`, `vds_bot/antigravity_ui_format.py`, `vds_bot/bot_lifecycle.py`, `vds_bot/monitoring_format.py`, `vds_bot/mqtt_event_helpers.py`, `vds_bot/mqtt_protocol.py`, `vds_bot/power_session_flow.py`, `vds_bot/routers/power_shutdown_handlers.py`, and `vds_bot/workspace_steps.py`.
- Added `slots=True` to all 28 dataclasses (with `frozen=True` on DTOs) and aligned GitHub Actions CI (`Python 3.10–3.13`) on both `windows-latest` and `ubuntu-latest` with `--cov-fail-under=85` branch coverage.
- Split oversized test modules and dissolved catch-all resilience test files into domain-specific suites (`<= 800 LOC`).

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
