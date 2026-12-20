"""Unit tests for screenpeek.config."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from screenpeek.config import (
    DEFAULT_PORT,
    ScreenPeekConfig,
    default_hotkey,
    format_hotkey_display,
    generate_shared_secret,
    load_config,
    normalize_hotkey_for_pynput,
    save_config,
)


class TestConfig(unittest.TestCase):
    def test_default_hotkey_by_platform(self) -> None:
        self.assertEqual(default_hotkey("win32"), "Ctrl+Alt+P")
        self.assertEqual(default_hotkey("darwin"), "Cmd+Option+P")
        self.assertEqual(default_hotkey("linux"), "Ctrl+Alt+P")

    def test_hotkey_normalization(self) -> None:
        self.assertEqual(normalize_hotkey_for_pynput("Ctrl+Alt+P"), "<ctrl>+<alt>+p")
        self.assertEqual(normalize_hotkey_for_pynput("Cmd+Option+P"), "<cmd>+<alt>+p")
        self.assertEqual(normalize_hotkey_for_pynput("<ctrl>+<shift>+F9"), "<ctrl>+<shift>+<f9>")
        self.assertEqual(normalize_hotkey_for_pynput("Command+Opt+Space"), "<cmd>+<alt>+<space>")

        with self.assertRaises(ValueError):
            normalize_hotkey_for_pynput("")
        with self.assertRaises(ValueError):
            normalize_hotkey_for_pynput("Ctrl+UnknownKey")

    def test_hotkey_display_formatting(self) -> None:
        self.assertEqual(format_hotkey_display("<ctrl>+<alt>+p", "win32"), "Ctrl+Alt+P")
        self.assertEqual(format_hotkey_display("<cmd>+<alt>+p", "darwin"), "Cmd+Option+P")

    def test_validation_and_clamping(self) -> None:
        secret = generate_shared_secret()
        cfg = ScreenPeekConfig(
            shared_secret=secret,
            port=80,
            target_fps=240,
            jpeg_quality=5,
            scale=2.5,
            selected_monitor=-3,
            viewer_opacity=0.01,
            window_corner_radius=99,
        )
        self.assertEqual(cfg.port, 1024)
        self.assertEqual(cfg.target_fps, 60)
        self.assertEqual(cfg.jpeg_quality, 20)
        self.assertEqual(cfg.scale, 1.0)
        self.assertEqual(cfg.selected_monitor, 0)
        self.assertEqual(cfg.viewer_opacity, 0.3)
        self.assertEqual(cfg.window_corner_radius, 32)

    def test_short_secret_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ScreenPeekConfig(shared_secret="too-short")

    def test_apply_patch_rolls_back_on_error(self) -> None:
        cfg = ScreenPeekConfig(shared_secret=generate_shared_secret(), target_fps=25)
        with self.assertRaises(ValueError):
            cfg.apply_patch({"target_fps": 45, "hotkey": "BadKeyName"})
        self.assertEqual(cfg.target_fps, 25)

    def test_save_and_load_roundtrip_and_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "nested" / "config.json"
            created = load_config(cfg_path, create_if_missing=True)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(created.port, DEFAULT_PORT)

            created.device_name = "Studio-Mac"
            created.target_fps = 45
            created.jpeg_quality = 88
            created.scale = 0.75
            created.selected_monitor = 1
            created.hud_pinned = False
            save_config(created, cfg_path)

            # Inject unknown future key to verify forward-compatibility.
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["future_webrtc_relay"] = "stun:example.local"
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")

            reloaded = load_config(cfg_path, create_if_missing=False)
            self.assertEqual(reloaded.device_name, "Studio-Mac")
            self.assertEqual(reloaded.shared_secret, created.shared_secret)
            self.assertEqual(reloaded.target_fps, 45)
            self.assertEqual(reloaded.jpeg_quality, 88)
            self.assertEqual(reloaded.scale, 0.75)
            self.assertEqual(reloaded.selected_monitor, 1)
            self.assertFalse(reloaded.hud_pinned)

    def test_redact_secret(self) -> None:
        cfg = ScreenPeekConfig(shared_secret=generate_shared_secret())
        data = cfg.to_dict(redact_secret=True)
        self.assertEqual(data["shared_secret"], "***")


if __name__ == "__main__":
    unittest.main()
