"""Regression tests for ScreenPeak v0.1.7 fixes."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
import numpy as np

from screenpeek.app import ScreenPeekApp, install_macos_termination_observer
from screenpeek.capture.base import CapturedFrame, MonitorInfo, ScreenCapturer
from screenpeek.config import ScreenPeekConfig
from screenpeek.discovery import select_best_ipv4
from screenpeek.instance import SingleInstanceGuard
from screenpeek.peers import PeerStore
from screenpeek.protocol import encode_control_message
from screenpeek.server import ScreenPeekServer
from screenpeek.viewer import (
    ViewerCore,
    ViewerWindowManager,
    is_parent_alive,
    should_auto_reconnect,
)


class _DummyCapturer(ScreenCapturer):
    @property
    def backend_name(self) -> str:
        return "dummy"

    def list_monitors(self) -> list[MonitorInfo]:
        return [MonitorInfo(index=0, name="Dummy", width=64, height=48, is_primary=True)]

    def grab_frame(self, monitor_idx: int) -> CapturedFrame | None:
        del monitor_idx
        arr = np.full((48, 64, 3), 120, dtype=np.uint8)
        return CapturedFrame(image=arr, width=64, height=48, timestamp_us=1000, monitor_idx=0)

    def close(self) -> None:
        pass


class TestReconnectPolicy(unittest.TestCase):
    def test_strict_reconnect_matrix(self) -> None:
        # Allowed ONLY on transient drops of an already-approved session with matching generation.
        self.assertTrue(
            should_auto_reconnect(
                want_connected=True,
                was_approved=True,
                rejected=False,
                disconnect_reason="network_loss",
                gen=5,
                current_gen=5,
            )
        )
        self.assertTrue(
            should_auto_reconnect(
                want_connected=True,
                was_approved=True,
                rejected=False,
                disconnect_reason="unexpected_close",
                gen=5,
                current_gen=5,
            )
        )

        # NEVER reconnect while awaiting approval (unapproved session).
        self.assertFalse(
            should_auto_reconnect(
                want_connected=True,
                was_approved=False,
                rejected=False,
                disconnect_reason="network_loss",
                gen=5,
                current_gen=5,
            )
        )
        # NEVER reconnect after host disconnect, client disconnect, decline, block, timeout, cancel.
        for reason in ("host_disconnect", "client_disconnect", "declined", "blocked", "approval_timeout", "cancel", "superseded"):
            self.assertFalse(
                should_auto_reconnect(
                    want_connected=True,
                    was_approved=True,
                    rejected=False,
                    disconnect_reason=reason,
                    gen=5,
                    current_gen=5,
                ),
                f"must not reconnect for reason={reason}",
            )
        # NEVER reconnect when rejected flag set.
        self.assertFalse(
            should_auto_reconnect(
                want_connected=True,
                was_approved=True,
                rejected=True,
                disconnect_reason="network_loss",
                gen=5,
                current_gen=5,
            )
        )
        # NEVER reconnect with stale generation (cancelled timer/task).
        self.assertFalse(
            should_auto_reconnect(
                want_connected=True,
                was_approved=True,
                rejected=False,
                disconnect_reason="network_loss",
                gen=4,
                current_gen=5,
            )
        )
        # NEVER reconnect when client does not want to be connected.
        self.assertFalse(
            should_auto_reconnect(
                want_connected=False,
                was_approved=True,
                rejected=False,
                disconnect_reason="network_loss",
                gen=5,
                current_gen=5,
            )
        )

    def test_no_auto_connect_on_show_or_launch(self) -> None:
        cfg = ScreenPeekConfig(device_id="viewer-1", device_name="Viewer", port=0)
        manager = ViewerWindowManager(cfg, start_visible=True, initial_target=None)
        manager._last_target = ("192.168.1.103", 47821, False)
        with mock.patch.object(manager.core, "connect") as connect_mock:
            manager.show()
            manager.activate_window()
        connect_mock.assert_not_called()

    def test_discovery_prefers_real_lan_over_virtual_adapters(self) -> None:
        # Windows Hyper-V/WSL2 virtual adapter vs real LAN IP
        self.assertEqual(
            select_best_ipv4(["172.21.16.1", "192.168.1.100"], local_ips=["192.168.1.103"]),
            "192.168.1.100",
        )
        # macOS TUN/VPN fake-IP (198.18.0.1) filtered below LAN
        self.assertEqual(
            select_best_ipv4(["198.18.0.1", "192.168.1.103"]),
            "192.168.1.103",
        )
        # Fallback if only virtual address exists
        self.assertEqual(select_best_ipv4(["172.21.16.1"]), "172.21.16.1")
        self.assertEqual(select_best_ipv4([]), "")


class TestMacOSTerminationAndSingleInstance(unittest.TestCase):
    def test_macos_termination_observer_triggers_callback(self) -> None:
        captured: dict[str, object] = {}

        class _FakeCenter:
            def addObserverForName_object_queue_usingBlock_(self, name, obj, queue, block):  # type: ignore[no-untyped-def]
                captured["name"] = name
                captured["block"] = block
                return "observer-token"

        fake_appkit = types.SimpleNamespace(NSApplicationWillTerminateNotification="NSAppWillTerminate")
        fake_foundation = types.SimpleNamespace(
            NSNotificationCenter=types.SimpleNamespace(defaultCenter=lambda: _FakeCenter())
        )
        triggered = []
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
            sys.modules, {"AppKit": fake_appkit, "Foundation": fake_foundation}
        ):
            token = install_macos_termination_observer(lambda: triggered.append(True))

        self.assertEqual(token, "observer-token")
        self.assertEqual(captured["name"], "NSAppWillTerminate")
        block = captured["block"]
        assert callable(block)
        block(None)
        self.assertEqual(triggered, [True])

    def test_signal_handlers_installed_in_gui_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            app = ScreenPeekApp(config_path=cfg_path, server_only=False)
            with mock.patch("screenpeek.app.signal.signal") as sig_mock:
                app._install_signal_handlers()
            registered = {call.args[0] for call in sig_mock.call_args_list}
            self.assertIn(signal.SIGTERM, registered)
            self.assertIn(signal.SIGINT, registered)

    def test_parent_alive_watchdog(self) -> None:
        with mock.patch("screenpeek.viewer.os.getppid", return_value=1):
            self.assertFalse(is_parent_alive(4242))
        with mock.patch("screenpeek.viewer.os.getppid", return_value=4242), mock.patch(
            "screenpeek.viewer.sys.platform", "win32"
        ):
            self.assertTrue(is_parent_alive(4242))

    def test_single_instance_guard_acquire_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            g1 = SingleInstanceGuard(tmp)
            self.assertTrue(g1.acquire_or_activate(wait_if_stopping_sec=0.1))
            self.assertTrue(g1.acquired)
            g1.mark_port(47821)

            g2 = SingleInstanceGuard(tmp)
            with mock.patch.object(g2, "try_activate_existing", return_value=True):
                self.assertFalse(g2.acquire_or_activate(wait_if_stopping_sec=0.2))

            g1.release()
            self.assertFalse(g1.acquired)


class TestAsyncSessionLifecycleRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.peer_store = PeerStore(Path(self._tmp.name) / "devices.json")
        self.server_cfg = ScreenPeekConfig(
            device_id="host-1",
            device_name="MacHost",
            bind_host="127.0.0.1",
            port=0,
            enable_encryption=True,
            target_fps=20,
        )
        self.activated = False

        def _on_activate() -> None:
            self.activated = True

        self.server = ScreenPeekServer(
            self.server_cfg,
            capturer_factory=lambda **_: _DummyCapturer(),
            peer_store=self.peer_store,
            on_activate=_on_activate,
            instance_token="secret-instance-tok",
            require_auth=False,
        )
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        self._tmp.cleanup()

    async def test_activate_endpoint_auth_and_trigger(self) -> None:
        url = f"http://127.0.0.1:{self.server.port}/activate"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers={"X-ScreenPeak-Instance": "wrong"}) as resp:
                self.assertEqual(resp.status, 401)
            self.assertFalse(self.activated)
            async with session.post(url, headers={"X-ScreenPeak-Instance": "secret-instance-tok"}) as resp:
                self.assertEqual(resp.status, 200)
            self.assertTrue(self.activated)

    async def test_no_retry_after_decline_and_clears_state(self) -> None:
        viewer_cfg = ScreenPeekConfig(device_id="win-1", device_name="WinClient", port=0)
        core = ViewerCore(viewer_cfg)
        events: list[dict[str, object]] = []
        core._broadcast_ui_json = lambda payload: events.append(payload)  # type: ignore[method-assign]

        task = asyncio.create_task(
            core._stream_loop("127.0.0.1", self.server.port, is_self_view=False, gen=core._session_gen, connect_reason="manual")
        )
        core._want_connected = True

        # Wait for pending request to appear on host, then decline it.
        for _ in range(40):
            st = self.server.get_host_state()
            if st["pending_requests"]:
                req_id = st["pending_requests"][0]["request_id"]
                self.server.decline_request(req_id)
                break
            await asyncio.sleep(0.05)

        await asyncio.wait_for(task, timeout=3.0)
        self.assertFalse(core._want_connected)
        self.assertEqual(core._state.status, "ended")
        self.assertEqual(core._state.fps, 0.0)
        self.assertTrue(any(e.get("type") == "clear_frame" for e in events))

        # Ensure NO second request arrives after decline.
        await asyncio.sleep(0.3)
        self.assertEqual(self.server.get_host_state()["pending_requests"], [])

    async def test_host_disconnect_sets_ended_clears_frame_and_does_not_reconnect(self) -> None:
        self.peer_store.set_trust("win-2", minutes=60, device_name="TrustedWin", ip="127.0.0.1")
        viewer_cfg = ScreenPeekConfig(device_id="win-2", device_name="TrustedWin", port=0)
        core = ViewerCore(viewer_cfg)
        events: list[dict[str, object]] = []
        core._broadcast_ui_json = lambda payload: events.append(payload)  # type: ignore[method-assign]
        core._want_connected = True

        task = asyncio.create_task(
            core._stream_loop("127.0.0.1", self.server.port, is_self_view=False, gen=core._session_gen, connect_reason="manual")
        )

        # Wait for active session and at least one decoded frame.
        client_id = None
        try:
            for _ in range(60):
                active = self.server.get_host_state()["active_sessions"]
                if active and core._state.fps > 0:
                    client_id = active[0]["client_id"]
                    break
                await asyncio.sleep(0.05)
            self.assertIsNotNone(client_id)

            # Host clicks "Отключить".
            self.server.disconnect_client(int(client_id))  # type: ignore[arg-type]
            await asyncio.wait_for(task, timeout=3.0)
        finally:
            if not task.done():
                core._want_connected = False
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        self.assertFalse(core._want_connected)
        self.assertEqual(core._state.status, "ended")
        self.assertIn("завершена", core._state.error_message.lower())
        self.assertEqual(core._state.fps, 0.0)
        self.assertEqual(core._state.ping_ms, 0.0)
        self.assertEqual(core._state.width, 0)
        self.assertEqual(core._state.monitors, [])
        self.assertTrue(any(e.get("type") == "clear_frame" for e in events))

        # Wait and confirm trusted client does NOT reconnect after host disconnect.
        await asyncio.sleep(0.3)
        self.assertEqual(self.server.get_host_state()["active_sessions"], [])

    async def test_client_manual_disconnect_cancels_stream_and_clears(self) -> None:
        self.peer_store.set_trust("win-3", minutes=60, device_name="TrustedWin3", ip="127.0.0.1")
        viewer_cfg = ScreenPeekConfig(device_id="win-3", device_name="TrustedWin3", port=0)
        core = ViewerCore(viewer_cfg)
        events: list[dict[str, object]] = []
        core._broadcast_ui_json = lambda payload: events.append(payload)  # type: ignore[method-assign]

        core._session_gen += 1
        await core._connect_async("127.0.0.1", self.server.port, is_self_view=False, gen=core._session_gen)
        for _ in range(40):
            if self.server.get_host_state()["active_sessions"]:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(self.server.get_host_state()["active_sessions"])

        core._want_connected = False
        core._session_gen += 1
        await core._disconnect_async(reason="client_disconnect")
        await asyncio.sleep(0.2)

        self.assertEqual(core._state.status, "disconnected")
        self.assertEqual(self.server.get_host_state()["active_sessions"], [])
        self.assertTrue(any(e.get("type") == "clear_frame" for e in events))

    async def test_transient_drop_on_approved_trusted_session_reconnects(self) -> None:
        self.peer_store.set_trust("win-4", minutes=60, device_name="TrustedWin4", ip="127.0.0.1")
        viewer_cfg = ScreenPeekConfig(device_id="win-4", device_name="TrustedWin4", port=0)
        core = ViewerCore(viewer_cfg)
        core._want_connected = True
        core._session_gen += 1
        gen = core._session_gen

        task = asyncio.create_task(
            core._stream_loop("127.0.0.1", self.server.port, is_self_view=False, gen=gen, connect_reason="manual")
        )
        try:
            # Wait for first approved session.
            first_sid = ""
            for _ in range(40):
                active = self.server.get_host_state()["active_sessions"]
                if active:
                    first_sid = active[0]["session_id"]
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(first_sid)

            # Simulate raw transient socket drop (no "rejected" control frame).
            with self.server._clients_lock:
                sess = next(iter(self.server._clients.values()))
            await sess.ws.close(code=1006)

            # Trusted client must automatically re-establish a new session.
            second_sid = ""
            for _ in range(80):
                active = self.server.get_host_state()["active_sessions"]
                if active and active[0]["session_id"] != first_sid:
                    second_sid = active[0]["session_id"]
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(second_sid, "expected auto-reconnect after transient drop on approved trusted session")
        finally:
            core._want_connected = False
            core._session_gen += 1
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def test_duplicate_pending_requests_are_superseded(self) -> None:
        url = f"ws://127.0.0.1:{self.server.port}/stream"
        async with aiohttp.ClientSession() as session:
            ws1 = await session.ws_connect(url)
            ws2 = None
            try:
                await ws1.send_str(encode_control_message("hello", {
                    "request_id": "req-dup-1",
                    "device_id": "dup-dev",
                    "device_name": "DupClient",
                }))
                msg1 = json.loads((await asyncio.wait_for(ws1.receive(), timeout=2.0)).data)
                self.assertEqual(msg1["type"], "awaiting_approval")

                ws2 = await session.ws_connect(url)
                await ws2.send_str(encode_control_message("hello", {
                    "request_id": "req-dup-2",
                    "device_id": "dup-dev",
                    "device_name": "DupClient",
                }))
                msg2 = json.loads((await asyncio.wait_for(ws2.receive(), timeout=2.0)).data)
                self.assertEqual(msg2["type"], "awaiting_approval")

                # Only one pending request should exist for dup-dev.
                pending = self.server.get_host_state()["pending_requests"]
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["request_id"], "req-dup-2")

                # Old request received superseded rejection.
                old_reply = json.loads((await asyncio.wait_for(ws1.receive(), timeout=2.0)).data)
                self.assertEqual(old_reply["type"], "rejected")
                self.assertEqual(old_reply["reason"], "superseded")
            finally:
                await ws1.close()
                if ws2 is not None:
                    await ws2.close()


if __name__ == "__main__":
    unittest.main()
