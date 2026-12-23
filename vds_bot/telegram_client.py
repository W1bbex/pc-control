#!/usr/bin/env python3

"""Telegram Bot API HTTP client with thread-pooled non-blocking network calls."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from .telegram_delivery import TelegramDelivery
from .ui_icons import ICONS as ICONS
from .ui_templates import UiTemplatesMixin

LOG = logging.getLogger("pc-control-bot.telegram_client")

# Strategic sanitizer: strips leading Unicode emojis, variation selectors, and joiners
# from button labels when icon_custom_emoji_id is used, preventing duplicate icons in Telegram UI.
EMOJI_PREFIX_RE = re.compile(
    r"^[\s\u200d\ufe0e\ufe0f\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b50\u25aa-\u25fe\u2190-\u21ff\u2900-\u297f\u2b00-\u2bff]+\s*"
)


class TelegramBotApi:
    """Telegram Bot API HTTP transport with thread-pooled sessions and composed UI templates."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.api_url = f"https://api.telegram.org/bot{token}"
        self._local = threading.local()
        self._session_override: Any = None
        self._sessions: list[Any] = []
        self._thread_sessions: list[tuple[Any, Any]] = []
        self._sessions_lock = threading.Lock()
        self.delivery = TelegramDelivery()
        self.templates = UiTemplatesMixin()

    @staticmethod
    def _build_session() -> requests.Session:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=25, pool_maxsize=25, max_retries=3)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        return sess

    @staticmethod
    def _close_session_quietly(sess: Any) -> None:
        try:
            sess.close()
        except Exception as exc:
            LOG.debug("Session close failed during cleanup: %s", exc)

    def _prune_dead_sessions_locked(self) -> None:
        alive = []
        for thread_ref, sess in getattr(self, "_thread_sessions", []):
            thread = thread_ref() if callable(thread_ref) else None
            if thread is None or (hasattr(thread, "is_alive") and not thread.is_alive()):
                self._close_session_quietly(sess)
            else:
                alive.append((thread_ref, sess))
        self._thread_sessions = alive
        self._sessions = [sess for _, sess in alive]

    @property
    def session(self) -> Any:
        override = getattr(self, "_session_override", None)
        if override is not None:
            return override
        local = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        sess = getattr(local, "session", None)
        if sess is None:
            sess = self._build_session()
            local.session = sess
            cur_thread = threading.current_thread()
            try:
                weakref.finalize(cur_thread, self._close_session_quietly, sess)
            except TypeError:
                # Some non-standard thread subclasses are not weak-referenceable.
                pass
            lock = getattr(self, "_sessions_lock", None)
            if lock is not None:
                with lock:
                    if not hasattr(self, "_thread_sessions"):
                        self._thread_sessions = []
                    self._prune_dead_sessions_locked()
                    self._thread_sessions.append((weakref.ref(cur_thread), sess))
                    self._sessions = [s for _, s in self._thread_sessions]
        return sess

    @session.setter
    def session(self, value: Any) -> None:
        self._session_override = value

    def close_sessions(self) -> None:
        delivery = getattr(self, "delivery", None)
        if delivery is not None:
            delivery.close()
        lock = getattr(self, "_sessions_lock", None)
        if lock is not None:
            with lock:
                sessions = list(getattr(self, "_sessions", ()))
                for _, sess in getattr(self, "_thread_sessions", ()):
                    if sess not in sessions:
                        sessions.append(sess)
                self._sessions.clear()
                if hasattr(self, "_thread_sessions"):
                    self._thread_sessions.clear()
        else:
            sessions = []
        for sess in sessions:
            self._close_session_quietly(sess)
        local = getattr(self, "_local", None)
        if local is not None and hasattr(local, "session"):
            delattr(local, "session")

    def sanitize_error(self, err: Any) -> str:
        s = str(err)
        if self.token:
            s = s.replace(self.token, "[REDACTED_BOT_TOKEN]")
        return s

    @staticmethod
    def _sanitize_inline_button(btn: Any) -> Any:
        if not isinstance(btn, dict):
            return btn
        btn_copy = {k: v for k, v in btn.items() if v is not None}
        if "style" in btn_copy and btn_copy["style"] not in {"primary", "success", "danger"}:
            btn_copy.pop("style", None)
        has_custom_icon = False
        if "icon_custom_emoji_id" in btn_copy:
            val = btn_copy["icon_custom_emoji_id"]
            val_str = str(val).strip() if val is not None else ""
            if not val_str or val_str.lower() in ("none", "null") or not val_str.isdigit():
                btn_copy.pop("icon_custom_emoji_id", None)
            else:
                btn_copy["icon_custom_emoji_id"] = val_str
                has_custom_icon = True
        # Strip redundant leading unicode emojis when a custom emoji chip is rendered.
        if has_custom_icon and isinstance(btn_copy.get("text"), str):
            cleaned_text = EMOJI_PREFIX_RE.sub("", btn_copy["text"]).strip()
            if cleaned_text:
                btn_copy["text"] = cleaned_text
        return btn_copy

    @classmethod
    def _sanitize_reply_markup(cls, reply_markup: Any) -> Any:
        if not isinstance(reply_markup, dict):
            return reply_markup
        sanitized = dict(reply_markup)
        rows = sanitized.get("inline_keyboard")
        if isinstance(rows, list):
            sanitized["inline_keyboard"] = [
                [cls._sanitize_inline_button(btn) for btn in row] if isinstance(row, list) else row
                for row in rows
            ]
        return sanitized

    @staticmethod
    def _extract_retry_delay(method: str, response: Any, data: Any, attempt: int) -> float | None:
        status_code = getattr(response, "status_code", None)
        if status_code == 429 or (isinstance(data, dict) and data.get("error_code") == 429):
            params = data.get("parameters") if isinstance(data, dict) else None
            raw = params.get("retry_after") if isinstance(params, dict) else None
            if raw is None:
                headers = getattr(response, "headers", None)
                raw = headers.get("Retry-After") if headers is not None and hasattr(headers, "get") else None
            if raw is None or isinstance(raw, bool):
                return 1.0
            try:
                delay = float(raw)
            except (TypeError, ValueError):
                return 1.0
            if not math.isfinite(delay) or delay > 5.0:
                return None
            return max(0.1, delay)
        if status_code in (502, 503, 504) and method.startswith(("edit", "answer", "delete", "get")):
            return float(0.5 * (2**attempt))
        return None

    def call_raw(self, method: str, payload: dict[str, Any] | None = None, timeout: float = 25) -> dict[str, Any]:
        url = f"{self.api_url}/{method}"
        if payload and isinstance(payload, dict) and "reply_markup" in payload:
            payload = dict(payload)
            payload["reply_markup"] = self._sanitize_reply_markup(payload["reply_markup"])
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                response = self.session.post(url, json=payload or {}, timeout=timeout)
                try:
                    data = response.json()
                    if not isinstance(data, dict):
                        return {"ok": False, "description": f"Unexpected JSON type: {type(data).__name__}"}
                except Exception:
                    data = {"ok": False, "description": f"HTTP {response.status_code}"}
                if not data.get("ok") and attempt < max_retries:
                    delay = self._extract_retry_delay(method, response, data, attempt)
                    if delay is not None:
                        LOG.warning("Telegram API %s transient error (attempt %d/%d); retrying in %.2fs", method, attempt + 1, max_retries + 1, delay)
                        time.sleep(delay)
                        continue
                return data
            except Exception as e:
                return {"ok": False, "description": self.sanitize_error(e)}
        return {"ok": False, "description": f"Telegram API {method} exhausted retries"}

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: float = 25) -> Any:
        data = self.call_raw(method, payload, timeout=timeout)
        if data.get("ok"):
            return data.get("result")
        safe_data = dict(data)
        if "description" in safe_data:
            safe_data["description"] = self.sanitize_error(safe_data["description"])
        LOG.warning("Telegram API %s error: %s", method, safe_data)
        return None

    def _run_delivery(self, chat_id: int | str, operation: Callable[[], Any], callback: Callable[[Any], Any] | None = None) -> Any:
        delivery = getattr(self, "delivery", None)
        if delivery is not None:
            return delivery.run(chat_id, operation, callback)
        result = operation()
        if callback:
            callback(result)
        return result

    def _guarded_send(self, chat_id: int | str, text: str, reply_markup: Any, message_id: Any, business_connection_id: str | None, guard: Callable[[], bool] | None) -> Any:
        if callable(guard) and not guard():
            return None
        mid = message_id() if callable(message_id) else message_id
        return self._send_message(chat_id, text, reply_markup, mid, business_connection_id)

    def send_message(self, chat_id: int | str, text: str, reply_markup: Any = None, message_id: Any = None, business_connection_id: str | None = None, guard: Callable[[], bool] | None = None) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._guarded_send(chat_id, text, reply_markup, message_id, business_connection_id, guard),
        )

    def send_message_with_callback(
        self, chat_id: int | str, text: str, callback: Callable[[Any], Any], reply_markup: Any = None, message_id: Any = None, business_connection_id: str | None = None, guard: Callable[[], bool] | None = None
    ) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._guarded_send(chat_id, text, reply_markup, message_id, business_connection_id, guard),
            callback=callback,
        )

    def _send_message(self, chat_id: int | str, text: str, reply_markup: Any = None, message_id: Any = None, business_connection_id: str | None = None) -> Any:
        if message_id:
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
            }
            if business_connection_id:
                payload["business_connection_id"] = business_connection_id
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup

            data = self.call_raw("editMessageText", payload, timeout=12)
            if data.get("ok"):
                return data.get("result")

            desc = (data.get("description") or "").lower()
            if "message is not modified" in desc:
                LOG.info("Telegram message %s not modified, treating as success.", message_id)
                return {"message_id": message_id, "not_modified": True}

            if "message to edit not found" in desc or "message can't be edited" in desc:
                LOG.warning("editMessageText failed (%s), message deleted/unfound, falling back to sendMessage", desc)
            else:
                LOG.warning("editMessageText failed (%s), NOT falling back to sendMessage to avoid clutter", desc)
                return None

        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload, timeout=15)

    def delete_message(self, chat_id: int | str, message_id: int | None, business_connection_id: str | None = None) -> Any:
        return self._run_delivery(chat_id, lambda: self._delete_message(chat_id, message_id, business_connection_id))

    def _delete_message(self, chat_id: int | str, message_id: int | None, business_connection_id: str | None = None) -> Any:
        if not chat_id or not message_id:
            return None
        if business_connection_id:
            return self.call(
                "deleteBusinessMessages",
                {
                    "business_connection_id": business_connection_id,
                    "message_ids": [message_id],
                },
                timeout=10,
            )
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
        }
        return self.call("deleteMessage", payload, timeout=10)

    def _post_multipart(self, method: str, data: dict[str, Any], files: dict[str, Any] | None = None, timeout: float = 15, message_id: int | None = None, warn_on_error: bool = False) -> Any:
        url = f"{self.api_url}/{method}"
        try:
            res = self.session.post(url, data=data, files=files, timeout=timeout)
            try:
                resp_data = res.json()
            except Exception:
                resp_data = {"ok": False, "description": f"HTTP {res.status_code}"}
        except Exception as e:
            msg = self.sanitize_error(e)
            log_fn = LOG.warning if warn_on_error else LOG.error
            log_fn("%s failed: %s", method, msg)
            return None

        if isinstance(resp_data, dict) and resp_data.get("ok"):
            return resp_data.get("result")

        desc = str(resp_data.get("description") or "") if isinstance(resp_data, dict) else str(resp_data)
        if message_id is not None and "message is not modified" in desc.lower():
            return {"message_id": message_id, "not_modified": True}

        safe_resp = dict(resp_data) if isinstance(resp_data, dict) else {"raw": self.sanitize_error(resp_data)}
        if "description" in safe_resp:
            safe_resp["description"] = self.sanitize_error(safe_resp["description"])
        log_fn = LOG.warning if warn_on_error else LOG.error
        log_fn("%s API error: %s", method, safe_resp)
        return None

    def send_photo(
        self,
        chat_id: int | str,
        photo: Any,
        caption: str | None = None,
        reply_markup: Any = None,
        business_connection_id: str | None = None,
        filename: str = "cover.jpg",
    ) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._send_photo(chat_id, photo, caption, reply_markup, business_connection_id, filename),
        )

    def _send_photo(self, chat_id: int | str, photo: Any, caption: str | None = None, reply_markup: Any = None, business_connection_id: str | None = None, filename: str = "cover.jpg") -> Any:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
        }
        if caption:
            data["caption"] = caption
        if reply_markup is not None:
            clean_markup = self._sanitize_reply_markup(reply_markup)
            data["reply_markup"] = json.dumps(clean_markup) if isinstance(clean_markup, dict) else clean_markup
        if business_connection_id:
            data["business_connection_id"] = business_connection_id

        if isinstance(photo, str):
            data["photo"] = photo
            return self._post_multipart("sendPhoto", data, timeout=15)
        content_type = "image/jpeg" if filename.lower().endswith((".jpg", ".jpeg")) else "image/png"
        files = {"photo": (filename, photo, content_type)}
        return self._post_multipart("sendPhoto", data, files=files, timeout=25)

    def send_document(
        self,
        chat_id: int | str,
        document: str | bytes,
        filename: str = "output.txt",
        caption: str | None = None,
        reply_markup: Any = None,
        business_connection_id: str | None = None,
    ) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._send_document(chat_id, document, filename, caption, reply_markup, business_connection_id),
        )

    def _send_document(self, chat_id: int | str, document: str | bytes, filename: str = "output.txt", caption: str | None = None, reply_markup: Any = None, business_connection_id: str | None = None) -> Any:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
        }
        if caption:
            data["caption"] = caption
        if reply_markup is not None:
            clean_markup = self._sanitize_reply_markup(reply_markup)
            data["reply_markup"] = json.dumps(clean_markup) if isinstance(clean_markup, dict) else clean_markup
        if business_connection_id:
            data["business_connection_id"] = business_connection_id

        doc_bytes = document.encode("utf-8") if isinstance(document, str) else document
        files = {"document": (filename, doc_bytes, "text/plain; charset=utf-8")}
        return self._post_multipart("sendDocument", data, files=files, timeout=30)

    def edit_message_caption(
        self,
        chat_id: int | str,
        message_id: int,
        caption: str,
        reply_markup: Any = None,
        business_connection_id: str | None = None,
    ) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._edit_message_caption(chat_id, message_id, caption, reply_markup, business_connection_id),
        )

    def _edit_message_caption(self, chat_id: int | str, message_id: int, caption: str, reply_markup: Any = None, business_connection_id: str | None = None) -> Any:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id

        data = self.call_raw("editMessageCaption", payload, timeout=10)
        if data.get("ok"):
            return data.get("result")
        desc = (data.get("description") or "").lower()
        if "message is not modified" in desc:
            return {"message_id": message_id, "not_modified": True}
        safe_data = dict(data)
        if "description" in safe_data:
            safe_data["description"] = self.sanitize_error(safe_data["description"])
        LOG.warning("editMessageCaption failed: %s", safe_data)
        return None

    def edit_message_media(
        self,
        chat_id: int | str,
        message_id: int,
        photo: Any,
        caption: str | None = None,
        reply_markup: Any = None,
        business_connection_id: str | None = None,
        filename: str = "cover.jpg",
    ) -> Any:
        return self._run_delivery(
            chat_id,
            lambda: self._edit_message_media(chat_id, message_id, photo, caption, reply_markup, business_connection_id, filename),
        )

    def _edit_message_media(self, chat_id: int | str, message_id: int, photo: Any, caption: str | None = None, reply_markup: Any = None, business_connection_id: str | None = None, filename: str = "cover.jpg") -> Any:
        media_dict: dict[str, Any] = {
            "type": "photo",
            "parse_mode": "HTML",
        }
        if caption:
            media_dict["caption"] = caption

        data: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
        }
        if reply_markup is not None:
            clean_markup = self._sanitize_reply_markup(reply_markup)
            data["reply_markup"] = json.dumps(clean_markup) if isinstance(clean_markup, dict) else clean_markup
        if business_connection_id:
            data["business_connection_id"] = business_connection_id

        if isinstance(photo, str):
            media_dict["media"] = photo
            data["media"] = json.dumps(media_dict)
            return self._post_multipart("editMessageMedia", data, timeout=15, message_id=message_id, warn_on_error=True)
        media_dict["media"] = "attach://photo"
        data["media"] = json.dumps(media_dict)
        content_type = "image/jpeg" if filename.lower().endswith((".jpg", ".jpeg")) else "image/png"
        files = {"photo": (filename, photo, content_type)}
        return self._post_multipart("editMessageMedia", data, files=files, timeout=25, message_id=message_id, warn_on_error=True)

    def answer_callback(self, callback_id: str | None, text: Any = None, alert: bool = False) -> None:
        if not callback_id:
            return
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            str_text = str(text)
            payload["text"] = str_text if len(str_text) <= 200 else str_text[:197] + "..."
            payload["show_alert"] = alert
        self.call("answerCallbackQuery", payload, timeout=8)
