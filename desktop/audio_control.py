"""Windows CoreAudio (pycaw/COM) volume read and update helpers."""

from __future__ import annotations

import logging
from typing import Any

LOG = logging.getLogger("pc-control-agent")


def _with_audio_endpoint(action: Any, *, op_label: str) -> dict[str, Any] | None:
    import pythoncom

    co_init = False
    endpoint = None
    try:
        try:
            pythoncom.CoInitialize()
            co_init = True
        except Exception as exc:
            LOG.debug("COM initialization skipped: %s", exc)
        from pycaw.pycaw import AudioUtilities

        endpoint = AudioUtilities.GetSpeakers().EndpointVolume
        result = action(endpoint)
        return result if isinstance(result, dict) else None
    except Exception as exc:
        LOG.debug("Failed to %s system volume: %s", op_label, exc)
        return None
    finally:
        endpoint = None
        if co_init:
            try:
                pythoncom.CoUninitialize()
            except Exception as exc:
                LOG.debug("COM uninitialization failed: %s", exc)


def get_system_volume() -> dict[str, Any] | None:
    """Read current master speaker volume percentage and mute flag."""
    return _with_audio_endpoint(
        lambda ep: {
            "percent": round(ep.GetMasterVolumeLevelScalar() * 100),
            "muted": bool(ep.GetMute()),
        },
        op_label="read",
    )


def set_system_volume(
    percent: int | None = None,
    mute: bool | None = None,
    toggle: bool = False,
) -> dict[str, Any] | None:
    """Update master speaker volume and/or mute flag and return resulting state."""
    def _apply(ep: Any) -> dict[str, Any]:
        if toggle:
            ep.SetMute(not bool(ep.GetMute()), None)
        elif mute is not None:
            ep.SetMute(bool(mute), None)
        if percent is not None:
            value = max(0, min(100, int(percent))) / 100.0
            ep.SetMasterVolumeLevelScalar(value, None)
        return {
            "percent": round(ep.GetMasterVolumeLevelScalar() * 100),
            "muted": bool(ep.GetMute()),
        }

    return _with_audio_endpoint(_apply, op_label="update")
