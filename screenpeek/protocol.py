"""Binary and JSON WebSocket protocol definitions for ScreenPeek.

Designed for Phase 1 (view-only LAN streaming) with explicit reserved message
types and codec identifiers so future phases can add input/ (mouse/keyboard)
or swap codecs/transports without breaking framing.
"""

from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from .crypto import CryptoError, FrameCipher

PROTOCOL_VERSION = 1

# Fixed 24-byte big-endian binary frame header:
#   version      uint8   (1 byte)  — protocol version
#   msg_type     uint8   (1 byte)  — MessageType
#   codec        uint8   (1 byte)  — CodecType
#   flags        uint8   (1 byte)  — FRAME_FLAG_* bitmask
#   seq          uint32  (4 bytes) — monotonic frame sequence number
#   timestamp_us uint64  (8 bytes) — sender wall-clock timestamp in microseconds
#   width        uint16  (2 bytes) — encoded frame width in pixels
#   height       uint16  (2 bytes) — encoded frame height in pixels
#   monitor_idx  uint8   (1 byte)  — source monitor index
#   encode_ms10  uint16  (2 bytes) — capture+encode time in 0.1 ms units (max 6553.5 ms)
#   reserved     uint8   (1 byte)  — reserved for future flags/extensions
# Explicit format check: B(1) B(1) B(1) B(1) I(4) Q(8) H(2) H(2) B(1) H(2) B(1) = 24 bytes
HEADER_FORMAT = "!BBBBIQHHBHB"
HEADER_STRUCT = struct.Struct(HEADER_FORMAT)
HEADER_SIZE = HEADER_STRUCT.size
assert HEADER_SIZE == 24, f"Unexpected header size: {HEADER_SIZE}"


class MessageType(IntEnum):
    """Binary WebSocket frame types."""

    VIDEO_FRAME = 0x01
    VIDEO_KEEPALIVE = 0x02

    # Reserved for future phases (not implemented in v0.1 MVP):
    INPUT_MOUSE = 0x10
    INPUT_KEYBOARD = 0x11
    AUDIO_FRAME = 0x20


class CodecType(IntEnum):
    """Video frame payload codec identifiers."""

    NONE = 0
    JPEG = 1

    # Reserved for future phases:
    WEBP = 2
    H264 = 3
    QOI = 4


# Frame flags bitmask
FLAG_ENCRYPTED = 0x01
FLAG_KEYFRAME = 0x02
FLAG_STATIC = 0x04

# Phase 1 supported control message types (JSON text WebSocket frames)
CLIENT_CONTROL_TYPES = frozenset({"hello", "configure", "pause", "resume", "ping"})
SERVER_CONTROL_TYPES = frozenset(
    {"welcome", "awaiting_approval", "rejected", "monitors", "pong", "status", "error"}
)
# Reserved future control types (explicitly recognized as unsupported in Phase 1)
RESERVED_INPUT_TYPES = frozenset({"input_mouse", "input_key", "clipboard"})


class ProtocolError(Exception):
    """Raised when a binary or JSON protocol message is malformed or unsupported."""


def now_us() -> int:
    """Return current Unix epoch time in microseconds."""
    return time.time_ns() // 1000


@dataclass(frozen=True)
class BinaryFrameHeader:
    """Decoded 24-byte binary WebSocket frame header."""

    version: int
    msg_type: MessageType
    codec: CodecType
    flags: int
    seq: int
    timestamp_us: int
    width: int
    height: int
    monitor_idx: int
    encode_ms: float = 0.0
    reserved: int = 0

    @property
    def encrypted(self) -> bool:
        return bool(self.flags & FLAG_ENCRYPTED)

    @property
    def is_keyframe(self) -> bool:
        return bool(self.flags & FLAG_KEYFRAME)

    @property
    def is_static(self) -> bool:
        return bool(self.flags & FLAG_STATIC)


@dataclass(frozen=True)
class BinaryFrame:
    """Fully decoded binary WebSocket frame."""

    header: BinaryFrameHeader
    payload: bytes


def pack_header(header: BinaryFrameHeader) -> bytes:
    """Serialize a BinaryFrameHeader into exactly 24 bytes."""
    encode_ms_x10 = max(0, min(65535, int(round(header.encode_ms * 10.0))))
    return HEADER_STRUCT.pack(
        header.version & 0xFF,
        int(header.msg_type) & 0xFF,
        int(header.codec) & 0xFF,
        header.flags & 0xFF,
        header.seq & 0xFFFFFFFF,
        header.timestamp_us & 0xFFFFFFFFFFFFFFFF,
        max(0, min(65535, int(header.width))),
        max(0, min(65535, int(header.height))),
        max(0, min(255, int(header.monitor_idx))),
        encode_ms_x10,
        header.reserved & 0xFF,
    )


