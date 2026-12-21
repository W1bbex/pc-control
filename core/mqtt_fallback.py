"""MQTT connection fallback that retains hostname-based TLS validation."""

from __future__ import annotations

import ipaddress
import logging
import socket
from typing import Any

import paho.mqtt.client as mqtt

LOG = logging.getLogger("pc-control.mqtt-fallback")


def _handle_loop_socket_error(client: Any, err: BaseException, active_log: logging.Logger) -> int:
    active_log.warning("MQTT _loop caught Windows socket error: %s (triggering reconnect)", err)
    conn_state_cls = getattr(mqtt, "_ConnectionState", None)
    if conn_state_cls is not None:
        disconnecting = (
            conn_state_cls.MQTT_CS_DISCONNECTING,
            conn_state_cls.MQTT_CS_DISCONNECTED,
        )
        if getattr(client, "_state", None) not in disconnecting:
            client._state = conn_state_cls.MQTT_CS_CONNECTION_LOST
    try:
        if hasattr(client, "_reset_sockets"):
            client._reset_sockets()
        elif hasattr(client, "_sock_close"):
            client._sock_close()
    except Exception as cleanup_err:
        active_log.debug("MQTT socket cleanup after _loop error failed: %s", cleanup_err)
    return mqtt.MQTT_ERR_CONN_LOST


def _handle_packet_queue_error(client: Any, out_queue: Any, prev_len: int, command: Any, mid: Any, info: Any, err: BaseException, active_log: logging.Logger) -> int:
    active_log.warning("MQTT _packet_queue caught Windows socketpair error: %s", err)
    if out_queue is not None and len(out_queue) > prev_len:
        last_pkt = out_queue[-1]
        if isinstance(last_pkt, dict) and last_pkt.get("mid") == mid and last_pkt.get("command") == command:
            out_queue.pop()
    if info is not None and hasattr(info, "rc"):
        info.rc = mqtt.MQTT_ERR_NO_CONN
    try:
        if hasattr(client, "_reset_sockets"):
            client._reset_sockets(sockpair_only=True)
    except Exception as cleanup_err:
        active_log.debug("MQTT sockpair reset after _packet_queue error failed: %s", cleanup_err)
    return mqtt.MQTT_ERR_NO_CONN


def patch_paho_sockpair(logger: logging.Logger | None = None) -> None:
    """Protect paho-mqtt against Windows socketpair crashes (WinError 10054 / 1236) on sleep/reset."""
    client_cls: Any = mqtt.Client
    if getattr(client_cls, "_sockpair_patched", False):
        return
    active_log = logger or LOG
    orig_loop = client_cls._loop
    orig_packet_queue = client_cls._packet_queue

    def safe_loop(self: Any, timeout: float = 1.0) -> Any:
        try:
            return orig_loop(self, timeout)
        except (ConnectionResetError, ConnectionAbortedError, OSError) as e:
            return _handle_loop_socket_error(self, e, active_log)

    def safe_packet_queue(self: Any, command: Any, packet: Any, mid: int = 0, qos: int = 0, info: Any = None) -> Any:
        out_queue = getattr(self, "_out_packet", None)
        prev_len = len(out_queue) if out_queue is not None else 0
        try:
            return orig_packet_queue(self, command, packet, mid, qos, info)
        except (ConnectionResetError, ConnectionAbortedError, OSError) as e:
            return _handle_packet_queue_error(self, out_queue, prev_len, command, mid, info, e, active_log)

    client_cls._loop = safe_loop
    client_cls._packet_queue = safe_packet_queue
    client_cls._sockpair_patched = True


class MqttClientWithIpFallback(mqtt.Client):
    def __init__(self, *args: Any, fallback_ip: str, **kwargs: Any) -> None:
        self.fallback_ip = str(ipaddress.ip_address(fallback_ip))
        super().__init__(*args, **kwargs)

    def _create_socket(self) -> Any:
        try:
            return super()._create_socket()
        except OSError as error:
            if self._transport != "tcp" or not self._ssl or self._get_proxy():
                raise
            LOG.warning("MQTT connection to %s failed (%s); trying configured IP", self._host, error)
            conn_kwargs: dict[str, Any] = {"timeout": self._connect_timeout}
            if getattr(self, "_bind_address", "") or getattr(self, "_bind_port", 0):
                conn_kwargs["source_address"] = (self._bind_address, self._bind_port)
            tcp_socket = socket.create_connection(
                (self.fallback_ip, self._port),
                **conn_kwargs,
            )
            try:
                # Paho uses self._host for SNI and certificate hostname checks.
                return self._ssl_wrap_socket(tcp_socket)
            except Exception:
                tcp_socket.close()
                raise
