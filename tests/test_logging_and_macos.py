"""Unit tests for screenpeek.logging_setup and macOS BGRA buffer extraction."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from screenpeek.capture.macos import _extract_frame_from_base_address
from screenpeek.logging_setup import open_log_file, setup_logging


class _FakeVarList:
    """Mimics PyObjC's objc.varlist exposing .as_buffer(n) rather than ctypes pointer."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def as_buffer(self, length: int) -> memoryview:
        return memoryview(self._data)[:length]


class TestLoggingAndMacOSBuffer(unittest.TestCase):
    def test_setup_logging_writes_debug_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "screenpeek.log"
            created = setup_logging(log_path=log_file)
            self.assertEqual(created, log_file)
            logging.getLogger("screenpeek.test").debug("hello-debug-line")
            for h in logging.getLogger().handlers:
                if getattr(h, "_screenpeek_file_handler", False):
                    h.flush()
            text = log_file.read_text(encoding="utf-8")
            self.assertIn("Logging initialized:", text)
            self.assertIn("hello-debug-line", text)

            # Remove temp handler cleanly so TemporaryDirectory can delete on Windows.
            root = logging.getLogger()
            for h in list(root.handlers):
                if getattr(h, "_screenpeek_file_handler", False):
                    root.removeHandler(h)
                    h.close()

    def test_open_log_file_cross_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "screenpeek.log"
            with mock.patch("screenpeek.logging_setup.os.startfile", create=True) as startfile_mock:
                res_win = open_log_file(log_file, platform_name="win32")
            self.assertTrue(res_win["ok"])
            self.assertTrue(log_file.exists())
            startfile_mock.assert_called_once_with(str(log_file))

            with mock.patch("screenpeek.logging_setup.subprocess.Popen") as popen_mock:
                res_mac = open_log_file(log_file, platform_name="darwin")
            self.assertTrue(res_mac["ok"])
            popen_mock.assert_called_once_with(["open", str(log_file)], close_fds=True)

    def test_extract_frame_handles_objc_varlist_and_row_padding(self) -> None:
        width, height = 4, 2
        bytes_per_row = width * 4 + 8  # simulate 8 bytes stride alignment padding
        raw = bytearray(bytes_per_row * height)
        # Pixel (0, 0) = B=10, G=20, R=30, A=255
        raw[0:4] = bytes([10, 20, 30, 255])
        # Pixel (3, 1) = B=40, G=50, R=60, A=255
        off = bytes_per_row + 3 * 4
        raw[off : off + 4] = bytes([40, 50, 60, 255])

        fake_ptr = _FakeVarList(bytes(raw))
        extracted = _extract_frame_from_base_address(fake_ptr, width, height, bytes_per_row)
        self.assertIsNotNone(extracted)
        assert extracted is not None
        img, fmt = extracted
        self.assertEqual(fmt, "bgra")
        self.assertEqual(img.shape, (height, width, 4))
        self.assertTrue(img.flags["C_CONTIGUOUS"])
        self.assertTrue(np.array_equal(img[0, 0], np.array([10, 20, 30, 255], dtype=np.uint8)))
        self.assertTrue(np.array_equal(img[1, 3], np.array([40, 50, 60, 255], dtype=np.uint8)))

        self.assertIsNone(_extract_frame_from_base_address(None, width, height, bytes_per_row))
        self.assertIsNone(_extract_frame_from_base_address(0, width, height, bytes_per_row))


if __name__ == "__main__":
    unittest.main()
