"""Screen capture backend factory."""

from __future__ import annotations

import sys

from .base import (
    CapturedFrame,
    MonitorInfo,
    ScreenCaptureError,
    ScreenCapturePermissionError,
    ScreenCapturer,
)

__all__ = [
    "CapturedFrame",
    "MonitorInfo",
    "ScreenCaptureError",
    "ScreenCapturePermissionError",
    "ScreenCapturer",
    "create_capturer",
]


def create_capturer(
    *,
    show_cursor: bool = True,
    target_fps: int = 30,
    preferred_backend: str = "auto",
) -> ScreenCapturer:
    """Create the best native ScreenCapturer for the current operating system."""
    if sys.platform == "win32":
        from .windows import WindowsCapturer

        return WindowsCapturer(show_cursor=show_cursor, preferred_backend=preferred_backend)
    if sys.platform == "darwin":
        from .macos import MacOSCapturer

        return MacOSCapturer(show_cursor=show_cursor, target_fps=target_fps)

    # Linux/other fallback via mss if available
    from .windows import MssCapturer

    return MssCapturer(show_cursor=show_cursor)
