"""Serialise Telegram operations per chat without blocking MQTT event handling."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

LOG = logging.getLogger("pc-control-bot.telegram_delivery")


def get_delivery(ui: Any) -> TelegramDelivery | None:
    delivery = getattr(ui, "delivery", None)
    return delivery if isinstance(delivery, TelegramDelivery) else None


def send_message_with_callback(ui: Any, chat_id: Any, text: str, callback: Callable[[Any], Any], **kwargs: Any) -> Any:
    method = getattr(type(ui), "send_message_with_callback", None)
    cls_send = getattr(type(ui), "send_message", None)
    inst_send = getattr(ui, "send_message", None)
    has_unpatched_send = cls_send is not None and getattr(inst_send, "__func__", None) is cls_send
    if method is not None and has_unpatched_send:
        return method(ui, chat_id, text, callback, **kwargs)
    result = ui.send_message(chat_id, text, **kwargs)
    callback(result)
    return result


class TelegramDelivery:
    def __init__(self, workers: int = 4, max_pending: int = 1000) -> None:
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._queues: dict[Any, deque[tuple[Callable[[], Any], Callable[[Any], Any] | None, Future[Any]]]] = {}
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="telegram-delivery")
        self._local = threading.local()
        self._closed = False
        self._cancel_pending = False
        self._pending_count = 0
        self._max_pending = max_pending

    @contextmanager
    def event_context(self) -> Iterator[None]:
        previous = getattr(self._local, "event", False)
        self._local.event = True
        try:
            yield
        finally:
            self._local.event = previous

    def in_event_context(self) -> bool:
        return bool(getattr(self._local, "event", False))

    def submit(self, chat_id: Any, operation: Callable[[], Any], callback: Callable[[Any], Any] | None = None) -> Future[Any]:
        result: Future[Any] = Future()
        with self._lock:
            if self._closed:
                LOG.warning("Telegram delivery is closed for chat %s", chat_id)
                result.set_exception(RuntimeError("Telegram delivery is closed"))
                return result
            if self._pending_count >= self._max_pending:
                LOG.error("Telegram delivery queue is full for chat %s", chat_id)
                result.set_exception(RuntimeError("Telegram delivery queue is full"))
                return result
            self._pending_count += 1
            queue = self._queues.get(chat_id)
            if queue is None:
                queue = deque()
                self._queues[chat_id] = queue
                queue.append((operation, callback, result))
                try:
                    self._executor.submit(self._drain, chat_id)
                except RuntimeError as error:
                    del self._queues[chat_id]
                    self._pending_count -= 1
                    LOG.exception("Could not start Telegram delivery for chat %s", chat_id)
                    result.set_exception(error)
            else:
                queue.append((operation, callback, result))
        return result

    def _drain(self, chat_id: Any) -> None:
        self._local.worker_chat = chat_id
        try:
            while True:
                with self._lock:
                    queue = self._queues[chat_id]
                    if not queue:
                        del self._queues[chat_id]
                        self._idle.notify_all()
                        return
                    operation, callback, result = queue.popleft()
                    if self._cancel_pending:
                        result.cancel()
                        self._pending_count -= 1
                        continue
                try:
                    value = operation()
                    if callback:
                        callback(value)
                    result.set_result(value)
                except Exception as error:
                    LOG.exception("Telegram operation failed for chat %s", chat_id)
                    result.set_exception(error)
                finally:
                    with self._lock:
                        self._pending_count -= 1
        finally:
            del self._local.worker_chat

    @staticmethod
    def _wait_for_slot(chat_id: Any, ready: threading.Event, result: Future[Any], timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while not ready.wait(0.1):
            if result.done():
                result.result()
            if time.monotonic() >= deadline:
                result.cancel()
                raise TimeoutError(f"Timed out waiting for Telegram delivery slot for chat {chat_id}")

    def run(self, chat_id: Any, operation: Callable[[], Any], callback: Callable[[Any], Any] | None = None) -> Any:
        if hasattr(self._local, "worker_chat") and self._local.worker_chat == chat_id:
            value = operation()
            if callback:
                callback(value)
            return value
        if getattr(self._local, "event", False):
            self.submit(chat_id, operation, callback)
            return None

        ready = threading.Event()
        finished = threading.Event()

        def reserve() -> None:
            ready.set()
            finished.wait()

        result = self.submit(chat_id, reserve)
        self._wait_for_slot(chat_id, ready, result)
        prev_worker_chat = getattr(self._local, "worker_chat", None)
        had_worker_chat = hasattr(self._local, "worker_chat")
        self._local.worker_chat = chat_id
        try:
            value = operation()
            if callback:
                callback(value)
            return value
        finally:
            if had_worker_chat:
                self._local.worker_chat = prev_worker_chat
            elif hasattr(self._local, "worker_chat"):
                del self._local.worker_chat
            finished.set()

    def close(self, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        with self._idle:
            self._closed = True
            while self._queues:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    LOG.warning("Timed out waiting for Telegram delivery to drain")
                    self._cancel_pending = True
                    break
                self._idle.wait(remaining)
        self._executor.shutdown(wait=False)
