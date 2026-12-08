"""PCControlAgent core modules."""
from typing import Any, Callable, Optional

from .activity_db import ActivityDB, get_activity_db

AppEmojiManager: Any = None
extract_app_icon_png: Optional[Callable[..., Any]] = None
MediaManager: Any = None

try:
    from .activity_logger import ActivityTracker
except (ImportError, AttributeError, OSError):
    ActivityTracker = None  # type: ignore[assignment,misc]

try:
    from .antigravity_crypto import AntigravityCrypto, ProtobufHelper
except (ImportError, AttributeError, OSError):
    AntigravityCrypto = None  # type: ignore[assignment,misc]
    ProtobufHelper = None  # type: ignore[assignment,misc]

try:
    from .antigravity_process import (
        IDE_PROCESS_NAMES,
        is_ide_running,
        kill_ide,
        launch_ide,
    )
except (ImportError, AttributeError, OSError):
    IDE_PROCESS_NAMES = ()  # type: ignore[assignment]
    is_ide_running = None  # type: ignore[assignment]
    kill_ide = None  # type: ignore[assignment]
    launch_ide = None  # type: ignore[assignment]

try:
    from .antigravity_switcher import AntigravityAccountManager
except (ImportError, AttributeError, OSError):
    AntigravityAccountManager = None  # type: ignore[assignment,misc]

try:
    from .app_emoji_manager import AppEmojiManager
except (ImportError, AttributeError, OSError):
    pass

from .premium_checker import PremiumChecker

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
    "AntigravityAccountManager",
    "AntigravityCrypto",
    "AppEmojiManager",
    "MediaManager",
    "PremiumChecker",
    "ProtobufHelper",
    "extract_app_icon_png",
    "get_activity_db",
    "is_ide_running",
    "kill_ide",
    "launch_ide",
]