def unpack_header(data: bytes) -> BinaryFrameHeader:
    """Parse the 24-byte binary frame header from raw bytes."""
    if len(data) < HEADER_SIZE:
        raise ProtocolError(f"Binary frame too short: {len(data)} < {HEADER_SIZE}")
    (
        version,
        msg_type_raw,
        codec_raw,
        flags,
        seq,
        timestamp_us,
        width,
        height,
        monitor_idx,
        encode_ms_x10,
        reserved,
    ) = HEADER_STRUCT.unpack_from(data, 0)

    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported protocol version: {version}")
    try:
        msg_type = MessageType(msg_type_raw)
    except ValueError as exc:
        raise ProtocolError(f"Unknown binary message type: 0x{msg_type_raw:02x}") from exc
    try:
        codec = CodecType(codec_raw)
    except ValueError as exc:
        raise ProtocolError(f"Unknown codec type: {codec_raw}") from exc

    return BinaryFrameHeader(
        version=version,
        msg_type=msg_type,
        codec=codec,
        flags=flags,
        seq=seq,
        timestamp_us=timestamp_us,
        width=width,
        height=height,
        monitor_idx=monitor_idx,
        encode_ms=encode_ms_x10 / 10.0,
        reserved=reserved,
    )


def encode_binary_frame(
    payload: bytes,
    *,
    msg_type: MessageType = MessageType.VIDEO_FRAME,
    codec: CodecType = CodecType.JPEG,
    seq: int = 0,
    width: int = 0,
    height: int = 0,
    monitor_idx: int = 0,
    timestamp_us: int | None = None,
    encode_ms: float = 0.0,
    is_keyframe: bool = True,
    is_static: bool = False,
    cipher: FrameCipher | None = None,
) -> bytes:
    """Encode a binary frame, optionally encrypting payload with header bound as AAD."""
    flags = 0
    if is_keyframe:
        flags |= FLAG_KEYFRAME
    if is_static:
        flags |= FLAG_STATIC
    if cipher is not None:
        flags |= FLAG_ENCRYPTED

    header = BinaryFrameHeader(
        version=PROTOCOL_VERSION,
        msg_type=msg_type,
        codec=codec,
        flags=flags,
        seq=seq,
        timestamp_us=now_us() if timestamp_us is None else timestamp_us,
        width=width,
        height=height,
        monitor_idx=monitor_idx,
        encode_ms=encode_ms,
    )
    raw_header = pack_header(header)
    if cipher is not None:
        body = cipher.seal(payload, aad=raw_header)
    else:
        body = payload
    return raw_header + body


def decode_binary_frame(raw: bytes, *, cipher: FrameCipher | None = None) -> BinaryFrame:
    """Decode and optionally decrypt a binary WebSocket frame."""
    header = unpack_header(raw)
    raw_header = raw[:HEADER_SIZE]
    body = raw[HEADER_SIZE:]

    if header.encrypted:
        if cipher is None:
            raise ProtocolError("Received encrypted frame without a cipher configured")
        try:
            payload = cipher.open(body, aad=raw_header)
        except CryptoError as exc:
            raise ProtocolError(str(exc)) from exc
    else:
        payload = body

    return BinaryFrame(header=header, payload=payload)


def encode_keepalive_frame(
    *,
    seq: int,
    width: int,
    height: int,
    monitor_idx: int,
    timestamp_us: int | None = None,
    cipher: FrameCipher | None = None,
) -> bytes:
    """Build a compact keepalive packet sent when the screen stays static."""
    return encode_binary_frame(
        b"",
        msg_type=MessageType.VIDEO_KEEPALIVE,
        codec=CodecType.NONE,
        seq=seq,
        width=width,
        height=height,
        monitor_idx=monitor_idx,
        timestamp_us=timestamp_us,
        encode_ms=0.0,
        is_keyframe=False,
        is_static=True,
        cipher=cipher,
    )


def encode_control_message(msg_type: str, payload: dict[str, Any] | None = None) -> str:
    """Serialize a JSON control message with protocol version envelope."""
    if not msg_type or not isinstance(msg_type, str):
        raise ProtocolError("Control message type must be a non-empty string")
    envelope: dict[str, Any] = {"v": PROTOCOL_VERSION, "type": msg_type}
    if payload:
        for key, value in payload.items():
            if key in ("v", "type"):
                continue
            envelope[key] = value
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)


def decode_control_message(raw_text: str) -> dict[str, Any]:
    """Parse and validate a JSON control message envelope."""
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Invalid JSON control message: {exc}") from exc

    if not isinstance(data, dict):
        raise ProtocolError("Control message must be a JSON object")
    version = data.get("v")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported control protocol version: {version!r}")
    msg_type = data.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise ProtocolError("Control message missing string 'type'")
    return data
