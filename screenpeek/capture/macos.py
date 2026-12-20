"""Native macOS screen capture backend built on ScreenCaptureKit (PyObjC).

Uses SCShareableContent + SCStream + SCContentFilter exclusively — NO osascript
and NO deprecated CGWindowListCreateImage.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from typing import Any

from ..protocol import now_us
from ..permissions import check_screen_recording_permission
from .base import (
    CapturedFrame,
    MonitorInfo,
    ScreenCaptureError,
    ScreenCapturePermissionError,
    ScreenCapturer,
)

logger = logging.getLogger(__name__)

_SCK_AVAILABLE = False
_IMPORT_ERROR: Exception | None = None

if sys.platform == "darwin":
    try:
        import CoreMedia  # type: ignore[import-not-found]
        import dispatch  # type: ignore[import-not-found]
        import objc  # type: ignore[import-not-found]
        import Quartz  # type: ignore[import-not-found]
        from Foundation import NSDate, NSObject, NSRunLoop  # type: ignore[import-not-found]
        from ScreenCaptureKit import (  # type: ignore[import-not-found]
            SCContentFilter,
            SCShareableContent,
            SCStream,
            SCStreamConfiguration,
            SCStreamFrameInfoStatus,
            SCStreamOutputTypeScreen,
        )

        # In PyObjC, CoreVideo is bundled inside pyobjc-framework-Quartz (no standalone package).
        CoreVideo = Quartz if hasattr(Quartz, "CVPixelBufferLockBaseAddress") else Quartz.CoreVideo

        _SCK_AVAILABLE = True
    except Exception as exc:  # pragma: no cover - non-macOS hosts
        _IMPORT_ERROR = exc

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None  # type: ignore[assignment]

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _PILImage = None  # type: ignore[assignment]

# SCFrameStatusComplete == 0 in Apple's ScreenCaptureKit framework.
_SC_FRAME_STATUS_COMPLETE = 0
# kCVPixelBufferLock_ReadOnly == 1.
_CV_PIXEL_BUFFER_LOCK_READ_ONLY = 1


def _is_permission_error(error: Any) -> bool:
    if error is None:
        return False
    code = None
    domain = ""
    try:
        code = int(error.code())
        domain = str(error.domain())
    except Exception:
        pass
    msg = str(error).lower()
    # SCStreamErrorUserDeclined == -3801 in com.apple.ScreenCaptureKit.SCStreamErrorDomain
    if code == -3801 or ("screencapturekit" in domain.lower() and code in (-3801, -3802)):
        return True
    return any(hint in msg for hint in ("declined", "permission", "tcc", "not authorized", "denied"))


def _permission_help_message(detail: str = "") -> str:
    suffix = f" ({detail})" if detail else ""
    return (
        "Нужна запись экрана в macOS"
        f"{suffix}. Откройте баннер разрешения в ScreenPeak, чтобы сбросить старую запись и запросить доступ заново."
    )


def _check_macos_screen_recording_permission() -> bool | None:
    """Best-effort non-capturing preflight check via CGPreflightScreenCaptureAccess."""
    return check_screen_recording_permission()


def _wait_for_event(done: threading.Event, timeout: float = 5.0) -> bool:
    """Wait for an Objective-C completion block safely from main or worker thread."""
    if threading.current_thread() is not threading.main_thread() or not _SCK_AVAILABLE:
        return done.wait(timeout=timeout)
    import time

    deadline = time.monotonic() + timeout
    run_loop = NSRunLoop.currentRunLoop()
    while not done.is_set() and time.monotonic() < deadline:
        run_loop.runMode_beforeDate_("NSDefaultRunLoopMode", NSDate.dateWithTimeIntervalSinceNow_(0.05))
    return done.is_set()


def _extract_frame_from_base_address(
    base_address: Any,
    width: int,
    height: int,
    bytes_per_row: int,
) -> tuple[Any, str] | None:
    """Copy BGRA pixels from a PyObjC CVPixelBuffer base address safely.

    In PyObjC, ``CVPixelBufferGetBaseAddress`` returns an ``objc.varlist``,
    NOT a raw ctypes pointer. Using ``.as_buffer(total_bytes)`` avoids
    ``TypeError: cast() argument 1 must be a pointer type, not objc.varlist``.
    """
    if width <= 0 or height <= 0 or bytes_per_row <= 0 or base_address is None:
        return None
    total_bytes = bytes_per_row * height

    raw_buf: Any
    if hasattr(base_address, "as_buffer"):
        raw_buf = base_address.as_buffer(total_bytes)
    elif isinstance(base_address, (bytes, bytearray, memoryview)):
        raw_buf = base_address
    elif isinstance(base_address, int):
        if base_address == 0:
            return None
        raw_buf = ctypes.string_at(base_address, total_bytes)
    else:
        buf_type = ctypes.c_uint8 * total_bytes
        raw_buf = ctypes.cast(base_address, ctypes.POINTER(buf_type)).contents

    if _np is not None:
        arr = _np.frombuffer(raw_buf, dtype=_np.uint8, count=total_bytes)
        rows = arr.reshape((height, bytes_per_row))
        image = _np.ascontiguousarray(rows[:, : width * 4].reshape((height, width, 4)))
        return image, "bgra"

    if _PILImage is not None:
        raw_bytes = bytes(raw_buf)
        image = _PILImage.frombytes(
            "RGB", (width, height), raw_bytes, "raw", "BGRX", bytes_per_row, 1
        ).copy()
        return image, "rgb"

    return None


if _SCK_AVAILABLE:
    _sc_protocols: list[Any] = []
    for _proto_name in ("SCStreamOutput", "SCStreamDelegate"):
        try:
            _proto = objc.protocolNamed(_proto_name)
            if _proto is not None:
                _sc_protocols.append(_proto)
        except Exception:
            pass

    class _StreamOutputDelegate(NSObject, protocols=_sc_protocols):  # type: ignore[misc]
        """Objective-C SCStreamOutput + SCStreamDelegate keeping only the newest BGRA frame."""

        def initWithOwner_(self, owner: Any) -> Any:
            self = objc.super(_StreamOutputDelegate, self).init()
            if self is None:
                return None
            self._owner = owner
            return self

        def stream_didOutputSampleBuffer_ofType_(self, stream: Any, sample_buffer: Any, output_type: int) -> None:
            del stream
            if int(output_type) != int(SCStreamOutputTypeScreen):
                return
            try:
                self._owner._handle_sample_buffer(sample_buffer)
            except Exception as exc:  # Never raise Python exceptions into GCD callbacks
                logger.exception("Error processing ScreenCaptureKit sample buffer: %s", exc)

        def stream_didStopWithError_(self, stream: Any, error: Any) -> None:
            del stream
            if error is not None:
                logger.warning("ScreenCaptureKit stream stopped with error: %s", error)
                self._owner._handle_stream_stopped(error)

    try:
        objc.registerMetaDataForSelector(
            b"_StreamOutputDelegate",
            b"stream:didOutputSampleBuffer:ofType:",
            {
                "arguments": {
                    2: {"type": b"@"},
                    3: {"type": b"@"},
                    4: {"type": objc._C_NSInteger},
                }
            },
        )
    except Exception:
        logger.debug("Could not register SCStreamOutput selector metadata", exc_info=True)


class MacOSCapturer(ScreenCapturer):
    """On-demand macOS screen capturer using ScreenCaptureKit's SCStream."""

    def __init__(self, *, show_cursor: bool = True, target_fps: int = 30) -> None:
        if sys.platform != "darwin":
            raise ScreenCaptureError("MacOSCapturer is only supported on macOS")
        if not _SCK_AVAILABLE:
            raise ScreenCaptureError(
                "pyobjc-framework-ScreenCaptureKit is not available. "
                "Install macOS dependencies from requirements.txt. "
                f"Import error: {_IMPORT_ERROR}"
            )
        if _np is None and _PILImage is None:
            raise ScreenCaptureError("numpy or Pillow is required for macOS frame extraction")

        self._show_cursor = show_cursor
        self._target_fps = max(1, min(60, int(target_fps)))
        self._lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._latest_frame: CapturedFrame | None = None
        self._latest_seq = 0
        self._consumed_seq = 0
        self._stream_error: Exception | None = None
        self._sample_callbacks = 0
        self._frames_received = 0
        self._skipped_status_counts: dict[int, int] = {}
        self._last_diag_log = 0.0

        # Strong references are mandatory in PyObjC so GCD/SCK doesn't lose callbacks.
        self._stream: Any = None
        self._delegate: Any = None
        self._sample_queue: Any = dispatch.dispatch_queue_create(b"com.screenpeek.sck.samples", None)
        self._active_display_id: int | None = None
        self._active_monitor_idx: int = 0
        self._displays_cache: list[tuple[Any, MonitorInfo]] = []

    @property
    def backend_name(self) -> str:
        return "screencapturekit"

    def set_target_fps(self, fps: int) -> None:
        new_fps = max(1, min(60, int(fps)))
        with self._lock:
            if new_fps == self._target_fps:
                return
            self._target_fps = new_fps
            stream = self._stream
            if stream is not None and self._displays_cache:
                try:
                    idx = max(0, min(self._active_monitor_idx, len(self._displays_cache) - 1))
                    display, _ = self._displays_cache[idx]
                    cfg = self._build_stream_config(display)
                    stream.updateConfiguration_completionHandler_(cfg, lambda _err: None)
                except Exception as exc:
                    logger.debug("Failed to update SCStream FPS live: %s", exc)

    def _fetch_displays(self) -> list[tuple[Any, MonitorInfo]]:
        preflight = _check_macos_screen_recording_permission()
        if preflight is False:
            raise ScreenCapturePermissionError(_permission_help_message("access not granted"))

        done = threading.Event()
        holder: dict[str, Any] = {"content": None, "error": None}

        def _handler(content: Any, error: Any) -> None:
            holder["content"] = content
            holder["error"] = error
            done.set()

        SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            False, True, _handler
        )
        if not _wait_for_event(done, timeout=5.0):
            raise ScreenCaptureError("Timed out querying SCShareableContent")

        error = holder["error"]
        if error is not None:
            if _is_permission_error(error):
                raise ScreenCapturePermissionError(_permission_help_message(str(error)))
            raise ScreenCaptureError(f"SCShareableContent failed: {error}")

        content = holder["content"]
        if content is None:
            raise ScreenCaptureError("SCShareableContent returned nil")

        displays_out: list[tuple[Any, MonitorInfo]] = []
        raw_displays = list(content.displays() or [])
        logger.info("SCShareableContent returned %d display(s)", len(raw_displays))
        for idx, disp in enumerate(raw_displays):
            disp_id = int(disp.displayID())
            width = int(disp.width())
            height = int(disp.height())
            frame = disp.frame()
            left = int(frame.origin.x) if frame is not None else 0
            top = int(frame.origin.y) if frame is not None else 0
            is_primary = (left == 0 and top == 0) or idx == 0
            logger.info("  display[%d]: id=%d %dx%d origin=(%d,%d)", idx, disp_id, width, height, left, top)
            info = MonitorInfo(
                index=idx,
                name=f"Display {idx + 1} ({width}×{height})" + (" [Primary]" if is_primary else ""),
                width=width,
                height=height,
                left=left,
                top=top,
                is_primary=is_primary,
                scale_factor=1.0,
                native_id=disp_id,
            )
            displays_out.append((disp, info))
        return displays_out

    def _build_stream_config(self, display: Any) -> Any:
        cfg = SCStreamConfiguration.alloc().init()
        cfg.setWidth_(max(1, int(display.width())))
        cfg.setHeight_(max(1, int(display.height())))
        cfg.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, self._target_fps))
        cfg.setPixelFormat_(CoreVideo.kCVPixelFormatType_32BGRA)
        cfg.setShowsCursor_(bool(self._show_cursor))
        cfg.setQueueDepth_(3)
        return cfg

    def _handle_stream_stopped(self, error: Any) -> None:
        with self._frame_lock:
            if _is_permission_error(error):
                self._stream_error = ScreenCapturePermissionError(_permission_help_message(str(error)))
            else:
                self._stream_error = ScreenCaptureError(f"SCStream stopped: {error}")

    def _handle_sample_buffer(self, sample_buffer: Any) -> None:
        import time

        self._sample_callbacks += 1
        # Ignore idle, blank, suspended, started, or stopped notifications.
        attachments = CoreMedia.CMSampleBufferGetSampleAttachmentsArray(sample_buffer, False)
        status_val: int | None = None
        if attachments and len(attachments) > 0:
            raw_status = attachments[0].get(SCStreamFrameInfoStatus)
            if raw_status is not None:
                status_val = int(raw_status)
                if status_val != _SC_FRAME_STATUS_COMPLETE:
                    self._skipped_status_counts[status_val] = self._skipped_status_counts.get(status_val, 0) + 1
                    now_m = time.monotonic()
                    if self._frames_received == 0 and now_m - self._last_diag_log >= 2.0:
                        self._last_diag_log = now_m
                        logger.debug(
                            "SCK awaiting first complete frame (callbacks=%d, skipped_status=%s)",
                            self._sample_callbacks,
                            self._skipped_status_counts,
                        )
                    return

        pixel_buffer = CoreMedia.CMSampleBufferGetImageBuffer(sample_buffer)
        if pixel_buffer is None:
            if self._frames_received == 0:
                logger.warning("SCK sample buffer had nil CVPixelBuffer (status=%s)", status_val)
            return

        lock_rc = CoreVideo.CVPixelBufferLockBaseAddress(pixel_buffer, _CV_PIXEL_BUFFER_LOCK_READ_ONLY)
        if lock_rc != 0:
            logger.warning("CVPixelBufferLockBaseAddress failed with rc=%s", lock_rc)
            return

        try:
            width = int(CoreVideo.CVPixelBufferGetWidth(pixel_buffer))
            height = int(CoreVideo.CVPixelBufferGetHeight(pixel_buffer))
            bytes_per_row = int(CoreVideo.CVPixelBufferGetBytesPerRow(pixel_buffer))
            base_address = CoreVideo.CVPixelBufferGetBaseAddress(pixel_buffer)
            extracted = _extract_frame_from_base_address(base_address, width, height, bytes_per_row)
            if extracted is None:
                if self._frames_received == 0:
                    logger.warning(
                        "SCK frame extraction returned None (w=%d h=%d bpr=%d base_type=%s)",
                        width,
                        height,
                        bytes_per_row,
                        type(base_address).__name__,
                    )
                return
            image, pixel_format = extracted
        finally:
            CoreVideo.CVPixelBufferUnlockBaseAddress(pixel_buffer, _CV_PIXEL_BUFFER_LOCK_READ_ONLY)

        self._frames_received += 1
        if self._frames_received == 1:
            logger.info(
                "SCK first frame captured: %dx%d bpr=%d fmt=%s base_type=%s callbacks=%d",
                width,
                height,
                bytes_per_row,
                pixel_format,
                type(base_address).__name__,
                self._sample_callbacks,
            )

        with self._frame_lock:
            self._latest_seq += 1
            self._latest_frame = CapturedFrame(
                image=image,
                width=width,
                height=height,
                monitor_idx=self._active_monitor_idx,
                timestamp_us=now_us(),
                pixel_format=pixel_format,
            )

    def _stop_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        self._active_display_id = None
        if stream is None:
            return

        done = threading.Event()

        def _stopped(_err: Any) -> None:
            done.set()

        try:
            stream.stopCaptureWithCompletionHandler_(_stopped)
            _wait_for_event(done, timeout=2.0)
        except Exception as exc:
            logger.debug("Error stopping SCStream: %s", exc)
        self._delegate = None

    def _start_stream_locked(self, monitor_idx: int) -> None:
        if not self._displays_cache:
            self._displays_cache = self._fetch_displays()
        if not self._displays_cache:
            raise ScreenCaptureError("No displays reported by ScreenCaptureKit")

        idx = max(0, min(monitor_idx, len(self._displays_cache) - 1))
        display, info = self._displays_cache[idx]
        disp_id = int(info.native_id)

        if self._stream is not None and self._active_display_id == disp_id:
            return

        self._stop_stream_locked()
        self._sample_callbacks = 0
        self._frames_received = 0
        self._skipped_status_counts = {}
        self._last_diag_log = 0.0
        with self._frame_lock:
            self._latest_frame = None
            self._latest_seq = 0
            self._consumed_seq = 0
            self._stream_error = None
            self._active_monitor_idx = idx

        content_filter = SCContentFilter.alloc().initWithDisplay_excludingWindows_(display, [])
        cfg = self._build_stream_config(display)
        delegate = _StreamOutputDelegate.alloc().initWithOwner_(self)
        stream = SCStream.alloc().initWithFilter_configuration_delegate_(content_filter, cfg, delegate)

        ok, err = stream.addStreamOutput_type_sampleHandlerQueue_error_(
            delegate, SCStreamOutputTypeScreen, self._sample_queue, None
        )
        if not ok:
            if _is_permission_error(err):
                raise ScreenCapturePermissionError(_permission_help_message(str(err)))
            raise ScreenCaptureError(f"addStreamOutput failed: {err}")

        done = threading.Event()
        holder: dict[str, Any] = {"error": None}

        def _started(start_err: Any) -> None:
            holder["error"] = start_err
            done.set()

        stream.startCaptureWithCompletionHandler_(_started)
        if not _wait_for_event(done, timeout=5.0):
            raise ScreenCaptureError("Timed out starting ScreenCaptureKit SCStream")

        start_err = holder["error"]
        if start_err is not None:
            if _is_permission_error(start_err):
                raise ScreenCapturePermissionError(_permission_help_message(str(start_err)))
            raise ScreenCaptureError(f"SCStream startCapture failed: {start_err}")

        self._stream = stream
        self._delegate = delegate
        self._active_display_id = disp_id
        logger.info(
            "ScreenCaptureKit stream started for display %d (%dx%d @ %dfps)",
            idx,
            info.width,
            info.height,
            self._target_fps,
        )

    def list_monitors(self) -> list[MonitorInfo]:
        with self._lock:
            self._displays_cache = self._fetch_displays()
            return [info for _, info in self._displays_cache]

    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        with self._lock:
            self._start_stream_locked(monitor_idx)

        with self._frame_lock:
            if self._stream_error is not None:
                err = self._stream_error
                self._stream_error = None
                raise err
            if self._latest_frame is None or self._latest_seq == self._consumed_seq:
                return None
            self._consumed_seq = self._latest_seq
            return self._latest_frame

    def close(self) -> None:
        with self._lock:
            self._stop_stream_locked()
        self._sample_callbacks = 0
        self._frames_received = 0
        self._skipped_status_counts = {}
        self._last_diag_log = 0.0
        with self._frame_lock:
            self._latest_frame = None
            self._stream_error = None
