"""Unit tests for screenpeek.protocol."""

from __future__ import annotations

import unittest

from screenpeek.crypto import FrameCipher
from screenpeek.protocol import (
    HEADER_SIZE,
    PROTOCOL_VERSION,
    RESERVED_INPUT_TYPES,
    BinaryFrameHeader,
    CodecType,
    MessageType,
    ProtocolError,
    decode_binary_frame,
    decode_control_message,
    encode_binary_frame,
    encode_control_message,
    encode_keepalive_frame,
    pack_header,
    unpack_header,
)


class TestProtocol(unittest.TestCase):
    SECRET = "screenpeek-protocol-test-secret-abcdef1234"

    def test_header_size_and_roundtrip(self) -> None:
        self.assertEqual(HEADER_SIZE, 24)
        header = BinaryFrameHeader(
            version=PROTOCOL_VERSION,
            msg_type=MessageType.VIDEO_FRAME,
            codec=CodecType.JPEG,
            flags=0x03,
            seq=42,
            timestamp_us=1_735_000_000_123_456,
            width=1920,
            height=1080,
            monitor_idx=2,
            encode_ms=6.4,
        )
        raw = pack_header(header)
        self.assertEqual(len(raw), HEADER_SIZE)
        parsed = unpack_header(raw)
        self.assertEqual(parsed, header)
        self.assertTrue(parsed.encrypted)
        self.assertTrue(parsed.is_keyframe)
        self.assertFalse(parsed.is_static)

    def test_binary_frame_unencrypted_roundtrip(self) -> None:
        payload = b"\xff\xd8sample-jpeg\xff\xd9"
        packet = encode_binary_frame(
            payload,
            seq=7,
            width=1280,
            height=720,
            monitor_idx=0,
            encode_ms=3.2,
        )
        decoded = decode_binary_frame(packet)
        self.assertEqual(decoded.payload, payload)
        self.assertEqual(decoded.header.seq, 7)
        self.assertEqual(decoded.header.width, 1280)
        self.assertEqual(decoded.header.height, 720)
        self.assertAlmostEqual(decoded.header.encode_ms, 3.2, places=1)
        self.assertFalse(decoded.header.encrypted)

    def test_binary_frame_encrypted_and_aad_integrity(self) -> None:
        tx = FrameCipher.from_secret(self.SECRET)
        rx = FrameCipher.from_secret(self.SECRET)
        payload = b"\xff\xd8encrypted-jpeg-bytes\xff\xd9"

        packet = encode_binary_frame(
            payload,
            seq=99,
            width=2560,
            height=1440,
            monitor_idx=1,
            encode_ms=9.5,
            cipher=tx,
        )
        decoded = decode_binary_frame(packet, cipher=rx)
        self.assertEqual(decoded.payload, payload)
        self.assertTrue(decoded.header.encrypted)
        self.assertEqual(decoded.header.monitor_idx, 1)

        # Encrypted packet without cipher must fail.
        with self.assertRaises(ProtocolError):
            decode_binary_frame(packet)

        # Tampering with header byte (monitor_idx at index 20) must break GCM AAD verification.
        tampered = bytearray(packet)
        tampered[20] ^= 0x01
        with self.assertRaises(ProtocolError):
            decode_binary_frame(bytes(tampered), cipher=rx)

    def test_keepalive_packet(self) -> None:
        tx = FrameCipher.from_secret(self.SECRET)
        rx = FrameCipher.from_secret(self.SECRET)
        packet = encode_keepalive_frame(seq=12, width=1920, height=1080, monitor_idx=0, cipher=tx)
        decoded = decode_binary_frame(packet, cipher=rx)
        self.assertEqual(decoded.header.msg_type, MessageType.VIDEO_KEEPALIVE)
        self.assertEqual(decoded.header.codec, CodecType.NONE)
        self.assertTrue(decoded.header.is_static)
        self.assertEqual(decoded.payload, b"")

    def test_malformed_binary_headers(self) -> None:
        with self.assertRaises(ProtocolError):
            unpack_header(b"\x01\x01\x01")

        bad_version = bytearray(HEADER_SIZE)
        bad_version[0] = 99
        with self.assertRaises(ProtocolError):
            unpack_header(bytes(bad_version))

        bad_type = bytearray(HEADER_SIZE)
        bad_type[0] = PROTOCOL_VERSION
        bad_type[1] = 0xFE
        with self.assertRaises(ProtocolError):
            unpack_header(bytes(bad_type))

    def test_control_message_roundtrip_and_errors(self) -> None:
        text = encode_control_message("configure", {"monitor_idx": 1, "target_fps": 30, "v": 999})
        decoded = decode_control_message(text)
        self.assertEqual(decoded["v"], PROTOCOL_VERSION)
        self.assertEqual(decoded["type"], "configure")
        self.assertEqual(decoded["monitor_idx"], 1)

        with self.assertRaises(ProtocolError):
            decode_control_message("not-json")
        with self.assertRaises(ProtocolError):
            decode_control_message('{"v": 2, "type": "hello"}')
        with self.assertRaises(ProtocolError):
            decode_control_message('{"v": 1}')

    def test_future_extension_types_reserved(self) -> None:
        self.assertEqual(MessageType.INPUT_MOUSE, 0x10)
        self.assertEqual(MessageType.INPUT_KEYBOARD, 0x11)
        self.assertEqual(MessageType.AUDIO_FRAME, 0x20)
        self.assertIn("input_mouse", RESERVED_INPUT_TYPES)
        self.assertIn("input_key", RESERVED_INPUT_TYPES)


if __name__ == "__main__":
    unittest.main()
