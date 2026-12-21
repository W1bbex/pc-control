from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

LOG = logging.getLogger("pc-control-bot.health_engine")

PC_LIFECYCLE_COMPONENTS = ("windows_system", "windows_session", "windows_desktop", "telemetry")


def parse_ts(ts: Any) -> float | None:
    """Safely convert an incoming timestamp to a finite float or None."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        val = float(ts)
    except (ValueError, TypeError):
        return None
    return val if math.isfinite(val) else None


class PCState:
    READY = "READY"
    LOCKED = "LOCKED"
    BOOTING = "BOOTING"
    DEGRADED = "DEGRADED"
    SHUTDOWN_OBSERVED = "SHUTDOWN_OBSERVED"
    UNREACHABLE = "UNREACHABLE"


@dataclass(slots=True)
class PCStateInfo:
    state: str
    label: str
    reason: str
    telemetry_age: float | None
    system_status: str
    desktop_status: str
    session_status: str
    esp_status: str
    mqtt_online: bool


class ComponentState:
    def __init__(self, name: str, stale_threshold: float = 120.0) -> None:
        self.name = name
        self.status = "unknown"
        self.boot_id: str | None = None
        self.last_ts = 0.0
        self.local_updated_at = 0.0
        self.stale_threshold = stale_threshold
        self._last_future_skew = False

    def _normalize_ts(self, ts: Any, now: float, is_retained: bool, log: Callable[..., Any]) -> float | None:
        parsed_ts = parse_ts(ts)
        if ts is not None and parsed_ts is None:
            log(logging.WARNING, "Invalid non-numeric ts received for %s: %r", self.name, ts)
        if parsed_ts is not None and parsed_ts <= 0:
            if not is_retained:
                log(logging.DEBUG, "Component %s reported ts=%.2f (pre-NTP live packet), mapping to local time %.2f", self.name, parsed_ts, now)
                return now
            log(logging.DEBUG, "Component %s reported retained ts=%.2f (pre-NTP), ignoring timestamp", self.name, parsed_ts)
            return None
        return parsed_ts

    def _evaluate_freshness(self, status: str, ts: float | None, now: float) -> tuple[str, bool]:
        if self.name in ("mqtt_broker", "telegram"):
            return status, False
        if ts is None:
            # Without TS, we cannot trust freshness, EXCEPT for offline (LWT)
            return ("unknown" if status != "offline" else status), False
        age = now - ts
        if age < -600.0:
            return ("stale" if status in ("online", "unlocked", "locked", "fresh") else status), True
        if age > self.stale_threshold and status in ("online", "unlocked", "locked", "fresh", "login_screen"):
            return "stale", False
        return status, False

    def update(self, status: Any, boot_id: str | None = None, ts: Any = None, is_retained: bool = False, *, log: Callable[..., Any] = LOG.log) -> bool:
        now = time.time()
        status = status or "unknown"
        if boot_id is not None:
            real_reboot = self.boot_id is not None and boot_id != self.boot_id
            cold_live_boot = self.boot_id is None and not is_retained and self.status in ("offline", "unknown")
            if real_reboot or cold_live_boot:
                log(logging.INFO, "Component %s rebooted or woke from offline (boot_id: %s). Resetting timestamp sequence.", self.name, boot_id)
                self.last_ts = 0.0
            self.boot_id = boot_id

        ts = self._normalize_ts(ts, now, is_retained, log)
        if ts is not None and self.last_ts is not None and self.last_ts > 0.0 and ts < self.last_ts:
            log(logging.DEBUG, "Ignoring out-of-order packet for %s (ts=%.2f < last_ts=%.2f)", self.name, ts, self.last_ts)
            return False

        status, future_skew = self._evaluate_freshness(status, ts, now)
        self.status = status
        self._last_future_skew = future_skew
        if ts is not None and not future_skew:
            self.last_ts = ts
        self.local_updated_at = now
        return True

    def check_stale(self) -> bool:
        if self.status in ("online", "unlocked", "locked", "fresh", "login_screen"):
            if time.time() - self.local_updated_at > self.stale_threshold:
                self.status = "stale"
                return True
        return False


class HealthEngine:
    _log_records: list[tuple[Any, ...]] | None

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._log_records = None
        self.components = {
            "telegram": ComponentState("telegram", 60.0),
            "mqtt_broker": ComponentState("mqtt_broker", 30.0),
            "esp": ComponentState("esp", 120.0),
            "windows_system": ComponentState("windows_system", 45.0),
            "windows_session": ComponentState("windows_session", 45.0),
            "windows_desktop": ComponentState("windows_desktop", 45.0),
            "telemetry": ComponentState("telemetry", 45.0),
        }
        self.shutdown_observed_until = 0.0
        self.shutdown_observed_at = 0.0
        self.graceful_shutdown_until = 0.0
        self.graceful_shutdown_at = 0.0
        self.graceful_shutdown_reason = ""

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group health changes and emit their diagnostics after releasing the lock."""
        records: list[tuple[Any, ...]] | None = None
        try:
            with self._lock:
                if self._log_records is None:
                    records = self._log_records = []
                try:
                    yield
                finally:
                    if records is not None:
                        self._log_records = None
        finally:
            if records:
                for record in records:
                    LOG.log(*record)

    def _record_log(self, *record: Any) -> None:
        if self._log_records is not None:
            self._log_records.append(record)

    def update(self, component: str, status: Any, boot_id: str | None = None, ts: Any = None, is_retained: bool = False) -> bool:
        with self.transaction():
            return self._update(component, status, boot_id, ts, is_retained)

    @staticmethod
    def _resolve_lifecycle_event(comp: ComponentState, old_boot_id: str | None, boot_id: str | None, parsed_ts: float | None, is_retained: bool) -> tuple[float, bool]:
        msg_ts = (
            parsed_ts
            if (parsed_ts is not None and parsed_ts > 0)
            else (comp.last_ts if comp.last_ts > 0 else time.time())
        )
        reboot_detected = bool(
            boot_id
            and ((old_boot_id and boot_id != old_boot_id) or (old_boot_id is None and not is_retained))
        )
        return msg_ts, reboot_detected

    def _is_pre_shutdown_heartbeat(self, component: str, msg_ts: float) -> bool:
        if self.graceful_shutdown_at > 0 and msg_ts <= self.graceful_shutdown_at:
            self._record_log(
                logging.INFO,
                "Ignored pre-shutdown heartbeat from %s (ts=%.2f <= shutdown_ts)",
                component,
                msg_ts,
            )
            return True
        if self.shutdown_observed_at > 0 and msg_ts <= self.shutdown_observed_at:
            self._record_log(
                logging.INFO,
                "Ignored pre-shutdown heartbeat from %s (ts=%.2f <= shutdown_observed_at)",
                component,
                msg_ts,
            )
            return True
        return False

    def _update(self, component: str, status: Any, boot_id: str | None, ts: Any, is_retained: bool) -> bool:
        if component not in self.components:
            return False
        comp = self.components[component]
        old_boot_id = comp.boot_id

        # Only live, accepted PC lifecycle components with valid timestamps may clear shutdown flags.
        # Auxiliary 24/7 components (esp, mqtt_broker, telegram) stay online while the PC is off.
        parsed_ts = parse_ts(ts)
        invalid_ts = ts is not None and parsed_ts is None
        is_live_lifecycle = (
            component in PC_LIFECYCLE_COMPONENTS
            and not invalid_ts
            and status in ("online", "unlocked", "locked", "fresh")
        )

        if is_live_lifecycle:
            msg_ts, reboot_detected = self._resolve_lifecycle_event(
                comp, old_boot_id, boot_id, parsed_ts, is_retained
            )
            if not reboot_detected and self._is_pre_shutdown_heartbeat(component, msg_ts):
                return False

        accepted = comp.update(status, boot_id, ts, is_retained, log=self._record_log)
        future_skew = getattr(comp, "_last_future_skew", False)
        if is_live_lifecycle and accepted and not future_skew:
            msg_ts, reboot_detected = self._resolve_lifecycle_event(
                comp, old_boot_id, boot_id, parsed_ts, is_retained
            )
            if reboot_detected or msg_ts > self.shutdown_observed_at:
                self.clear_shutdown_observed()
            if reboot_detected or msg_ts > self.graceful_shutdown_at:
                self.clear_graceful_shutdown()
        return accepted

    def get_status(self, component: str) -> str:
        with self._lock:
            return self.components[component].status if component in self.components else "unknown"

    def get_statuses(self) -> dict[str, str]:
        with self._lock:
            return {name: comp.status for name, comp in self.components.items()}

    def set_shutdown_observed(self, ttl: float = 3600.0, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.transaction():
            self.shutdown_observed_at = ts
            self.shutdown_observed_until = ts + ttl
            self._record_log(logging.INFO, "Shutdown observed until %s", self.shutdown_observed_until)

    def clear_shutdown_observed(self) -> None:
        with self.transaction():
            if self.shutdown_observed_until > 0.0:
                self.shutdown_observed_until = 0.0
                self.shutdown_observed_at = 0.0
                self._record_log(logging.INFO, "Clearing shutdown observed state")

    def _can_apply_graceful_shutdown(self, comp: ComponentState, name: str, *, boot_id: str | None, parsed_ts: float | None, is_retained: bool) -> bool:
        comp_active = comp.status in ("online", "unlocked", "locked", "fresh")
        if is_retained and comp_active:
            self._record_log(logging.INFO, "Ignoring retained graceful_shutdown for active %s", name)
            return False
        if boot_id and comp.boot_id and boot_id != comp.boot_id and (comp_active or comp.last_ts > 0):
            self._record_log(logging.INFO, "Ignoring graceful_shutdown from previous boot (%s != %s)", boot_id, comp.boot_id)
            return False
        if parsed_ts is not None and parsed_ts > 0 and comp.last_ts > 0 and parsed_ts < comp.last_ts:
            self._record_log(logging.INFO, "Ignoring stale graceful_shutdown for %s (ts=%.2f < last_ts=%.2f)", name, parsed_ts, comp.last_ts)
            return False
        return True

    @staticmethod
    def _normalize_graceful_shutdown_ts(ts: Any, parsed_ts: float | None, now: float) -> float:
        if ts is None:
            return now
        if parsed_ts is None:
            LOG.warning("Ignoring non-numeric graceful_shutdown ts=%r; using local time", ts)
            return now
        if parsed_ts <= 0:
            LOG.debug("Pre-NTP graceful_shutdown ts=%.2f mapped to local time %.2f", parsed_ts, now)
            return now
        return parsed_ts

    def set_graceful_shutdown(
        self,
        ts: Any = None,
        ttl: float = 2592000.0,
        reason: str = "windows_shutdown",
        *,
        component: str | None = None,
        boot_id: str | None = None,
        is_retained: bool = False,
    ) -> bool:
        now = time.time()
        parsed_ts = parse_ts(ts) if ts is not None else None
        now_ts = self._normalize_graceful_shutdown_ts(ts, parsed_ts, now)

        with self.transaction():
            check_components = [component] if component and component in self.components else ["windows_system", "windows_desktop"]
            for name in check_components:
                comp = self.components.get(name)
                if comp is not None and not self._can_apply_graceful_shutdown(comp, name, boot_id=boot_id, parsed_ts=parsed_ts, is_retained=is_retained):
                    return False

            if parsed_ts is not None and parsed_ts > now + 300.0:
                self._record_log(logging.WARNING, "Clamping future graceful_shutdown ts=%.2f to now=%.2f", parsed_ts, now)
                now_ts = now

            self.graceful_shutdown_at = now_ts
            self.graceful_shutdown_until = now_ts + ttl
            self.graceful_shutdown_reason = reason
            for key in ("windows_system", "windows_desktop"):
                if key in self.components:
                    self.components[key].status = "offline"
                    self.components[key].last_ts = max(self.components[key].last_ts, now_ts)
            if boot_id and "windows_system" in self.components:
                self.components["windows_system"].boot_id = boot_id
            if "windows_session" in self.components:
                self.components["windows_session"].status = "unknown"
            self._record_log(logging.INFO, "Graceful shutdown recorded at %.2f (reason=%s)", now_ts, reason)
            return True

    def clear_graceful_shutdown(self) -> None:
        with self.transaction():
            if self.graceful_shutdown_until > 0.0:
                self.graceful_shutdown_until = 0.0
                self.graceful_shutdown_at = 0.0
                self.graceful_shutdown_reason = ""
                self._record_log(logging.INFO, "Clearing graceful shutdown state")

    def check_all_stale(self) -> list[str]:
        with self._lock:
            changed = []
            for name, comp in self.components.items():
                if name != "mqtt_broker" and comp.check_stale():
                    changed.append(name)
            return changed

    def set_all_unknown(self, exclude: Iterable[str] | None = None) -> None:
        exclude_set = set(exclude or ())
        with self.transaction():
            for name, comp in self.components.items():
                if name not in exclude_set:
                    comp.status = "unknown"
            # When broker drops, shutdown_observed is also unprovable
            self.clear_shutdown_observed()

    def evaluate_pc_state(self, telemetry_age: float | None = None, now: float | None = None) -> PCStateInfo:
        with self.transaction():
            return self._evaluate_pc_state(telemetry_age, now)

    @staticmethod
    def _make_state_info(
        state: str,
        label: str,
        reason: str,
        telemetry_age: Any,
        sys_status: str,
        desk_status: str,
        sess_status: str,
        esp_status: str,
        *,
        mqtt_online: bool = True,
    ) -> PCStateInfo:
        return PCStateInfo(
            state=state,
            label=label,
            reason=reason,
            telemetry_age=telemetry_age,
            system_status=sys_status,
            desktop_status=desk_status,
            session_status=sess_status,
            esp_status=esp_status,
            mqtt_online=mqtt_online,
        )

    def _evaluate_offline_shutdown(
        self, now: float, telemetry_age: Any, sys_status: str, desk_status: str, sess_status: str, esp_status: str,
    ) -> PCStateInfo | None:
        offline_statuses = ("offline", "unknown", "stale", "shutdown", "graceful_shutdown")
        is_both_offline = sys_status in offline_statuses and desk_status in offline_statuses
        if not is_both_offline:
            if now < self.shutdown_observed_until:
                self.clear_shutdown_observed()
            if now < self.graceful_shutdown_until:
                self.clear_graceful_shutdown()
            return None

        if now < self.shutdown_observed_until:
            return self._make_state_info(
                PCState.SHUTDOWN_OBSERVED, "🔴 Выключен (наблюдается)",
                "ПК перестал отвечать после принятой команды выключения",
                telemetry_age, sys_status, desk_status, sess_status, esp_status,
            )
        if now < self.graceful_shutdown_until:
            return self._make_state_info(
                PCState.SHUTDOWN_OBSERVED, "🔴 Выключен (штатно)",
                "ПК штатно завершил работу через Windows",
                telemetry_age, sys_status, desk_status, sess_status, esp_status,
            )
        return None

    def _evaluate_system_online(
        self, telemetry_age: Any, sys_status: str, desk_status: str, sess_status: str, esp_status: str, telem_fresh: bool,
    ) -> PCStateInfo:
        if sess_status in ("locked", "login_screen"):
            return self._make_state_info(PCState.LOCKED, "🟡 Экран входа", "Экран Windows заблокирован или ожидает входа", telemetry_age, sys_status, desk_status, sess_status, esp_status)
        if sess_status != "unlocked":
            return self._make_state_info(PCState.BOOTING, "🟡 Загружается", f"Система отвечает, сессия: {sess_status}", telemetry_age, sys_status, desk_status, sess_status, esp_status)

        if desk_status == "online" and telem_fresh:
            if esp_status in ("offline", "stale"):
                return self._make_state_info(PCState.DEGRADED, "🟡 ESP недоступна", "Сеанс разблокирован, но модуль питания ESP8266 недоступен (отключен)", telemetry_age, sys_status, desk_status, sess_status, esp_status)
            return self._make_state_info(PCState.READY, "🟢 Готов к работе", "Сеанс разблокирован, desktop-агент онлайн, телеметрия свежая", telemetry_age, sys_status, desk_status, sess_status, esp_status)

        reasons = []
        if desk_status != "online":
            reasons.append(f"desktop-агент {desk_status}")
        if esp_status in ("offline", "stale"):
            reasons.append(f"модуль ESP8266 {esp_status}")
        if telemetry_age is None:
            reasons.append("телеметрия ещё не получена")
        elif not telem_fresh:
            reasons.append(f"телеметрия устарела ({int(telemetry_age)}с)")
        return self._make_state_info(
            PCState.DEGRADED, "🟡 Ограниченная работа", "Сеанс разблокирован, но " + ", ".join(reasons),
            telemetry_age, sys_status, desk_status, sess_status, esp_status,
        )

    def _evaluate_pc_state(self, telemetry_age: float | None, now: float | None) -> PCStateInfo:
        now = time.time() if now is None else float(now)
        mqtt_status = self.get_status("mqtt_broker")
        sys_status = self.get_status("windows_system")
        desk_status = self.get_status("windows_desktop")
        sess_status = self.get_status("windows_session")
        esp_status = self.get_status("esp")
        telem_status = self.get_status("telemetry")

        if mqtt_status != "online":
            return self._make_state_info(PCState.UNREACHABLE, "⚪ Нет связи с системой", "Бот потерял связь с MQTT-брокером", telemetry_age, sys_status, desk_status, sess_status, esp_status, mqtt_online=False)

        shutdown_info = self._evaluate_offline_shutdown(now, telemetry_age, sys_status, desk_status, sess_status, esp_status)
        if shutdown_info is not None:
            return shutdown_info

        telem_fresh = telem_status == "fresh" and telemetry_age is not None and telemetry_age <= 90.0
        if sys_status == "online":
            return self._evaluate_system_online(telemetry_age, sys_status, desk_status, sess_status, esp_status, telem_fresh)

        if desk_status == "online" or telem_fresh:
            effective_sess = "unlocked" if sess_status in ("unknown", "", None) else sess_status
            reasons = [f"системный агент {sys_status}"]
            if esp_status in ("offline", "stale"):
                reasons.append(f"ESP8266 {esp_status}")
            return self._make_state_info(
                PCState.DEGRADED, "🟡 Ограниченная работа",
                f"ПК включён (desktop: {desk_status}), но " + ", ".join(reasons),
                telemetry_age, sys_status, desk_status, effective_sess, esp_status,
            )

        return self._make_state_info(
            PCState.UNREACHABLE, "⚪ Связь потеряна",
            "Связь потеряна, состояние ПК неизвестно (нет подтверждения выключения)",
            telemetry_age, sys_status, desk_status, sess_status, esp_status,
        )

