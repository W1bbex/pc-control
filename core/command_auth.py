"""HMAC-SHA256 signing and verification for MQTT commands sent to Windows agents."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

HMAC_ENV_VAR = "MQTT_HMAC_SECRET"
REQUIRE_HMAC_ENV_VAR = "MQTT_REQUIRE_HMAC"


def get_hmac_secret(secret: str | None = None) -> str:
    """Return configured MQTT HMAC secret from explicit argument or environment."""
    raw = os.environ.get(HMAC_ENV_VAR, "") if secret is None else secret
    return str(raw).strip() if raw is not None else ""


def is_hmac_required(require_hmac: bool | None = None) -> bool:
    """Return True when unsigned commands must be rejected fail-closed."""
    if require_hmac is not None:
        return bool(require_hmac)
    raw = os.environ.get(REQUIRE_HMAC_ENV_VAR, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def validate_hmac_configuration(
    *, secret: str | None = None, require_hmac: bool | None = None
) -> str:
    effective_secret = get_hmac_secret(secret)
    if not effective_secret and is_hmac_required(require_hmac):
        raise RuntimeError(f"{HMAC_ENV_VAR} must be configured when {REQUIRE_HMAC_ENV_VAR}=1")
    return effective_secret


def canonical_command_bytes(payload: dict[str, Any], *, topic: str) -> bytes:
    """Serialize the destination and unsigned command in a single unambiguous envelope."""
    unsigned = {k: v for k, v in payload.items() if k != "sig"}
    return json.dumps(
        [topic, unsigned],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def compute_command_signature(payload: dict[str, Any], secret: str, *, topic: str) -> str:
    """Compute lowercase hex HMAC-SHA256 signature for an unsigned command dict."""
    return hmac.new(
        secret.encode("utf-8"),
        canonical_command_bytes(payload, topic=topic),
        hashlib.sha256,
    ).hexdigest()


def sign_command_payload(
    payload: dict[str, Any],
    *,
    topic: str,
    secret: str | None = None,
    require_hmac: bool | None = None,
) -> dict[str, Any]:
    """Return payload with 'sig' attached when HMAC secret is configured."""
    effective_secret = validate_hmac_configuration(secret=secret, require_hmac=require_hmac)
    if not effective_secret:
        return dict(payload)
    signed = dict(payload)
    signed["sig"] = compute_command_signature(signed, effective_secret, topic=topic)
    return signed


def verify_command_signature(
    payload: dict[str, Any],
    *,
    topic: str,
    secret: str | None = None,
    require_hmac: bool | None = None,
) -> tuple[bool, str]:
    """Verify command HMAC-SHA256 signature. Returns (ok, reason)."""
    effective_secret = get_hmac_secret(secret)
    if not effective_secret:
        if is_hmac_required(require_hmac):
            return False, "missing_hmac_secret"
        return True, "disabled"

    sig = payload.get("sig")
    if not isinstance(sig, str) or not sig.strip():
        return False, "missing_signature"
    signature = sig.strip().lower()
    if not signature.isascii():
        return False, "signature_mismatch"
    try:
        expected = compute_command_signature(payload, effective_secret, topic=topic)
    except (TypeError, ValueError):
        return False, "unserializable_payload"
    if not hmac.compare_digest(signature, expected):
        return False, "signature_mismatch"
    return True, "ok"
