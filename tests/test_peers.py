"""Unit and integration tests for PeerStore, pairing approval, trust, block, and X25519."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

import aiohttp
import numpy as np

from screenpeek.capture.base import CapturedFrame, MonitorInfo, ScreenCapturer
from screenpeek.config import ScreenPeekConfig, generate_shared_secret
from screenpeek.crypto import derive_session_cipher, generate_ephemeral_keypair
from screenpeek.peers import PeerStore
from screenpeek.protocol import (
    MessageType,
    decode_binary_frame,
    decode_control_message,
    encode_control_message,
    now_us,
)
from screenpeek.server import ScreenPeekServer


class _MiniCapturer(ScreenCapturer):
    def __init__(self, **_kwargs: object) -> None:
        self.closed = False

    @property
    def backend_name(self) -> str:
        return "mock"

    def list_monitors(self) -> list[MonitorInfo]:
        return [MonitorInfo(index=0, name="Mock 1", width=64, height=48, is_primary=True)]

    def grab_frame(self, monitor_idx: int = 0) -> CapturedFrame | None:
        return CapturedFrame(
            image=np.full((48, 64, 4), 120, dtype=np.uint8),
            width=64,
            height=48,
            monitor_idx=monitor_idx,
            timestamp_us=now_us(),
            pixel_format="bgra",
        )

    def close(self) -> None:
        self.closed = True


class TestPeerStore(unittest.TestCase):
    def test_persistence_sessions_trust_block_and_ip_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            base_now = time.time()

            store = PeerStore(path)
            store.increment_session("dev-mac", device_name="MacBook", ip="192.168.1.10", platform="darwin", now=base_now)
            # Same device_id connects from a new IP -> session counter increments!
            store.increment_session("dev-mac", device_name="MacBook", ip="192.168.1.99", platform="darwin", now=base_now + 5)

            reloaded = PeerStore(path)
            rec = reloaded.get("dev-mac")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec.session_count, 2)
            self.assertEqual(rec.last_ip, "192.168.1.99")
            self.assertEqual(rec.status(base_now + 5), ("normal", "Обычный"))

            # Trust for 15 minutes
            reloaded.set_trust("dev-mac", 15, now=base_now)
            self.assertTrue(reloaded.is_trusted("dev-mac", now=base_now + 60))
            self.assertFalse(reloaded.is_trusted("dev-mac", now=base_now + 16 * 60))
            code, label = reloaded.get("dev-mac").status(base_now + 60)  # type: ignore[union-attr]
            self.assertEqual(code, "trusted")
            self.assertTrue(label.startswith("Доверен до "))

            # Block overrides trust
            reloaded.set_block("dev-mac", 30, now=base_now)
            self.assertTrue(reloaded.is_blocked("dev-mac", now=base_now + 60))
            self.assertFalse(reloaded.is_trusted("dev-mac", now=base_now + 60))
            code_b, label_b = reloaded.get("dev-mac").status(base_now + 60)  # type: ignore[union-attr]
            self.assertEqual(code_b, "blocked")
            self.assertTrue(label_b.startswith("Заблокирован до "))

            # Persisted across reload
            store2 = PeerStore(path)
            self.assertTrue(store2.is_blocked("dev-mac", now=base_now + 60))
            store2.unblock("dev-mac")
            self.assertFalse(store2.is_blocked("dev-mac", now=base_now + 60))
            self.assertEqual(store2.get("dev-mac").status(base_now + 60)[0], "normal")  # type: ignore[union-attr]

            # Clear trust works explicitly
            store2.set_trust("dev-mac", 60, now=base_now)
            store2.clear_trust("dev-mac")
            self.assertFalse(store2.is_trusted("dev-mac", now=base_now + 10))

    def test_x25519_session_cipher_roundtrip(self) -> None:
        c_priv, c_pub = generate_ephemeral_keypair()
        s_priv, s_pub = generate_ephemeral_keypair()
        tx = derive_session_cipher(s_priv, c_pub)
        rx = derive_session_cipher(c_priv, s_pub)
        sealed = tx.seal(b"hello-encrypted-frame", aad=b"hdr")
        self.assertEqual(rx.open(sealed, aad=b"hdr"), b"hello-encrypted-frame")


class TestPairingFlow(unittest.IsolatedAsyncioTestCase):
    async def test_approval_trust_reconnect_block_and_host_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PeerStore(Path(tmp) / "devices.json")
            incoming: list[dict[str, object]] = []
            cfg = ScreenPeekConfig(
                device_id="host-001",
                device_name="Host-PC",
                shared_secret=generate_shared_secret(),
                bind_host="127.0.0.1",
                port=0,
                enable_encryption=True,
                keepalive_interval=0.5,
            )
            server = ScreenPeekServer(
                cfg,
                capturer_factory=lambda **kw: _MiniCapturer(**kw),
                peer_store=store,
                on_incoming_request=lambda req: incoming.append(req),
                require_auth=False,
            )
            await server.start()
            try:
                ws_url = f"ws://127.0.0.1:{server.port}/stream"
                async with aiohttp.ClientSession() as session:
                    # 1. Unknown client triggers awaiting_approval -> approve with trust=30m
                    c_priv, c_pub = generate_ephemeral_keypair()
                    async with session.ws_connect(ws_url) as ws:
                        await ws.send_str(
                            encode_control_message(
                                "hello",
                                {
                                    "device_id": "client-xyz",
                                    "device_name": "Guest-Mac",
                                    "platform": "darwin",
                                    "client_pub": c_pub,
                                },
                            )
                        )
                        first = decode_control_message(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
                        self.assertEqual(first["type"], "awaiting_approval")
                        self.assertEqual(len(incoming), 1)
                        req_id = str(incoming[0]["request_id"])
                        self.assertEqual(incoming[0]["session_count"], 0)

                        # Approve with 30-min trust
                        res = server.approve_request(req_id, trust_minutes=30)
                        self.assertTrue(res["ok"])

                        welcome = decode_control_message(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
                        self.assertEqual(welcome["type"], "welcome")
                        self.assertTrue(welcome["encrypted"])
                        rx_cipher = derive_session_cipher(c_priv, welcome["server_pub"])

                        # Confirm encrypted VIDEO_FRAME arrives
                        got_video = False
                        for _ in range(6):
                            msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                frame = decode_binary_frame(msg.data, cipher=rx_cipher)
                                if frame.header.msg_type == MessageType.VIDEO_FRAME:
                                    got_video = True
                                    break
                        self.assertTrue(got_video)

                        # Host sees active session and disconnects it forcibly
                        host_state = server.get_host_state()
                        self.assertEqual(len(host_state["active_sessions"]), 1)
                        cid = host_state["active_sessions"][0]["client_id"]
                        server.disconnect_client(cid)

                        # Drain until closed
                        got_reject = False
                        for _ in range(8):
                            msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                ctrl = decode_control_message(msg.data)
                                if ctrl["type"] == "rejected":
                                    got_reject = True
                                    break
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                                break
                        self.assertTrue(got_reject)

                    # 2. Trusted reconnect succeeds automatically WITHOUT new approval prompt!
                    incoming.clear()
                    c_priv2, c_pub2 = generate_ephemeral_keypair()
                    async with session.ws_connect(ws_url) as ws2:
                        await ws2.send_str(
                            encode_control_message(
                                "hello",
                                {
                                    "device_id": "client-xyz",
                                    "device_name": "Guest-Mac",
                                    "client_pub": c_pub2,
                                },
                            )
                        )
                        welcome2 = decode_control_message(await asyncio.wait_for(ws2.receive_str(), timeout=2.0))
                        self.assertEqual(welcome2["type"], "welcome")
                        self.assertEqual(len(incoming), 0)
                        self.assertEqual(store.get("client-xyz").session_count, 2)  # type: ignore[union-attr]
                        derive_session_cipher(c_priv2, welcome2["server_pub"])

                    # 3. Block device -> auto-rejected silently without prompt
                    server.block_device("client-xyz", minutes=10)
                    async with session.ws_connect(ws_url) as ws3:
                        await ws3.send_str(
                            encode_control_message(
                                "hello",
                                {"device_id": "client-xyz", "device_name": "Guest-Mac"},
                            )
                        )
                        rej = decode_control_message(await asyncio.wait_for(ws3.receive_str(), timeout=2.0))
                        self.assertEqual(rej["type"], "rejected")
                        self.assertEqual(rej["reason"], "blocked")
                        self.assertEqual(len(incoming), 0)
            finally:
                await server.stop()


if __name__ == "__main__":
    unittest.main()
