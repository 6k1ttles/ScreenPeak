"""Integration tests for on-demand streaming, static skip, backpressure, and auth."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import unittest

import aiohttp
import numpy as np

from screenpeek.capture.base import CapturedFrame, MonitorInfo, ScreenCapturer
from screenpeek.codec import JpegEncoder, compute_frame_signature
from screenpeek.config import ScreenPeekConfig, generate_shared_secret
from screenpeek.protocol import (
    CodecType,
    MessageType,
    decode_binary_frame,
    decode_control_message,
    encode_control_message,
    now_us,
)
from screenpeek.server import LatestFrameSlot, PendingFrame, ScreenPeekServer


class FakeCapturer(ScreenCapturer):
    """Deterministic in-memory capturer for headless server testing."""

    def __init__(self, *, show_cursor: bool = True, target_fps: int = 30) -> None:
        del show_cursor, target_fps
        self.color = 40
        self.grab_count = 0
        self.closed = False
        self._monitors = [
            MonitorInfo(index=0, name="Mock 1 (160x90)", width=160, height=90, is_primary=True),
        ]

    @property
    def backend_name(self) -> str:
        return "mock"

    def list_monitors(self) -> list[MonitorInfo]:
        return list(self._monitors)

    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        self.grab_count += 1
        arr = np.full((90, 160, 3), self.color, dtype=np.uint8)
        return CapturedFrame(
            image=arr,
            width=160,
            height=90,
            monitor_idx=monitor_idx,
            timestamp_us=now_us(),
        )

    def close(self) -> None:
        self.closed = True


class TestStreamingAndBackpressure(unittest.IsolatedAsyncioTestCase):
    async def test_latest_frame_slot_drops_oldest_and_protects_video_frame(self) -> None:
        loop = asyncio.get_running_loop()
        slot = LatestFrameSlot(loop)

        def _mk(seq: int, mtype: MessageType = MessageType.VIDEO_FRAME) -> PendingFrame:
            return PendingFrame(
                msg_type=mtype,
                codec=CodecType.JPEG if mtype == MessageType.VIDEO_FRAME else CodecType.NONE,
                payload=b"frame" if mtype == MessageType.VIDEO_FRAME else b"",
                seq=seq,
                timestamp_us=now_us(),
                width=160,
                height=90,
                monitor_idx=0,
                encode_ms=1.0,
                is_keyframe=(mtype == MessageType.VIDEO_FRAME),
                is_static=(mtype == MessageType.VIDEO_KEEPALIVE),
            )

        slot.put(_mk(1))
        self.assertTrue(slot.put(_mk(2)))  # drops frame 1
        self.assertFalse(slot.put(_mk(3, MessageType.VIDEO_KEEPALIVE)))  # keepalive cannot overwrite frame 2
        self.assertEqual(slot.dropped_count, 1)
        got = await slot.get(timeout=0.5)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.seq, 2)
        self.assertEqual(got.msg_type, MessageType.VIDEO_FRAME)

    def test_static_frame_signature_and_pillow_fallback(self) -> None:
        arr1 = np.zeros((100, 160, 3), dtype=np.uint8)
        arr2 = np.zeros((100, 160, 3), dtype=np.uint8)
        arr3 = np.zeros((100, 160, 3), dtype=np.uint8)
        arr3[10, 10] = (255, 255, 255)

        f1 = CapturedFrame(arr1, 160, 100, 0, now_us())
        f2 = CapturedFrame(arr2, 160, 100, 0, now_us())
        f3 = CapturedFrame(arr3, 160, 100, 0, now_us())

        self.assertEqual(compute_frame_signature(f1), compute_frame_signature(f2))
        self.assertNotEqual(compute_frame_signature(f1), compute_frame_signature(f3))

        enc = JpegEncoder(prefer_simplejpeg=False)
        jpeg_bytes, w, h = enc.encode(f3, quality=80, scale=0.5)
        self.assertTrue(jpeg_bytes.startswith(b"\xff\xd8"))
        self.assertEqual((w, h), (80, 50))

        # BGRA signature + Pillow BGRX fallback (plus simplejpeg BGRA when installed)
        bgra1 = np.zeros((100, 160, 4), dtype=np.uint8)
        bgra1[:, :, 3] = 255
        bgra2 = bgra1.copy()
        bgra2[:, :, 3] = 128  # alpha difference alone must NOT mark screen as changed
        bgra3 = bgra1.copy()
        bgra3[10, 10, :3] = (255, 255, 255)
        bf1 = CapturedFrame(bgra1, 160, 100, 0, now_us(), pixel_format="bgra")
        bf2 = CapturedFrame(bgra2, 160, 100, 0, now_us(), pixel_format="bgra")
        bf3 = CapturedFrame(bgra3, 160, 100, 0, now_us(), pixel_format="bgra")
        self.assertEqual(compute_frame_signature(bf1), compute_frame_signature(bf2))
        self.assertNotEqual(compute_frame_signature(bf1), compute_frame_signature(bf3))

        pil_bgra, pw, ph = enc.encode(bf3, quality=85, scale=1.0)
        self.assertTrue(pil_bgra.startswith(b"\xff\xd8"))
        self.assertEqual((pw, ph), (160, 100))

        pil_scaled, sw, sh = enc.encode(bf3, quality=80, scale=0.5)
        self.assertTrue(pil_scaled.startswith(b"\xff\xd8"))
        self.assertEqual((sw, sh), (80, 50))

        if importlib.util.find_spec("simplejpeg") is not None:
            sj = JpegEncoder(prefer_simplejpeg=True)
            self.assertEqual(sj.backend_name, "simplejpeg")
            sj_bytes, sjw, sjh = sj.encode(bf3, quality=80, scale=1.0)
            self.assertTrue(sj_bytes.startswith(b"\xff\xd8"))
            self.assertEqual((sjw, sjh), (160, 100))
            sj_scaled, ssw, ssh = sj.encode(bf3, quality=85, scale=0.5)
            self.assertTrue(sj_scaled.startswith(b"\xff\xd8"))
            self.assertEqual((ssw, ssh), (80, 50))

    def test_dxcam_bgra_processor_does_not_require_cv2(self) -> None:
        if sys.platform != "win32" or importlib.util.find_spec("dxcam") is None:
            self.skipTest("dxcam only available on Windows")
        prev_cv2 = sys.modules.get("cv2")
        sys.modules["cv2"] = None  # type: ignore[assignment]
        try:
            from dxcam.processor.cv2_processor import Cv2Processor  # type: ignore[import-not-found]

            proc = Cv2Processor("BGRA")
            self.assertIsNone(proc.color_mode)
        finally:
            if prev_cv2 is None:
                sys.modules.pop("cv2", None)
            else:
                sys.modules["cv2"] = prev_cv2

    async def test_on_demand_auth_encrypt_and_static_keepalive(self) -> None:
        created: list[FakeCapturer] = []

        def _factory(**kwargs: object) -> FakeCapturer:
            cap = FakeCapturer()
            created.append(cap)
            return cap

        cfg = ScreenPeekConfig(
            shared_secret=generate_shared_secret(),
            bind_host="127.0.0.1",
            port=0,
            target_fps=20,
            keepalive_interval=0.25,
            enable_encryption=True,
        )
        server = ScreenPeekServer(cfg, capturer_factory=_factory, require_auth=True, debug_perf=True)
        await server.start()
        try:
            base = f"http://127.0.0.1:{server.port}"
            headers = server.security.authenticator.authorization_header()

            self.assertFalse(server.is_capturing)

            async with aiohttp.ClientSession() as session:
                # 1. Auth enforcement on /info and /stream
                async with session.get(f"{base}/info") as resp:
                    self.assertEqual(resp.status, 401)
                with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
                    await session.ws_connect(f"ws://127.0.0.1:{server.port}/stream")
                self.assertEqual(ctx.exception.status, 401)

                # 2. Authenticated /info
                async with session.get(f"{base}/info", headers=headers) as resp:
                    self.assertEqual(resp.status, 200)
                    info = await resp.json()
                    self.assertEqual(len(info["monitors"]), 1)
                    self.assertTrue(info["encrypted"])

                # 3. Connect viewer -> on-demand capture starts ONCE (no double capturer init)
                count_before_ws = len(created)
                rx_cipher = server.security.create_cipher()
                async with session.ws_connect(f"ws://127.0.0.1:{server.port}/stream", headers=headers) as ws:
                    welcome_raw = await asyncio.wait_for(ws.receive_str(), timeout=2.0)
                    welcome = decode_control_message(welcome_raw)
                    self.assertEqual(welcome["type"], "welcome")
                    self.assertTrue(welcome["encrypted"])

                    # Live configure updates target_fps on the server without restart
                    await ws.send_str(encode_control_message("configure", {"target_fps": 60}))
                    got_fps_60 = False
                    decoded = None
                    for _ in range(10):
                        msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            ctrl = decode_control_message(msg.data)
                            if ctrl["type"] == "status" and ctrl.get("target_fps") == 60:
                                got_fps_60 = True
                            else:
                                self.assertIn(ctrl["type"], ("monitors", "status"))
                        elif msg.type == aiohttp.WSMsgType.BINARY and decoded is None:
                            d = decode_binary_frame(msg.data, cipher=rx_cipher)
                            if d.header.msg_type == MessageType.VIDEO_FRAME:
                                decoded = d
                        if got_fps_60 and decoded is not None:
                            break
                    self.assertTrue(got_fps_60)
                    self.assertEqual(len(created) - count_before_ws, 1)
                    self.assertIsNotNone(decoded)
                    assert decoded is not None
                    self.assertEqual(decoded.header.msg_type, MessageType.VIDEO_FRAME)
                    self.assertTrue(decoded.payload.startswith(b"\xff\xd8"))
                    first_seq = decoded.header.seq

                    # Screen stays static -> expect VIDEO_KEEPALIVE (no re-encode spam)
                    seen_keepalive = False
                    for _ in range(6):
                        msg = await asyncio.wait_for(ws.receive(), timeout=1.5)
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            d = decode_binary_frame(msg.data, cipher=rx_cipher)
                            if d.header.msg_type == MessageType.VIDEO_KEEPALIVE:
                                seen_keepalive = True
                                break
                    self.assertTrue(seen_keepalive)

                    # Changing screen content sends a fresh VIDEO_FRAME immediately
                    created[-1].color = 200
                    changed_frame = None
                    for _ in range(6):
                        msg = await asyncio.wait_for(ws.receive(), timeout=1.5)
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            d = decode_binary_frame(msg.data, cipher=rx_cipher)
                            if d.header.msg_type == MessageType.VIDEO_FRAME and d.header.seq > first_seq:
                                changed_frame = d
                                break
                    self.assertIsNotNone(changed_frame)

                    # Reserved future input command rejected cleanly in Phase 1
                    await ws.send_str(encode_control_message("input_mouse", {"x": 10, "y": 20}))
                    got_unsupported = False
                    for _ in range(5):
                        msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            ctrl = decode_control_message(msg.data)
                            if ctrl["type"] == "error" and ctrl.get("code") == "unsupported_in_phase1":
                                got_unsupported = True
                                break
                    self.assertTrue(got_unsupported)

                # 4. After disconnect -> on-demand capture stops immediately
                for _ in range(30):
                    if not server.is_capturing:
                        break
                    await asyncio.sleep(0.05)
                self.assertFalse(server.is_capturing)
                self.assertTrue(all(c.closed for c in created))
        finally:
            await server.stop()


if __name__ == "__main__":
    unittest.main()
