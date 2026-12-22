"""HTTP JSON helper and warmup generation ping client for Antigravity."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from core.antigravity.models import AccountRecord
from core.antigravity.oauth_refresh import is_token_expired, refresh_access_token
from core.antigravity.quota_view import pick_warmup_model, pick_warmup_word

LOG = logging.getLogger("pc-control-agent.antigravity.quota")

INTERNAL_GENERATE_BASES = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal",
)
CONTENT_USER_AGENT = "antigravity/hub/2.17.0 (aidev_client; os_type=windows; arch=amd64; cl=986210228)"


def post_json(
    url: str,
    access_token: str,
    body: dict[str, Any],
    user_agent: str,
    timeout: float = 15.0,
    opener: Any = urllib.request.urlopen,
    stream: bool = False,
) -> tuple[int, dict[str, Any] | str]:
    """Send authenticated JSON POST request and return (status_code, parsed_body_or_error)."""
    raw_body = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": user_agent,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if stream:
                chunk = resp.read(256)
                return status, chunk.decode("utf-8", errors="replace")
            raw = resp.read().decode("utf-8", errors="replace")
            return status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return exc.code, detail


def build_warmup_request_body(chosen_model: str, word: str, project_id: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "requestId": f"agent/{int(time.time() * 1000)}/{uuid.uuid4().hex[:8]}",
        "model": chosen_model,
        "userAgent": "antigravity",
        "requestType": "agent",
        "enabledCreditTypes": ["GOOGLE_ONE_AI"],
        "request": {
            "generationConfig": {
                "temperature": 0,
                "topK": 40,
                "topP": 1,
                "maxOutputTokens": 16,
            },
            "contents": [{"role": "user", "parts": [{"text": word}]}],
        },
    }
    if project_id:
        body["project"] = project_id
    return body


def try_warmup_endpoint(
    url: str,
    is_stream: bool,
    current: AccountRecord,
    body: dict[str, Any],
    *,
    timeout: float,
    refresher: Callable[..., Any],
    opener: Any,
) -> tuple[AccountRecord, int | None, str]:
    try:
        status, detail = post_json(
            url, current.token.access_token, body, CONTENT_USER_AGENT,
            timeout=timeout, opener=opener, stream=is_stream,
        )
    except urllib.error.URLError as exc:
        return current, None, f"Network error: {exc.reason}"

    if status == 401 and current.token.refresh_token:
        current = replace(current, token=refresher(current.token))
        status, detail = post_json(
            url, current.token.access_token, body, CONTENT_USER_AGENT,
            timeout=timeout, opener=opener, stream=is_stream,
        )
    return current, status, f"HTTP {status}: {str(detail)[:160]}"


def send_warmup_ping(
    account: AccountRecord,
    *,
    model: str | None = None,
    prompt_word: str | None = None,
    timeout: float = 25.0,
    refresher: Callable[..., Any] = refresh_access_token,
    opener: Any = urllib.request.urlopen,
    fetch_project_context_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Send a minimal v1internal generation request to trigger the account's quota timer."""
    current = account
    if is_token_expired(current.token) and current.token.refresh_token:
        current = replace(current, token=refresher(current.token))

    project_id = current.token.project_id
    if not project_id and fetch_project_context_fn is not None:
        try:
            project_id, _ = fetch_project_context_fn(
                current.token.access_token, timeout=timeout, opener=opener,
            )
            if project_id:
                current = replace(current, token=replace(current.token, project_id=project_id))
        except Exception as exc:
            LOG.debug("Warmup project context lookup failed for %s: %s", current.email, exc)

    chosen_model = model or pick_warmup_model(current)
    word = prompt_word if prompt_word is not None else pick_warmup_word()
    body = build_warmup_request_body(chosen_model, word, project_id)

    last_err = "Warmup request failed"
    for base in INTERNAL_GENERATE_BASES:
        for suffix, is_stream in ((":streamGenerateContent?alt=sse", True), (":generateContent", False)):
            current, status, msg = try_warmup_endpoint(
                f"{base}{suffix}", is_stream, current, body,
                timeout=timeout, refresher=refresher, opener=opener,
            )
            if status is None:
                last_err = msg
                continue
            if 200 <= status < 300:
                return {
                    "account": current, "email": current.email, "model": chosen_model,
                    "prompt": word, "status": status,
                }
            last_err = msg
            if status in (401, 403, 429):
                raise RuntimeError(last_err)
    raise RuntimeError(last_err)
