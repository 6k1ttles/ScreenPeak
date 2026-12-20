"""Frame encoding and fast static-frame change detection.

Designed behind a clean FrameEncoder ABC so JPEG can later be swapped for
WebP, H.264, AV1, or QOI without changing the server or capture modules.
"""

from __future__ import annotations

import hashlib
import io
import logging
from abc import ABC, abstractmethod
from typing import Any

from .capture.base import CapturedFrame
from .protocol import CodecType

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
    import simplejpeg as _simplejpeg  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _simplejpeg = None  # type: ignore[assignment]


class FrameEncoder(ABC):
    """Abstract video/image frame encoder."""

    @property
    @abstractmethod
    def codec_type(self) -> CodecType:
        """Protocol codec identifier."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Implementation backend name (e.g. 'simplejpeg', 'pillow-jpeg')."""

    @abstractmethod
    def encode(self, frame: CapturedFrame, *, quality: int = 80, scale: float = 1.0) -> tuple[bytes, int, int]:
        """Encode ``frame`` returning ``(encoded_bytes, out_width, out_height)``."""


class JpegEncoder(FrameEncoder):
    """Low-latency JPEG encoder using ``simplejpeg`` with automatic Pillow fallback."""

    def __init__(self, *, prefer_simplejpeg: bool = True) -> None:
        self._use_simplejpeg = bool(prefer_simplejpeg and _simplejpeg is not None and _np is not None)
        if not self._use_simplejpeg and _PILImage is None:
            raise RuntimeError("Either simplejpeg+numpy or Pillow must be installed for JPEG encoding")
        self._buffer = io.BytesIO()
        logger.info("Frame encoder backend: %s", self.backend_name)

    @property
    def codec_type(self) -> CodecType:
        return CodecType.JPEG

    @property
    def backend_name(self) -> str:
        return "simplejpeg" if self._use_simplejpeg else "pillow-jpeg"

    def _to_pil_rgb(self, image: Any, width: int, height: int, pixel_format: str) -> Any:
        assert _PILImage is not None
        if isinstance(image, _PILImage.Image):
            return image
        if pixel_format == "bgra":
            # Fast C-level BGRX -> RGB conversion (4x faster than numpy fancy indexing).
            if _np is not None and isinstance(image, _np.ndarray) and not image.flags["C_CONTIGUOUS"]:
                image = _np.ascontiguousarray(image)
            return _PILImage.frombytes("RGB", (width, height), image, "raw", "BGRX")
        return _PILImage.fromarray(image, mode="RGB")

    def _resize_if_needed(
        self,
        image: Any,
        width: int,
        height: int,
        scale: float,
        pixel_format: str,
    ) -> tuple[Any, int, int, str]:
        clamped_scale = max(0.25, min(1.0, float(scale)))
        if clamped_scale >= 0.999:
            return image, width, height, pixel_format

        target_w = max(16, int(round(width * clamped_scale)))
        target_h = max(16, int(round(height * clamped_scale)))

        if _PILImage is not None:
            pil_img = self._to_pil_rgb(image, width, height, pixel_format)
            # reducing_gap accelerates downscaling in C while keeping text crisp.
            resized = pil_img.resize(
                (target_w, target_h),
                resample=_PILImage.Resampling.BILINEAR,
                reducing_gap=2.0,
            )
            if self._use_simplejpeg and _np is not None:
                return _np.asarray(resized), target_w, target_h, "rgb"
            return resized, target_w, target_h, "rgb"

        # Pure numpy nearest fallback when Pillow is unavailable.
        if _np is not None and isinstance(image, _np.ndarray):
            ys = _np.linspace(0, height - 1, target_h).astype(_np.intp)
            xs = _np.linspace(0, width - 1, target_w).astype(_np.intp)
            return _np.ascontiguousarray(image[ys][:, xs]), target_w, target_h, pixel_format

        return image, width, height, pixel_format

    def encode(self, frame: CapturedFrame, *, quality: int = 80, scale: float = 1.0) -> tuple[bytes, int, int]:
        q = max(20, min(95, int(quality)))
        src_fmt = (frame.pixel_format or "rgb").lower()
        image, out_w, out_h, fmt = self._resize_if_needed(frame.image, frame.width, frame.height, scale, src_fmt)
        # Keep text edges sharp on LAN at higher quality settings with 4:4:4 chroma.
        use_444 = q >= 82

        if self._use_simplejpeg and _np is not None:
            arr = image if isinstance(image, _np.ndarray) else _np.asarray(image, dtype=_np.uint8)
            if not arr.flags["C_CONTIGUOUS"]:
                arr = _np.ascontiguousarray(arr)
            colorspace = "BGRA" if fmt == "bgra" and arr.ndim == 3 and arr.shape[2] == 4 else "RGB"
            jpeg_bytes = _simplejpeg.encode_jpeg(
                arr,
                quality=q,
                colorspace=colorspace,
                colorsubsampling="444" if use_444 else "420",
                fastdct=False,
            )
            return bytes(jpeg_bytes), int(arr.shape[1]), int(arr.shape[0])

        assert _PILImage is not None
        pil_img = self._to_pil_rgb(image, out_w, out_h, fmt)
        self._buffer.seek(0)
        self._buffer.truncate(0)
        pil_img.save(
            self._buffer,
            format="JPEG",
            quality=q,
            subsampling=0 if use_444 else 2,
            optimize=False,
        )
        return self._buffer.getvalue(), out_w, out_h


def compute_frame_signature(frame: CapturedFrame, *, grid_w: int = 128, grid_h: int = 72) -> bytes:
    """Compute a fast content fingerprint to detect unchanged/static frames.

    Samples an evenly distributed grid across the full frame (default 128×72)
    and hashes it with ``blake2b`` (16 bytes) together with the frame shape.
    """
    image = frame.image
    h = hashlib.blake2b(digest_size=16)
    h.update(f"{frame.monitor_idx}:{frame.width}x{frame.height}:".encode("ascii"))

    if _np is not None and isinstance(image, _np.ndarray):
        height, width = image.shape[0], image.shape[1]
        sy = max(1, height // grid_h)
        sx = max(1, width // grid_w)
        # Strided view avoids allocating/hashing the full framebuffer; skip alpha channel on BGRA.
        sample = image[::sy, ::sx, :3] if image.ndim == 3 and image.shape[2] == 4 else image[::sy, ::sx, :]
        h.update(sample.tobytes())
        return h.digest()

    if _PILImage is not None and isinstance(image, _PILImage.Image):
        thumb = image.resize((grid_w, grid_h), resample=_PILImage.Resampling.NEAREST)
        h.update(thumb.tobytes())
        return h.digest()

    raise TypeError(f"Unsupported frame image type for signature: {type(image)!r}")
