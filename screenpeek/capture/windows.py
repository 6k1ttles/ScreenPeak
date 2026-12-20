"""Windows screen capture backend: dxcam (Desktop Duplication) with mss fallback."""

from __future__ import annotations

import logging
import threading
from typing import Any

from ..protocol import now_us
from .base import CapturedFrame, MonitorInfo, ScreenCaptureError, ScreenCapturer

logger = logging.getLogger(__name__)

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None  # type: ignore[assignment]

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _PILImage = None  # type: ignore[assignment]

try:
    import dxcam as _dxcam  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _dxcam = None  # type: ignore[assignment]

try:
    import mss as _mss  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _mss = None  # type: ignore[assignment]


class MssCapturer(ScreenCapturer):
    """Cross-platform fallback capturer built on ``mss`` (GDI on Windows)."""

    def __init__(self, *, show_cursor: bool = True) -> None:
        if _mss is None:
            raise ScreenCaptureError("mss is not installed; install it with `pip install mss`")
        self._show_cursor = show_cursor
        self._local = threading.local()
        self._instances: list[Any] = []
        self._lock = threading.Lock()
        self._monitors_cache: list[MonitorInfo] | None = None

    @property
    def backend_name(self) -> str:
        return "mss"

    def _get_sct(self) -> Any:
        sct = getattr(self._local, "sct", None)
        if sct is None:
            sct = _mss.mss()
            self._local.sct = sct
            with self._lock:
                self._instances.append(sct)
        return sct

    def list_monitors(self) -> list[MonitorInfo]:
        sct = self._get_sct()
        monitors: list[MonitorInfo] = []
        # sct.monitors[0] is the virtual bounding box covering all screens.
        raw_monitors = list(sct.monitors[1:])
        for idx, mon in enumerate(raw_monitors):
            left = int(mon.get("left", 0))
            top = int(mon.get("top", 0))
            width = int(mon.get("width", 0))
            height = int(mon.get("height", 0))
            is_primary = left == 0 and top == 0
            monitors.append(
                MonitorInfo(
                    index=idx,
                    name=f"Display {idx + 1} ({width}×{height})" + (" [Primary]" if is_primary else ""),
                    width=width,
                    height=height,
                    left=left,
                    top=top,
                    is_primary=is_primary,
                    native_id=f"mss-{idx}",
                )
            )
        self._monitors_cache = monitors
        return monitors

    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        sct = self._get_sct()
        raw_monitors = sct.monitors[1:]
        if not raw_monitors:
            raise ScreenCaptureError("No monitors detected by mss")
        idx = max(0, min(monitor_idx, len(raw_monitors) - 1))
        region = raw_monitors[idx]
        shot = sct.grab(region)
        width = int(shot.width)
        height = int(shot.height)

        if _np is not None:
            # mss raw buffer is BGRA; keep BGRA contiguous with zero channel-swap copy.
            arr = _np.frombuffer(shot.bgra, dtype=_np.uint8).reshape((height, width, 4))
            bgra = _np.ascontiguousarray(arr)
            return CapturedFrame(
                image=bgra,
                width=width,
                height=height,
                monitor_idx=idx,
                timestamp_us=now_us(),
                pixel_format="bgra",
            )
        elif _PILImage is not None:
            image = _PILImage.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        else:
            raise ScreenCaptureError("Neither numpy nor Pillow is available for frame conversion")

        return CapturedFrame(
            image=image,
            width=width,
            height=height,
            monitor_idx=idx,
            timestamp_us=now_us(),
            pixel_format="rgb",
        )

    def close(self) -> None:
        with self._lock:
            instances = list(self._instances)
            self._instances.clear()
        for sct in instances:
            try:
                sct.close()
            except Exception:
                pass
        if hasattr(self._local, "sct"):
            self._local.sct = None


