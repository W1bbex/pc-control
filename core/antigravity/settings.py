from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from core.runtime_config import get_env

REFRESH_INTERVAL_PRESETS: tuple[int, ...] = (2, 5, 10, 15)
WARMUP_SCOPES: tuple[str, ...] = ("both", "5h", "weekly")
EMAIL_DISPLAY_MODES: tuple[str, ...] = ("full", "masked", "name")
DEFAULT_TARGET_MODES: tuple[str, ...] = ("ask", "ide", "classic", "agy", "all")


@dataclass(frozen=True, slots=True)
class AppSettings:
    auto_refresh: bool = True
    refresh_interval_min: int = 5
    refresh_on_startup: bool = True
    auto_warmup: bool = False
    warmup_scope: str = "both"
    skip_restricted: bool = True
    email_display: str = "full"
    default_target: str = "ask"
    auto_close_clients: bool = True
    show_3p_quotas: bool = False
    exact_percent: bool = True


def get_settings_path() -> Path:
    override = get_env("AG_SETTINGS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".open-ag-local" / "settings.json"


def _as_bool(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _as_choice(value: object, allowed: tuple[str, ...], default: str) -> str:
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in allowed:
            return norm
    return default


def _as_interval(value: object, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if value in REFRESH_INTERVAL_PRESETS:
            return value
    return default


def load_settings(path: Path | None = None) -> AppSettings:
    """Load persisted settings, falling back cleanly to defaults on missing/corrupt input."""
    target = Path(path) if path is not None else get_settings_path()
    defaults = AppSettings()
    if not target.is_file():
        return defaults
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return defaults
    if not isinstance(raw, dict):
        return defaults

    return AppSettings(
        auto_refresh=_as_bool(raw.get("auto_refresh"), defaults.auto_refresh),
        refresh_interval_min=_as_interval(
            raw.get("refresh_interval_min"), defaults.refresh_interval_min
        ),
        refresh_on_startup=_as_bool(
            raw.get("refresh_on_startup"), defaults.refresh_on_startup
        ),
        auto_warmup=_as_bool(raw.get("auto_warmup"), defaults.auto_warmup),
        warmup_scope=_as_choice(
            raw.get("warmup_scope"), WARMUP_SCOPES, defaults.warmup_scope
        ),
        skip_restricted=_as_bool(raw.get("skip_restricted"), defaults.skip_restricted),
        email_display=_as_choice(
            raw.get("email_display"), EMAIL_DISPLAY_MODES, defaults.email_display
        ),
        default_target=_as_choice(
            raw.get("default_target"), DEFAULT_TARGET_MODES, defaults.default_target
        ),
        auto_close_clients=_as_bool(
            raw.get("auto_close_clients"), defaults.auto_close_clients
        ),
        show_3p_quotas=_as_bool(raw.get("show_3p_quotas"), defaults.show_3p_quotas),
        exact_percent=_as_bool(raw.get("exact_percent"), defaults.exact_percent),
    )


def save_settings(settings: AppSettings, path: Path | None = None) -> None:
    """Atomically persist settings to JSON without modifying cloud_accounts.db."""
    target = Path(path) if path is not None else get_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(settings), indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-settings-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _mask_token(local: str) -> str:
    if len(local) <= 2:
        return f"{local[:1]}***"
    if len(local) <= 4:
        return f"{local[:1]}***{local[-1:]}"
    return f"{local[:2]}***{local[-2:]}"


def mask_email(email: str, mode: str = "full", *, name: str = "") -> str:
    """Format an email address according to the configured privacy mode."""
    norm = (mode or "full").strip().lower()
    if norm == "full":
        return email
    if norm == "name":
        clean_name = (name or "").strip()
        return clean_name if clean_name else "***"
    if norm == "masked":
        clean = (email or "").strip()
        if not clean:
            return ""
        if "@" in clean:
            local, domain = clean.split("@", 1)
            return f"{_mask_token(local)}@{domain}"
        return _mask_token(clean)
    return email
