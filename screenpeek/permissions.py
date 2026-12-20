"""macOS Screen Recording (TCC) permission checks and bounded polling."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from . import __bundle_id__

logger = logging.getLogger(__name__)

SCREEN_CAPTURE_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
)
INITIAL_CHECK_INTERVAL_SEC = 1.5
INITIAL_CHECK_ATTEMPTS = 3  # immediate + 2 retries at 1.5s
ACTION_POLL_ATTEMPTS = 10
ACTION_POLL_INTERVAL_SEC = 2.0


def find_app_bundle(executable_path: str | Path | None = None) -> Path | None:
    """Return the enclosing ``.app`` bundle path if running from a macOS app bundle."""
    resolved = Path(executable_path or sys.executable).resolve()
    for candidate in (resolved, *resolved.parents):
        if candidate.suffix.lower() == ".app" and candidate.is_dir():
            return candidate
    return None


def is_running_from_app_bundle(executable_path: str | Path | None = None) -> bool:
    """Return True if the process executable lives inside a ``.app`` bundle."""
    return find_app_bundle(executable_path) is not None


def check_screen_recording_permission(*, platform_name: str | None = None) -> bool | None:
    """Check macOS Screen Recording access via ``CGPreflightScreenCaptureAccess``.

    Returns:
        - ``True`` on non-macOS platforms or when access is granted.
        - ``False`` on macOS when access is not granted.
        - ``None`` if Quartz/CGPreflightScreenCaptureAccess is unavailable.
    """
    plat = (platform_name or sys.platform).lower()
    if plat != "darwin":
        return True
    try:
        import Quartz  # type: ignore[import-not-found]

        preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
        if callable(preflight):
            return bool(preflight())
    except Exception:
        logger.debug("CGPreflightScreenCaptureAccess check failed", exc_info=True)
    return None


def open_screen_recording_settings(*, platform_name: str | None = None) -> dict[str, Any]:
    """Open macOS System Settings directly on Privacy & Security -> Screen Recording."""
    plat = (platform_name or sys.platform).lower()
    if plat != "darwin":
        return {"ok": False, "error": "Доступно только на macOS"}
    try:
        subprocess.Popen(["open", SCREEN_CAPTURE_SETTINGS_URL])
        return {"ok": True, "mode": "settings"}
    except Exception as exc:
        logger.exception("Failed to open macOS Screen Recording settings")
        return {"ok": False, "error": f"Не удалось открыть настройки: {exc}"}


def reset_and_request_screen_recording(
    bundle_id: str = __bundle_id__,
    *,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Reset stale TCC entry and trigger ONE native Screen Recording prompt.

    Never invokes both ``CGRequestScreenCaptureAccess()`` and ``open x-apple...``
    together so macOS does not display two prompts back to back.
    """
    plat = (platform_name or sys.platform).lower()
    if plat != "darwin":
        return {"ok": False, "error": "Доступно только на macOS"}

    try:
        subprocess.run(
            ["tccutil", "reset", "ScreenCapture", bundle_id],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except Exception:
        logger.warning("tccutil reset ScreenCapture failed for %s", bundle_id, exc_info=True)

    try:
        import Quartz  # type: ignore[import-not-found]

        request_fn = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
        if callable(request_fn):
            granted = bool(request_fn())
            return {"ok": True, "mode": "prompt", "granted": granted}
    except Exception:
        logger.warning("CGRequestScreenCaptureAccess unavailable; falling back to Settings", exc_info=True)

    return open_screen_recording_settings(platform_name=plat)


def build_permission_state(
    *,
    granted: bool | None = None,
    platform_name: str | None = None,
    executable_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build JSON-serializable permission status snapshot for the UI."""
    plat = (platform_name or sys.platform).lower()
    is_mac = plat == "darwin"
    if granted is None:
        raw = check_screen_recording_permission(platform_name=plat)
        is_granted = True if not is_mac else bool(raw) if raw is not None else True
    else:
        is_granted = bool(granted)
    return {
        "is_macos": is_mac,
        "granted": is_granted,
        "is_app_bundle": is_running_from_app_bundle(executable_path) if is_mac else False,
    }


class PermissionWatcher:
    """Bounded, non-infinite macOS Screen Recording permission checker."""

    def __init__(
        self,
        *,
        on_change: Callable[[dict[str, Any]], None],
        checker: Callable[[], bool | None] | None = None,
        platform_name: str | None = None,
    ) -> None:
        self._on_change = on_change
        self._checker = checker or (lambda: check_screen_recording_permission(platform_name=platform_name))
        self._platform = (platform_name or sys.platform).lower()
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_state: dict[str, Any] = build_permission_state(
            granted=True if self._platform != "darwin" else None,
            platform_name=self._platform,
        )

    @property
    def current_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_state)

    def _emit_if_changed(self, state: dict[str, Any], *, force: bool = False) -> None:
        changed = False
        with self._lock:
            if force or state != self._last_state:
                self._last_state = state
                changed = True
        if changed:
            try:
                self._on_change(dict(state))
            except Exception:
                logger.exception("Permission state callback failed")

    def check_once(self, *, force_emit: bool = False) -> dict[str, Any]:
        """Perform a single permission check immediately."""
        if self._platform != "darwin":
            state = build_permission_state(granted=True, platform_name=self._platform)
            self._emit_if_changed(state, force=force_emit)
            return state
        raw = self._checker()
        state = build_permission_state(
            granted=bool(raw) if raw is not None else True,
            platform_name=self._platform,
        )
        self._emit_if_changed(state, force=force_emit)
        return state

    def _start_bounded_loop(self, attempts: int, interval_sec: float, *, name: str) -> None:
        if self._platform != "darwin":
            return
        self.stop_polling()
        stop_evt = threading.Event()
        with self._lock:
            self._stop_evt = stop_evt

        def _runner() -> None:
            for idx in range(max(1, attempts)):
                if stop_evt.is_set():
                    return
                state = self.check_once(force_emit=(idx == 0))
                if state["granted"]:
                    return
                if idx + 1 < attempts and stop_evt.wait(timeout=interval_sec):
                    return

        thread = threading.Thread(target=_runner, name=name, daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()

    def start_initial_checks(
        self,
        *,
        attempts: int = INITIAL_CHECK_ATTEMPTS,
        interval_sec: float = INITIAL_CHECK_INTERVAL_SEC,
    ) -> None:
        """Check immediately on launch, then 2 more times spaced 1.5 s apart."""
        self._start_bounded_loop(attempts, interval_sec, name="screenpeak-perm-init")

    def start_action_polling(
        self,
        *,
        attempts: int = ACTION_POLL_ATTEMPTS,
        interval_sec: float = ACTION_POLL_INTERVAL_SEC,
    ) -> None:
        """Poll up to 10 times every 2 s after user triggers permission settings/prompt."""
        self._start_bounded_loop(attempts, interval_sec, name="screenpeak-perm-poll")

    def stop_polling(self) -> None:
        """Cancel any active bounded check immediately (e.g. window closed/hidden)."""
        with self._lock:
            self._stop_evt.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.3)
