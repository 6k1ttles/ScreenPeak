"""Abstract screen capture interface and shared data structures."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Any


class ScreenCaptureError(RuntimeError):
    """Generic screen capture error."""


class ScreenCapturePermissionError(ScreenCaptureError):
    """Raised when OS screen recording permission is missing or denied."""


@dataclass(frozen=True)
class MonitorInfo:
    """Normalized metadata describing a capturable display."""

    index: int
    name: str
    width: int
    height: int
    left: int = 0
    top: int = 0
    is_primary: bool = False
    scale_factor: float = 1.0
    native_id: int | str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CapturedFrame:
    """Raw RGB frame returned by a ScreenCapturer implementation.

    ``image`` is either a contiguous ``numpy.ndarray`` of shape ``(H, W, 3)``
    with dtype ``uint8`` (RGB order) or a ``PIL.Image.Image`` in ``"RGB"`` mode.
    """

    image: Any
    width: int
    height: int
    monitor_idx: int
    timestamp_us: int
    pixel_format: str = "rgb"


class ScreenCapturer(ABC):
    """Platform-independent screen capturer interface."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Human-readable backend identifier (e.g. 'dxcam', 'mss', 'screencapturekit')."""

    @abstractmethod
    def list_monitors(self) -> list[MonitorInfo]:
        """Return currently attached monitors ordered by index."""

    @abstractmethod
    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        """Grab the latest frame for ``monitor_idx``.

        Returns ``None`` if no new frame is available since the previous call
        (allowing callers to skip re-encoding static screens).
        """

    def set_target_fps(self, fps: int) -> None:
        """Optional hint allowing streaming backends (e.g. ScreenCaptureKit) to pace capture."""
        del fps

    @abstractmethod
    def close(self) -> None:
        """Release all OS capture resources immediately."""

    def __enter__(self) -> "ScreenCapturer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
