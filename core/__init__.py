"""PCControlAgent core modules."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .activity_db import ActivityDB, get_activity_db
from .premium_checker import PremiumChecker

AppEmojiManager: Any = None
extract_app_icon_png: Callable[..., Any] | None = None
MediaManager: Any = None

try:
    from .activity_logger import ActivityTracker
except (ImportError, AttributeError, OSError):
    ActivityTracker = None  # type: ignore[assignment,misc]

try:
    from .antigravity import (
        IDE_PROCESS_NAMES,
        AntigravityService,
        is_ide_running,
        kill_ide,
        launch_ide,
    )
except (ImportError, AttributeError, OSError):
    IDE_PROCESS_NAMES = ()
    AntigravityService = None  # type: ignore[assignment,misc]
    is_ide_running = None  # type: ignore[assignment]
    kill_ide = None  # type: ignore[assignment]
    launch_ide = None  # type: ignore[assignment]

try:
    from .app_emoji_manager import AppEmojiManager
except (ImportError, AttributeError, OSError):
    pass

try:
    from .icon_extractor import extract_app_icon_png
except (ImportError, AttributeError, OSError):
    extract_app_icon_png = None

try:
    from .media_manager import MediaManager
except (ImportError, AttributeError, OSError):
    MediaManager = None

__all__ = [
    "IDE_PROCESS_NAMES",
    "ActivityDB",
    "ActivityTracker",
    "AntigravityService",
    "AppEmojiManager",
    "MediaManager",
    "PremiumChecker",
    "extract_app_icon_png",
    "get_activity_db",
    "is_ide_running",
    "kill_ide",
    "launch_ide",
]