class WindowsCapturer(ScreenCapturer):
    """Windows capturer preferring DXGI Desktop Duplication (dxcam) with mss fallback."""

    def __init__(self, *, show_cursor: bool = True, preferred_backend: str = "auto") -> None:
        self._show_cursor = show_cursor
        self._preferred_backend = preferred_backend.lower()
        self._use_dxcam = self._preferred_backend != "mss" and _dxcam is not None and _np is not None
        self._camera: Any = None
        self._camera_output: tuple[int, int] | None = None
        self._outputs: list[tuple[int, int, MonitorInfo]] = []
        self._fallback: MssCapturer | None = None
        self._lock = threading.Lock()
        self._dxcam_failures = 0

        if self._use_dxcam:
            try:
                self._outputs = self._discover_dxcam_outputs()
                if not self._outputs:
                    raise ScreenCaptureError("dxcam reported no display outputs")
                logger.info("Windows capture initialized with dxcam (%d output(s))", len(self._outputs))
            except Exception as exc:
                logger.warning("dxcam unavailable (%s); falling back to mss", exc)
                self._use_dxcam = False

        if not self._use_dxcam:
            self._fallback = MssCapturer(show_cursor=show_cursor)
            logger.info("Windows capture initialized with mss fallback")

    @property
    def backend_name(self) -> str:
        if self._use_dxcam:
            return "dxcam"
        return self._fallback.backend_name if self._fallback else "none"

    def _discover_dxcam_outputs(self) -> list[tuple[int, int, MonitorInfo]]:
        """Enumerate DXGI adapters/outputs and build normalized MonitorInfo entries."""
        outputs: list[tuple[int, int, MonitorInfo]] = []

        # Parse dxcam factory outputs directly when accessible for accurate multi-GPU indexing.
        factory = getattr(_dxcam, "__factory", None)
        if factory is not None and hasattr(factory, "outputs"):
            flat_idx = 0
            for dev_idx, dev_outputs in enumerate(factory.outputs):
                for out_idx, out in enumerate(dev_outputs):
                    desc = getattr(out, "desc", None)
                    width = int(getattr(out, "width", 0) or 0)
                    height = int(getattr(out, "height", 0) or 0)
                    left = 0
                    top = 0
                    name = f"Display {flat_idx + 1}"
                    if desc is not None and hasattr(desc, "DesktopCoordinates"):
                        rect = desc.DesktopCoordinates
                        left = int(rect.left)
                        top = int(rect.top)
                        width = width or int(rect.right - rect.left)
                        height = height or int(rect.bottom - rect.top)
                    if desc is not None and hasattr(desc, "DeviceName"):
                        raw_name = str(desc.DeviceName).strip("\x00 ")
                        if raw_name:
                            name = f"{raw_name} ({width}×{height})"
                    is_primary = (left == 0 and top == 0) or (flat_idx == 0 and not outputs)
                    if "(" not in name and width and height:
                        name = f"{name} ({width}×{height})"
                    outputs.append(
                        (
                            dev_idx,
                            out_idx,
                            MonitorInfo(
                                index=flat_idx,
                                name=name + (" [Primary]" if is_primary else ""),
                                width=width,
                                height=height,
                                left=left,
                                top=top,
                                is_primary=is_primary,
                                native_id=f"dxgi-{dev_idx}-{out_idx}",
                            ),
                        )
                    )
                    flat_idx += 1

        if not outputs:
            # Fallback enumeration using mss geometry or dxcam.output_info().
            mss_monitors: list[MonitorInfo] = []
            if _mss is not None:
                try:
                    with _mss.mss() as sct:
                        for idx, mon in enumerate(sct.monitors[1:]):
                            left = int(mon.get("left", 0))
                            top = int(mon.get("top", 0))
                            width = int(mon.get("width", 0))
                            height = int(mon.get("height", 0))
                            mss_monitors.append(
                                MonitorInfo(
                                    index=idx,
                                    name=f"Display {idx + 1}",
                                    width=width,
                                    height=height,
                                    left=left,
                                    top=top,
                                    is_primary=(left == 0 and top == 0),
                                )
                            )
                except Exception:
                    mss_monitors = []

            count = len(mss_monitors)
            if count == 0:
                info_text = str(_dxcam.output_info() or "")
                count = max(1, info_text.count("Output["))
            for idx in range(count):
                if idx < len(mss_monitors):
                    m = mss_monitors[idx]
                    info = MonitorInfo(
                        index=idx,
                        name=f"Display {idx + 1} ({m.width}×{m.height})"
                        + (" [Primary]" if m.is_primary else ""),
                        width=m.width,
                        height=m.height,
                        left=m.left,
                        top=m.top,
                        is_primary=m.is_primary,
                        native_id=f"dxgi-0-{idx}",
                    )
                else:
                    info = MonitorInfo(
                        index=idx,
                        name=f"Display {idx + 1}",
                        width=0,
                        height=0,
                        is_primary=(idx == 0),
                        native_id=f"dxgi-0-{idx}",
                    )
                outputs.append((0, idx, info))

        return outputs

    def _release_camera_locked(self) -> None:
        if self._camera is not None:
            cam = self._camera
            self._camera = None
            self._camera_output = None
            try:
                if hasattr(cam, "stop"):
                    cam.stop()
            except Exception:
                pass
            try:
                if hasattr(cam, "release"):
                    cam.release()
            except Exception:
                pass
            del cam

    def _ensure_camera_locked(self, dev_idx: int, out_idx: int) -> Any:
        target = (dev_idx, out_idx)
        if self._camera is not None and self._camera_output == target:
            return self._camera
        self._release_camera_locked()
        # Request BGRA directly so dxcam never imports cv2 or runs color conversion.
        camera = _dxcam.create(
            device_idx=dev_idx,
            output_idx=out_idx,
            output_color="BGRA",
        )
        if camera is None:
            raise ScreenCaptureError(f"dxcam.create failed for device={dev_idx}, output={out_idx}")
        self._camera = camera
        self._camera_output = target
        return camera

    def _activate_fallback(self, reason: Exception) -> None:
        logger.warning("Switching Windows capture backend from dxcam to mss: %s", reason)
        self._release_camera_locked()
        self._use_dxcam = False
        if self._fallback is None:
            self._fallback = MssCapturer(show_cursor=self._show_cursor)

    def list_monitors(self) -> list[MonitorInfo]:
        with self._lock:
            if self._use_dxcam:
                try:
                    self._outputs = self._discover_dxcam_outputs()
                    return [item[2] for item in self._outputs]
                except Exception as exc:
                    self._activate_fallback(exc)
            assert self._fallback is not None
            return self._fallback.list_monitors()

    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        with self._lock:
            if self._use_dxcam:
                if not self._outputs:
                    self._outputs = self._discover_dxcam_outputs()
                idx = max(0, min(monitor_idx, len(self._outputs) - 1))
                dev_idx, out_idx, mon = self._outputs[idx]
                try:
                    camera = self._ensure_camera_locked(dev_idx, out_idx)
                    frame = camera.grab()
                    self._dxcam_failures = 0
                except Exception as exc:
                    self._dxcam_failures += 1
                    logger.warning("dxcam grab error (%d): %s", self._dxcam_failures, exc)
                    self._release_camera_locked()
                    if self._dxcam_failures >= 3:
                        self._activate_fallback(exc)
                        assert self._fallback is not None
                        return self._fallback.grab_frame(monitor_idx)
                    return None

                if frame is None:
                    # Desktop Duplication signals unchanged screen by returning None.
                    return None

                height, width = int(frame.shape[0]), int(frame.shape[1])
                if mon.width == 0 or mon.height == 0:
                    self._outputs[idx] = (
                        dev_idx,
                        out_idx,
                        MonitorInfo(
                            index=mon.index,
                            name=f"Display {idx + 1} ({width}×{height})"
                            + (" [Primary]" if mon.is_primary else ""),
                            width=width,
                            height=height,
                            left=mon.left,
                            top=mon.top,
                            is_primary=mon.is_primary,
                            native_id=mon.native_id,
                        ),
                    )
                return CapturedFrame(
                    image=frame,
                    width=width,
                    height=height,
                    monitor_idx=idx,
                    timestamp_us=now_us(),
                    pixel_format="bgra",
                )

            assert self._fallback is not None
            return self._fallback.grab_frame(monitor_idx)

    def close(self) -> None:
        with self._lock:
            self._release_camera_locked()
            if self._fallback is not None:
                self._fallback.close()
