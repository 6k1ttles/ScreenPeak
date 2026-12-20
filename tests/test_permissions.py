"""Unit tests for screenpeek.permissions."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from screenpeek.permissions import (
    SCREEN_CAPTURE_SETTINGS_URL,
    PermissionWatcher,
    build_permission_state,
    check_screen_recording_permission,
    find_app_bundle,
    is_running_from_app_bundle,
    open_screen_recording_settings,
    reset_and_request_screen_recording,
)


class TestPermissions(unittest.TestCase):
    def test_app_bundle_detection_cross_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "ScreenPeek.app"
            exe = app_dir / "Contents" / "MacOS" / "ScreenPeek"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"bin")
            self.assertEqual(find_app_bundle(exe), app_dir.resolve())
            self.assertTrue(is_running_from_app_bundle(exe))

            dev_exe = Path(tmp) / "venv" / "bin" / "python"
            dev_exe.parent.mkdir(parents=True)
            dev_exe.write_bytes(b"py")
            self.assertIsNone(find_app_bundle(dev_exe))
            self.assertFalse(is_running_from_app_bundle(dev_exe))

    def test_check_permission_non_macos_and_macos_mock(self) -> None:
        self.assertTrue(check_screen_recording_permission(platform_name="win32"))

        fake_quartz = types.SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: False)
        with mock.patch.dict(sys.modules, {"Quartz": fake_quartz}):
            self.assertFalse(check_screen_recording_permission(platform_name="darwin"))

        fake_quartz_ok = types.SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: True)
        with mock.patch.dict(sys.modules, {"Quartz": fake_quartz_ok}):
            self.assertTrue(check_screen_recording_permission(platform_name="darwin"))

        state = build_permission_state(granted=False, platform_name="darwin")
        self.assertTrue(state["is_macos"])
        self.assertFalse(state["granted"])

    def test_reset_and_request_triggers_prompt_only_without_double_settings(self) -> None:
        req_mock = mock.Mock(return_value=False)
        fake_quartz = types.SimpleNamespace(CGRequestScreenCaptureAccess=req_mock)
        with mock.patch.dict(sys.modules, {"Quartz": fake_quartz}), mock.patch(
            "screenpeek.permissions.subprocess.run"
        ) as run_mock, mock.patch(
            "screenpeek.permissions.open_screen_recording_settings"
        ) as open_mock:
            res = reset_and_request_screen_recording("com.6k1ttles.screenpeek", platform_name="darwin")

        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "prompt")
        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args[0][0], ["tccutil", "reset", "ScreenCapture", "com.6k1ttles.screenpeek"])
        req_mock.assert_called_once()
        open_mock.assert_not_called()

    def test_reset_and_request_falls_back_to_settings_when_request_missing(self) -> None:
        fake_quartz = types.SimpleNamespace()
        with mock.patch.dict(sys.modules, {"Quartz": fake_quartz}), mock.patch(
            "screenpeek.permissions.subprocess.run"
        ), mock.patch("screenpeek.permissions.subprocess.Popen") as popen_mock:
            res = reset_and_request_screen_recording("com.6k1ttles.screenpeek", platform_name="darwin")

        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "settings")
        popen_mock.assert_called_once_with(["open", SCREEN_CAPTURE_SETTINGS_URL])

    def test_open_settings_macos_and_non_macos(self) -> None:
        self.assertFalse(open_screen_recording_settings(platform_name="win32")["ok"])
        with mock.patch("screenpeek.permissions.subprocess.Popen") as popen_mock:
            res = open_screen_recording_settings(platform_name="darwin")
        self.assertTrue(res["ok"])
        popen_mock.assert_called_once_with(["open", SCREEN_CAPTURE_SETTINGS_URL])

    def test_watcher_initial_checks_bounded_and_stops_when_granted(self) -> None:
        calls = 0
        states: list[dict[str, object]] = []
        done = threading.Event()

        def _checker() -> bool:
            nonlocal calls
            calls += 1
            return calls >= 2

        def _on_change(st: dict[str, object]) -> None:
            states.append(st)
            if st.get("granted"):
                done.set()

        watcher = PermissionWatcher(on_change=_on_change, checker=_checker, platform_name="darwin")
        watcher.start_initial_checks(attempts=3, interval_sec=0.05)
        self.assertTrue(done.wait(timeout=1.0))
        time.sleep(0.12)
        watcher.stop_polling()
        # Stopped as soon as attempt #2 returned True (did not run attempt #3).
        self.assertEqual(calls, 2)
        self.assertFalse(states[0]["granted"])
        self.assertTrue(states[-1]["granted"])

    def test_watcher_respects_max_attempts_when_denied(self) -> None:
        calls = 0

        def _checker() -> bool:
            nonlocal calls
            calls += 1
            return False

        watcher = PermissionWatcher(on_change=lambda _st: None, checker=_checker, platform_name="darwin")
        watcher.start_initial_checks(attempts=3, interval_sec=0.03)
        time.sleep(0.25)
        watcher.stop_polling()
        self.assertEqual(calls, 3)


if __name__ == "__main__":
    unittest.main()
