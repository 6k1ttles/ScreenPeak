"""pywebview viewer client, loopback UI bridge, and encrypted WebSocket receiver.

Architecture:
- ``StreamClient`` connects directly to the remote ScreenPeek server using
  HTTP ``Authorization: Bearer <token>`` and decrypts AES-256-GCM frames in
  Python via ``screenpeek.crypto`` (so the shared secret never enters JS).
- ``LocalUIBridge`` serves ``screenpeek/ui/`` strictly on ``127.0.0.1:0`` and
  pushes decrypted binary JPEG frames to ``<canvas>`` over a session-token
  protected loopback WebSocket (with drop-oldest backpressure).
- On Windows/Linux, ``pywebview`` runs on the main thread while ``pystray`` runs
  in a daemon thread.
- On macOS, ``pystray`` owns the main thread and ``pywebview`` runs inside a
  spawned child process (both with ``NSApplicationActivationPolicyAccessory``)
  controlled through a lightweight IPC queue to avoid Cocoa threading conflicts.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import multiprocessing
import os
import platform
import queue as stdlib_queue
import secrets
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import aiohttp
from aiohttp import WSMsgType, web

from . import __version__
from .config import (
    ScreenPeekConfig,
    format_hotkey_display,
    generate_shared_secret,
    load_config,
    save_config,
)
from .logging_setup import get_log_path, open_log_file, setup_logging
from .crypto import SecurityContext, derive_session_cipher, generate_ephemeral_keypair
from .discovery import PeerInfo
from .protocol import (
    MessageType,
    ProtocolError,
    decode_binary_frame,
    decode_control_message,
    encode_control_message,
)
from .permissions import (
    PermissionWatcher,
    open_screen_recording_settings as _open_screen_recording_settings,
    reset_and_request_screen_recording as _reset_and_request_screen_recording,
)
from .tray import set_macos_accessory_policy
from .updater import (
    ReleaseInfo,
    UpdateCheckResult,
    check_latest_release_sync,
    download_and_apply_update_sync,
)

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parent / "ui"

# Compact 12-byte header sent to the local loopback WebView canvas socket:
#   width(u16), height(u16), monitor_idx(u8), flags(u8), encode_ms_x10(u16), seq(u32)
LOCAL_FRAME_HEADER = struct.Struct("!HHBBHI")


@dataclass
class LocalPendingFrame:
    packet: bytes
    is_keepalive: bool


class LocalFrameSlot:
    """Single-slot mailbox ensuring the WebView always receives the freshest frame."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._lock = threading.Lock()
        self._item: LocalPendingFrame | None = None
        self._event = asyncio.Event()

    def put(self, item: LocalPendingFrame) -> None:
        with self._lock:
            if (
                item.is_keepalive
                and self._item is not None
                and not self._item.is_keepalive
            ):
                return
            self._item = item
        self._loop.call_soon_threadsafe(self._event.set)

    async def get(self, timeout: float = 0.5) -> LocalPendingFrame | None:
        while True:
            with self._lock:
                if self._item is not None:
                    item = self._item
                    self._item = None
                    self._event.clear()
                    return item
                self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return None

    def clear(self) -> None:
        with self._lock:
            self._item = None
            self._event.clear()


def should_auto_reconnect(
    *,
    want_connected: bool,
    was_approved: bool,
    rejected: bool,
    disconnect_reason: str,
    gen: int,
    current_gen: int,
) -> bool:
    """Strict reconnect policy: only recover an already-approved session on transient drops.

    Trust grants permission to connect without prompting — it never instructs the
    client to connect automatically on launch, discovery, decline, block, or
    intentional disconnect by either side.
    """
    if not want_connected or not was_approved or rejected:
        return False
    if gen != current_gen:
        return False
    return disconnect_reason in ("network_loss", "unexpected_close")


def is_parent_alive(expected_parent_pid: int) -> bool:
    """Return False when the spawning parent process has exited (POSIX reparenting)."""
    if expected_parent_pid <= 0:
        return True
    try:
        cur_ppid = os.getppid()
        if cur_ppid != expected_parent_pid:
            return False
        if sys.platform != "win32":
            os.kill(expected_parent_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


@dataclass
class ViewerRuntimeState:
    status: str = "disconnected"  # disconnected | connecting | awaiting_approval | connected | paused | ended | error
    target_host: str = ""
    target_port: int = 0
    peer_name: str = ""
    peer_platform: str = ""
    encrypted: bool = False
    capture_backend: str = ""
    encoder_backend: str = ""
    fps: float = 0.0
    capture_fps: float = 0.0
    ping_ms: float = 0.0
    encode_ms: float = 0.0
    bitrate_mbps: float = 0.0
    width: int = 0
    height: int = 0
    monitor_idx: int = 0
    monitors: list[dict[str, Any]] = field(default_factory=list)
    dropped_frames: int = 0
    is_static: bool = False
    paused: bool = False
    error_message: str = ""
    is_self_view: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "target_host": self.target_host,
            "target_port": self.target_port,
            "peer_name": self.peer_name,
            "peer_platform": self.peer_platform,
            "encrypted": self.encrypted,
            "capture_backend": self.capture_backend,
            "encoder_backend": self.encoder_backend,
            "fps": round(self.fps, 1),
            "capture_fps": round(self.capture_fps, 1),
            "ping_ms": round(self.ping_ms, 1),
            "encode_ms": round(self.encode_ms, 1),
            "bitrate_mbps": round(self.bitrate_mbps, 2),
            "width": self.width,
            "height": self.height,
            "monitor_idx": self.monitor_idx,
            "monitors": self.monitors,
            "dropped_frames": self.dropped_frames,
            "is_static": self.is_static,
            "paused": self.paused,
            "error_message": self.error_message,
            "is_self_view": self.is_self_view,
        }


class ViewerCore:
    """Async streaming client + loopback UI HTTP/WS bridge (independent of pywebview)."""

    def __init__(
        self,
        config: ScreenPeekConfig,
        *,
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
        debug_perf: bool = False,
    ) -> None:
        self._config = config
        self._debug_perf = bool(debug_perf)
        self._security = SecurityContext(config.shared_secret)
        self._on_state_change = on_state_change
        self._peers: list[dict[str, Any]] = []
        self._host_state: dict[str, Any] = {
            "pending_requests": [],
            "active_sessions": [],
            "devices": [],
        }
        self._state = ViewerRuntimeState(monitor_idx=config.selected_monitor)
        self._state_lock = threading.Lock()

        self._session_id = secrets.token_urlsafe(24)
        self._bridge_port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

        self._ui_sockets: dict[int, tuple[web.WebSocketResponse, LocalFrameSlot]] = {}
        self._ui_socket_lock = threading.Lock()
        self._next_ui_id = 1

        self._stream_task: asyncio.Task[None] | None = None
        self._remote_ws: aiohttp.ClientWebSocketResponse | None = None
        self._active_target: tuple[str, int, bool] | None = None
        self._want_connected = False
        self._session_gen = 0
        self._active_session_id = ""
        self._disconnect_reason = ""
        self._ping_seq = 0
        self._pending_pings: dict[int, float] = {}

    @property
    def bridge_port(self) -> int:
        return self._bridge_port

    def viewer_url(self) -> str:
        return f"http://127.0.0.1:{self._bridge_port}/viewer.html?sid={self._session_id}"

    def settings_url(self) -> str:
        return f"http://127.0.0.1:{self._bridge_port}/settings.html?sid={self._session_id}"

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="screenpeek-viewer-bridge", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise RuntimeError("Local UI bridge failed to start within timeout")

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), loop)
            try:
                fut.result(timeout=4.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._start_bridge_async())
            self._ready.set()
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    async def _start_bridge_async(self) -> None:
        app = web.Application()
        app.router.add_get("/local-stream", self._handle_local_stream)
        app.router.add_get("/{filename}", self._handle_static_file)
        app.router.add_get("/", self._handle_index)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="127.0.0.1", port=0)
        await self._site.start()

        server = getattr(self._site, "_server", None)
        if server and getattr(server, "sockets", None):
            self._bridge_port = int(server.sockets[0].getsockname()[1])
        logger.debug("Local UI bridge listening on http://127.0.0.1:%d", self._bridge_port)

    async def _shutdown_async(self) -> None:
        await self._disconnect_async()
        with self._ui_socket_lock:
            sockets = list(self._ui_sockets.values())
            self._ui_sockets.clear()
        for ws, _ in sockets:
            try:
                await ws.close()
            except Exception:
                pass
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        sid = request.query.get("sid", "")
        raise web.HTTPFound(f"/viewer.html?sid={sid}")

    async def _handle_static_file(self, request: web.Request) -> web.StreamResponse:
        filename = request.match_info["filename"]
        # Prevent path traversal and restrict to ui/ directory files.
        allowed = {"viewer.html", "viewer.css", "viewer.js", "settings.html", "settings.css", "settings.js"}
        if filename not in allowed:
            return web.Response(status=404, text="Not found")
        path = UI_DIR / filename
        if not path.is_file():
            return web.Response(status=404, text="Missing UI asset")
        return web.FileResponse(path)

    async def _handle_local_stream(self, request: web.Request) -> web.StreamResponse:
        sid = request.query.get("sid", "")
        if not hmac.compare_digest(sid, self._session_id):
            return web.Response(status=403, text="Forbidden")

        assert self._loop is not None
        ws = web.WebSocketResponse(max_msg_size=256 * 1024)
        await ws.prepare(request)

        slot = LocalFrameSlot(self._loop)
        with self._ui_socket_lock:
            ui_id = self._next_ui_id
            self._next_ui_id += 1
            self._ui_sockets[ui_id] = (ws, slot)

        sender = asyncio.create_task(self._local_ui_sender(ws, slot))
        # Immediately push initial snapshot.
        await self._send_json_safe(ws, {"type": "state", "state": self.get_state()})
        await self._send_json_safe(ws, {"type": "peers", "peers": self._peers})
        await self._send_json_safe(ws, {"type": "host_state", "host_state": self._host_state})

        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            sender.cancel()
            try:
                await sender
            except (asyncio.CancelledError, Exception):
                pass
            with self._ui_socket_lock:
                self._ui_sockets.pop(ui_id, None)
        return ws

    async def _local_ui_sender(self, ws: web.WebSocketResponse, slot: LocalFrameSlot) -> None:
        try:
            while not ws.closed:
                item = await slot.get(timeout=0.5)
                if item is None or ws.closed:
                    continue
                await ws.send_bytes(item.packet)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _send_json_safe(self, ws: web.WebSocketResponse, payload: dict[str, Any]) -> None:
        if ws.closed:
            return
        try:
            await ws.send_str(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
        except Exception:
            pass

    def _broadcast_ui_json(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        with self._ui_socket_lock:
            targets = [ws for ws, _ in self._ui_sockets.values() if not ws.closed]
        if not targets:
            return

        async def _send_all() -> None:
            for ws in targets:
                await self._send_json_safe(ws, payload)

        loop.call_soon_threadsafe(lambda: asyncio.create_task(_send_all()))

    def _broadcast_local_frame(self, packet: bytes, *, is_keepalive: bool = False) -> None:
        item = LocalPendingFrame(packet=packet, is_keepalive=is_keepalive)
        with self._ui_socket_lock:
            slots = [slot for ws, slot in self._ui_sockets.values() if not ws.closed]
        for slot in slots:
            slot.put(item)

    def _clear_local_frames(self) -> None:
        with self._ui_socket_lock:
            slots = [slot for _ws, slot in self._ui_sockets.values()]
        for slot in slots:
            slot.clear()
        self._broadcast_ui_json({"type": "clear_frame"})

    def _reset_stream_metrics_locked(self) -> None:
        self._state.fps = 0.0
        self._state.capture_fps = 0.0
        self._state.ping_ms = 0.0
        self._state.encode_ms = 0.0
        self._state.bitrate_mbps = 0.0
        self._state.width = 0
        self._state.height = 0
        self._state.dropped_frames = 0
        self._state.is_static = False
        self._state.paused = False
        self._state.encrypted = False
        self._state.capture_backend = ""
        self._state.encoder_backend = ""
        self._state.monitors = []
        self._state.peer_platform = ""
        self._pending_pings.clear()

    def _clear_session_and_emit(
        self,
        *,
        status: str,
        message: str = "",
        keep_peer_name: bool = False,
    ) -> None:
        self._clear_local_frames()
        with self._state_lock:
            self._reset_stream_metrics_locked()
            self._state.status = status
            self._state.error_message = message
            if not keep_peer_name:
                self._state.peer_name = ""
                self._state.is_self_view = False
        self._emit_state()

    def _emit_state(self) -> None:
        snapshot = self.get_state()
        self._broadcast_ui_json({"type": "state", "state": snapshot})
        if self._on_state_change is not None:
            try:
                self._on_state_change(snapshot)
            except Exception:
                pass

    def get_state(self) -> dict[str, Any]:
        with self._state_lock:
            data = self._state.to_dict()
        data["hotkey_display"] = format_hotkey_display(self._config.hotkey)
        data["fingerprint"] = self._security.fingerprint
        data["device_name"] = self._config.device_name
        data["corner_radius"] = self._config.window_corner_radius
        data["opacity"] = self._config.viewer_opacity
        data["hud_pinned"] = self._config.hud_pinned
        data["enable_encryption"] = self._config.enable_encryption
        data["version"] = __version__
        data["peers"] = list(self._peers)
        data["host_state"] = dict(self._host_state)
        return data

    def set_peers(self, peers: list[PeerInfo] | list[dict[str, Any]]) -> None:
        normalized: list[dict[str, Any]] = []
        for p in peers:
            normalized.append(p.to_dict() if hasattr(p, "to_dict") else dict(p))
        self._peers = normalized
        self._broadcast_ui_json({"type": "peers", "peers": normalized})

    def set_host_state(self, host_state: dict[str, Any]) -> None:
        self._host_state = dict(host_state or {})
        self._broadcast_ui_json({"type": "host_state", "host_state": self._host_state})

    def update_config(self, config: ScreenPeekConfig) -> None:
        secret_changed = config.shared_secret != self._config.shared_secret
        self._config = config
        if secret_changed:
            self._security = SecurityContext(config.shared_secret)
        # Live-push encoding settings if currently connected.
        if self._remote_ws is not None and not self._remote_ws.closed and self._loop is not None:
            payload = {
                "target_fps": config.target_fps,
                "jpeg_quality": config.jpeg_quality,
                "scale": config.scale,
                "monitor_idx": config.selected_monitor,
            }
            asyncio.run_coroutine_threadsafe(
                self._send_remote_control("configure", payload), self._loop
            )
        self._emit_state()

    def connect(self, host: str, port: int, *, is_self_view: bool = False, reason: str = "manual") -> None:
        self._active_target = (host, int(port), is_self_view)
        self._want_connected = True
        self._session_gen += 1
        gen = self._session_gen
        logger.info("Viewer connect requested: target=%s:%d self=%s reason=%s gen=%d", host, int(port), is_self_view, reason, gen)
        loop = self._loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._connect_async(host, int(port), is_self_view=is_self_view, gen=gen, connect_reason=reason), loop
            )

    def reconnect_last(self) -> None:
        target = self._active_target
        if target is not None:
            self.connect(target[0], target[1], is_self_view=target[2], reason="manual")

    def disconnect(self, *, reason: str = "client_disconnect") -> None:
        self._want_connected = False
        self._disconnect_reason = reason
        self._session_gen += 1
        logger.info("Viewer disconnect requested: reason=%s gen=%d prev_session=%s", reason, self._session_gen, self._active_session_id or "-")
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._disconnect_async(reason=reason), loop)
            try:
                fut.result(timeout=2.0)
            except Exception:
                pass

    def toggle_pause(self) -> bool:
        with self._state_lock:
            new_paused = not self._state.paused
            self._state.paused = new_paused
            if new_paused:
                self._state.status = "paused"
            elif self._remote_ws is not None and not self._remote_ws.closed:
                self._state.status = "connected"
        if self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._send_remote_control("pause" if new_paused else "resume"), self._loop
            )
        self._emit_state()
        return new_paused

    def select_monitor(self, monitor_idx: int) -> None:
        idx = max(0, min(31, int(monitor_idx)))
        with self._state_lock:
            self._state.monitor_idx = idx
        self._config.selected_monitor = idx
        if self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._send_remote_control("configure", {"monitor_idx": idx}), self._loop
            )
        self._emit_state()

    async def _send_remote_control(self, msg_type: str, payload: dict[str, Any] | None = None) -> None:
        ws = self._remote_ws
        if ws is None or ws.closed:
            return
        try:
            await ws.send_str(encode_control_message(msg_type, payload))
        except Exception:
            pass

    async def _disconnect_async(self, *, reason: str = "client_disconnect", emit_state: bool = True) -> None:
        self._disconnect_reason = reason
        task = self._stream_task
        self._stream_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        ws = self._remote_ws
        self._remote_ws = None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        self._active_session_id = ""
        if emit_state:
            self._clear_session_and_emit(status="disconnected", message="", keep_peer_name=False)
        else:
            self._clear_local_frames()
            with self._state_lock:
                self._reset_stream_metrics_locked()

    async def _connect_async(
        self,
        host: str,
        port: int,
        *,
        is_self_view: bool = False,
        gen: int | None = None,
        connect_reason: str = "manual",
    ) -> None:
        if gen is not None and gen != self._session_gen:
            return
        active_gen = self._session_gen if gen is None else gen
        await self._disconnect_async(reason="replaced", emit_state=False)
        if active_gen != self._session_gen:
            return
        self._want_connected = True
        self._disconnect_reason = ""
        with self._state_lock:
            self._reset_stream_metrics_locked()
            self._state.status = "connecting"
            self._state.target_host = host
            self._state.target_port = port
            self._state.peer_name = "Этот экран (локально)" if is_self_view else f"{host}:{port}"
            self._state.is_self_view = is_self_view
            self._state.error_message = ""
        self._emit_state()
        self._stream_task = asyncio.create_task(
            self._stream_loop(
                host,
                port,
                is_self_view=is_self_view,
                gen=active_gen,
                connect_reason=connect_reason,
            )
        )

    async def _stream_loop(
        self,
        host: str,
        port: int,
        *,
        is_self_view: bool,
        gen: int | None = None,
        connect_reason: str = "manual",
    ) -> None:
        my_gen = self._session_gen if gen is None else gen
        url = f"ws://{host}:{port}/stream"
        headers = self._security.authenticator.authorization_header()
        reconnect_attempt = 0
        next_reason = connect_reason
        prev_close_reason = ""

        while self._want_connected and my_gen == self._session_gen:
            request_id = secrets.token_hex(6)
            client_priv, client_pub = generate_ephemeral_keypair()
            cipher_box: dict[str, Any] = {"cipher": None}
            frame_times: deque[float] = deque(maxlen=120)
            byte_samples: deque[tuple[float, int]] = deque(maxlen=180)
            last_ui_push = 0.0
            ping_task: asyncio.Task[None] | None = None
            rejected = False
            rejected_reason = ""
            rejected_message = ""
            was_approved = False
            close_reason = "unexpected_close"

            logger.info(
                "Opening stream: target=%s:%d req=%s reason=%s attempt=%d prev_reason=%s gen=%d",
                host,
                port,
                request_id,
                next_reason,
                reconnect_attempt,
                prev_close_reason or "-",
                my_gen,
            )

            try:
                # Never set total timeout on a WebSocket stream (it kills waiting/active sessions).
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=5.0, sock_read=None)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(
                        url,
                        headers=headers,
                        heartbeat=15.0,
                        max_msg_size=16 * 1024 * 1024,
                    ) as ws:
                        if my_gen != self._session_gen or not self._want_connected:
                            close_reason = "cancel"
                            break
                        self._remote_ws = ws
                        await self._send_remote_control(
                            "hello",
                            {
                                "request_id": request_id,
                                "connect_reason": next_reason,
                                "reconnect_attempt": reconnect_attempt,
                                "device_id": self._config.device_id,
                                "device_name": self._config.device_name,
                                "platform": platform.system().lower(),
                                "client_pub": client_pub,
                                "monitor_idx": self._state.monitor_idx,
                                "target_fps": self._config.target_fps,
                                "jpeg_quality": self._config.jpeg_quality,
                                "scale": self._config.scale,
                            },
                        )

                        async for msg in ws:
                            if my_gen != self._session_gen:
                                close_reason = "cancel"
                                break
                            if msg.type == WSMsgType.TEXT:
                                mtype, payload = self._handle_server_control(
                                    msg.data, client_priv=client_priv, cipher_box=cipher_box
                                )
                                if mtype == "welcome":
                                    was_approved = True
                                    reconnect_attempt = 0
                                    self._active_session_id = str(payload.get("session_id") or request_id)
                                    logger.info(
                                        "Stream approved: target=%s:%d req=%s session=%s",
                                        host,
                                        port,
                                        request_id,
                                        self._active_session_id,
                                    )
                                    if ping_task is None:
                                        ping_task = asyncio.create_task(self._ping_loop(ws))
                                elif mtype == "rejected":
                                    rejected = True
                                    rejected_reason = str(payload.get("reason") or "declined")
                                    rejected_message = str(payload.get("message") or "")
                                    close_reason = rejected_reason
                                    self._want_connected = False
                                    logger.info(
                                        "Stream rejected: target=%s:%d req=%s session=%s reason=%s msg=%r",
                                        host,
                                        port,
                                        request_id,
                                        self._active_session_id or "-",
                                        rejected_reason,
                                        rejected_message,
                                    )
                                    break
                                continue

                            if msg.type == WSMsgType.BINARY:
                                raw = msg.data
                                dec_start = time.perf_counter()
                                try:
                                    frame = decode_binary_frame(raw, cipher=cipher_box["cipher"])
                                except ProtocolError as exc:
                                    with self._state_lock:
                                        self._state.status = "error"
                                        self._state.error_message = f"Ошибка расшифровки/протокола: {exc}"
                                    self._emit_state()
                                    continue
                                dec_ms = (time.perf_counter() - dec_start) * 1000.0

                                hdr = frame.header
                                now_mono = time.monotonic()

                                if hdr.msg_type == MessageType.VIDEO_KEEPALIVE:
                                    with self._state_lock:
                                        self._state.is_static = True
                                        self._state.width = hdr.width or self._state.width
                                        self._state.height = hdr.height or self._state.height
                                    if now_mono - last_ui_push >= 0.15:
                                        self._emit_state()
                                        last_ui_push = now_mono
                                    continue

                                if hdr.msg_type == MessageType.VIDEO_FRAME and frame.payload:
                                    if my_gen != self._session_gen or not self._want_connected:
                                        break
                                    frame_times.append(now_mono)
                                    byte_samples.append((now_mono, len(raw)))
                                    cutoff = now_mono - 1.0
                                    while frame_times and frame_times[0] < cutoff:
                                        frame_times.popleft()
                                    while byte_samples and byte_samples[0][0] < cutoff:
                                        byte_samples.popleft()
                                    total_bytes = sum(b for _, b in byte_samples)

                                    br_start = time.perf_counter()
                                    local_hdr = LOCAL_FRAME_HEADER.pack(
                                        hdr.width & 0xFFFF,
                                        hdr.height & 0xFFFF,
                                        hdr.monitor_idx & 0xFF,
                                        hdr.flags & 0xFF,
                                        max(0, min(65535, int(round(hdr.encode_ms * 10.0)))),
                                        hdr.seq & 0xFFFFFFFF,
                                    )
                                    self._broadcast_local_frame(local_hdr + frame.payload, is_keepalive=False)
                                    br_ms = (time.perf_counter() - br_start) * 1000.0

                                    with self._state_lock:
                                        self._state.status = "paused" if self._state.paused else "connected"
                                        self._state.width = hdr.width
                                        self._state.height = hdr.height
                                        self._state.monitor_idx = hdr.monitor_idx
                                        self._state.encode_ms = hdr.encode_ms
                                        self._state.encrypted = hdr.encrypted
                                        self._state.is_static = False
                                        self._state.fps = float(len(frame_times))
                                        self._state.bitrate_mbps = (total_bytes * 8.0) / 1_000_000.0
                                        self._state.error_message = ""
                                        self._state.is_self_view = is_self_view
                                        cur_ping = self._state.ping_ms
                                        cur_mbps = self._state.bitrate_mbps

                                    if self._debug_perf:
                                        logger.debug(
                                            "[PERF rx] fps=%.1f decrypt=%.2fms bridge=%.2fms ping=%.1fms enc=%.2fms %.2fMbps",
                                            len(frame_times),
                                            dec_ms,
                                            br_ms,
                                            cur_ping,
                                            hdr.encode_ms,
                                            cur_mbps,
                                        )

                                    if now_mono - last_ui_push >= 0.15:
                                        self._emit_state()
                                        last_ui_push = now_mono
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                                close_reason = "unexpected_close"
                                break

            except asyncio.CancelledError:
                close_reason = "cancel"
                logger.info("Stream task cancelled: req=%s session=%s gen=%d", request_id, self._active_session_id or "-", my_gen)
                raise
            except aiohttp.WSServerHandshakeError as exc:
                close_reason = "http_error"
                err = (
                    "Ошибка авторизации — проверьте настройки доступа на принимающем ПК."
                    if exc.status == 401
                    else f"Ошибка подключения (HTTP {exc.status})"
                )
                self._want_connected = False
                self._clear_session_and_emit(status="error", message=err, keep_peer_name=True)
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                close_reason = "network_loss"
                logger.info(
                    "Stream network error: target=%s:%d req=%s session=%s approved=%s err=%s",
                    host,
                    port,
                    request_id,
                    self._active_session_id or "-",
                    was_approved,
                    exc,
                )
                if not was_approved and my_gen == self._session_gen and self._want_connected:
                    self._want_connected = False
                    self._clear_session_and_emit(
                        status="error",
                        message=f"Не удалось подключиться: {exc}",
                        keep_peer_name=True,
                    )
                    break
            except Exception as exc:
                close_reason = "network_loss"
                logger.warning("Unexpected stream error (req=%s approved=%s): %s", request_id, was_approved, exc)
                if not was_approved and my_gen == self._session_gen and self._want_connected:
                    self._want_connected = False
                    self._clear_session_and_emit(
                        status="error",
                        message=f"Ошибка подключения: {exc}",
                        keep_peer_name=True,
                    )
                    break
            finally:
                if ping_task is not None:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if self._remote_ws is not None:
                    self._remote_ws = None

            if rejected:
                if my_gen == self._session_gen:
                    if rejected_reason == "superseded":
                        pass
                    elif rejected_reason == "host_disconnect":
                        self._clear_session_and_emit(
                            status="ended",
                            message=rejected_message or "Сессия завершена принимающим компьютером.",
                            keep_peer_name=True,
                        )
                    elif rejected_reason == "blocked":
                        self._clear_session_and_emit(
                            status="error",
                            message=rejected_message or "Устройство заблокировано принимающим компьютером.",
                            keep_peer_name=True,
                        )
                    elif rejected_reason in ("declined", "approval_timeout"):
                        self._clear_session_and_emit(
                            status="ended",
                            message=rejected_message or "Запрос на подключение отклонён.",
                            keep_peer_name=True,
                        )
                    else:
                        self._clear_session_and_emit(
                            status="ended",
                            message=rejected_message or "Подключение завершено.",
                            keep_peer_name=True,
                        )
                self._active_session_id = ""
                break

            if not should_auto_reconnect(
                want_connected=self._want_connected,
                was_approved=was_approved,
                rejected=rejected,
                disconnect_reason=close_reason,
                gen=my_gen,
                current_gen=self._session_gen,
            ):
                logger.info(
                    "Not reconnecting: target=%s:%d req=%s session=%s reason=%s approved=%s want=%s gen=%d/%d",
                    host,
                    port,
                    request_id,
                    self._active_session_id or "-",
                    close_reason,
                    was_approved,
                    self._want_connected,
                    my_gen,
                    self._session_gen,
                )
                self._want_connected = False
                if my_gen == self._session_gen:
                    if not was_approved and close_reason in ("unexpected_close", "network_loss"):
                        self._clear_session_and_emit(
                            status="ended",
                            message="Подключение закрыто до подтверждения.",
                            keep_peer_name=True,
                        )
                    elif self._state.status not in ("error", "ended"):
                        self._clear_session_and_emit(status="disconnected", message="", keep_peer_name=False)
                self._active_session_id = ""
                break

            # Only transient drops of an already-approved session auto-reconnect.
            reconnect_attempt += 1
            prev_close_reason = close_reason
            next_reason = "reconnect"
            delay = min(4.0, 1.0 + reconnect_attempt * 0.5)
            logger.info(
                "Scheduling reconnect #%d in %.1fs (target=%s:%d session=%s prev_reason=%s gen=%d)",
                reconnect_attempt,
                delay,
                host,
                port,
                self._active_session_id or "-",
                prev_close_reason,
                my_gen,
            )
            self._clear_session_and_emit(
                status="connecting",
                message="Восстановление связи…",
                keep_peer_name=True,
            )
            await asyncio.sleep(delay)

        if my_gen == self._session_gen and not self._want_connected and self._state.status not in ("error", "ended", "disconnected"):
            self._clear_session_and_emit(status="disconnected", message="", keep_peer_name=False)

    async def _ping_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            while not ws.closed:
                self._ping_seq += 1
                pid = self._ping_seq
                self._pending_pings[pid] = time.perf_counter()
                # Prevent unbounded growth if a pong is lost.
                if len(self._pending_pings) > 16:
                    oldest = min(self._pending_pings.keys())
                    self._pending_pings.pop(oldest, None)
                await ws.send_str(encode_control_message("ping", {"id": pid, "t": time.time_ns() // 1000}))
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    def _handle_server_control(
        self,
        raw_text: str,
        *,
        client_priv: Any = None,
        cipher_box: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        try:
            msg = decode_control_message(raw_text)
        except ProtocolError:
            return "", {}
        mtype = str(msg["type"])
        if mtype == "awaiting_approval":
            with self._state_lock:
                self._state.status = "awaiting_approval"
                self._state.peer_name = str(msg.get("device_name") or self._state.peer_name)
                self._state.error_message = ""
            self._emit_state()
        elif mtype == "rejected":
            # Final status/clear is applied in _stream_loop based on reason.
            pass
        elif mtype == "welcome":
            if cipher_box is not None and client_priv is not None and msg.get("server_pub"):
                try:
                    cipher_box["cipher"] = derive_session_cipher(client_priv, str(msg["server_pub"]))
                except Exception as exc:
                    with self._state_lock:
                        self._state.status = "error"
                        self._state.error_message = f"Ошибка шифрования сессии: {exc}"
                    self._emit_state()
                    return mtype, msg
            elif cipher_box is not None and msg.get("encrypted"):
                cipher_box["cipher"] = self._security.create_cipher()

            with self._state_lock:
                self._state.status = "connected"
                self._state.peer_name = str(msg.get("device_name") or self._state.peer_name)
                self._state.peer_platform = str(msg.get("platform") or "")
                self._state.encrypted = bool(msg.get("encrypted", False))
                self._state.capture_backend = str(msg.get("capture_backend") or "")
                self._state.encoder_backend = str(msg.get("encoder_backend") or "")
                self._state.monitors = list(msg.get("monitors") or [])
                self._state.error_message = ""
                if msg.get("error"):
                    self._state.error_message = str(msg["error"])
            self._emit_state()
        elif mtype == "monitors":
            with self._state_lock:
                self._state.monitors = list(msg.get("monitors") or [])
                if msg.get("capture_backend"):
                    self._state.capture_backend = str(msg["capture_backend"])
            self._emit_state()
        elif mtype == "pong":
            pid = msg.get("id")
            sent_at = self._pending_pings.pop(pid, None)
            with self._state_lock:
                if sent_at is not None:
                    self._state.ping_ms = (time.perf_counter() - sent_at) * 1000.0
                if "capture_fps" in msg:
                    self._state.capture_fps = float(msg["capture_fps"])
                if "dropped_frames" in msg:
                    self._state.dropped_frames = int(msg["dropped_frames"])
                if "encode_ms" in msg:
                    self._state.encode_ms = float(msg["encode_ms"])
            self._emit_state()
        elif mtype == "error":
            with self._state_lock:
                self._state.error_message = str(msg.get("message") or msg.get("code") or "Ошибка сервера")
            self._emit_state()
        return mtype, msg


class ViewerJsApi:
    """JavaScript API bridge exposed via pywebview (never exposes remote auth token)."""

    def __init__(self, manager: "ViewerWindowManager") -> None:
        self._manager = manager

    def get_state(self) -> dict[str, Any]:
        return self._manager.core.get_state()

    def get_peers(self) -> list[dict[str, Any]]:
        return self._manager.core.get_state()["peers"]

    def connect_target(self, host: str, port: int, is_self_view: bool = False) -> dict[str, Any]:
        self._manager.connect(host, int(port), is_self_view=bool(is_self_view))
        return {"ok": True}

    def connect_self(self) -> dict[str, Any]:
        self._manager.connect_self()
        return {"ok": True}

    def disconnect(self) -> dict[str, Any]:
        self._manager.core.disconnect(reason="client_disconnect")
        return {"ok": True}

    def toggle_pause(self) -> dict[str, Any]:
        paused = self._manager.core.toggle_pause()
        return {"ok": True, "paused": paused}

    def select_monitor(self, monitor_idx: int) -> dict[str, Any]:
        self._manager.core.select_monitor(int(monitor_idx))
        return {"ok": True}

    def hide_viewer(self) -> dict[str, Any]:
        self._manager.hide()
        return {"ok": True}

    def open_settings(self) -> dict[str, Any]:
        self._manager.open_settings()
        return {"ok": True}

    def close_settings(self) -> dict[str, Any]:
        self._manager.close_settings()
        return {"ok": True}

    def get_config(self) -> dict[str, Any]:
        return self._manager.get_config_for_ui()

    def save_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self._manager.apply_config_patch(patch)

    def set_hud_pinned(self, pinned: bool) -> dict[str, Any]:
        return self._manager.apply_config_patch({"hud_pinned": bool(pinned)})

    def regenerate_secret(self) -> dict[str, Any]:
        return {"shared_secret": generate_shared_secret()}

    def resize_window(self, width: int, height: int) -> dict[str, Any]:
        self._manager.resize_viewer(int(width), int(height))
        return {"ok": True}

    def fit_aspect_ratio(self, frame_w: int, frame_h: int) -> dict[str, Any]:
        self._manager.fit_aspect_ratio(int(frame_w), int(frame_h))
        return {"ok": True}

    def get_permission_state(self) -> dict[str, Any]:
        return self._manager.get_permission_state()

    def check_screen_recording(self) -> dict[str, Any]:
        return self._manager.check_screen_recording()

    def reset_and_request_screen_recording(self) -> dict[str, Any]:
        return self._manager.reset_and_request_screen_recording()

    def open_screen_recording_settings(self) -> dict[str, Any]:
        return self._manager.open_screen_recording_settings()

    def get_log_path(self) -> dict[str, Any]:
        return {"ok": True, "path": str(get_log_path())}

    def open_log_file(self) -> dict[str, Any]:
        return open_log_file()

    def quit_app(self) -> dict[str, Any]:
        self._manager.request_quit()
        return {"ok": True}

    def get_update_state(self) -> dict[str, Any]:
        return self._manager.get_update_state()

    def check_for_updates(self) -> dict[str, Any]:
        return self._manager.check_for_updates()

    def install_update(self) -> dict[str, Any]:
        return self._manager.install_update()

    def get_host_state(self) -> dict[str, Any]:
        return self._manager.get_host_state()

    def approve_request(self, request_id: str, trust_minutes: float = 0) -> dict[str, Any]:
        return self._manager.dispatch_host_action(
            "approve_request", {"request_id": request_id, "trust_minutes": float(trust_minutes or 0)}
        )

    def decline_request(self, request_id: str) -> dict[str, Any]:
        return self._manager.dispatch_host_action("decline_request", {"request_id": request_id})

    def block_request(self, request_id: str, block_minutes: float = 60) -> dict[str, Any]:
        return self._manager.dispatch_host_action(
            "block_request", {"request_id": request_id, "block_minutes": float(block_minutes or 60)}
        )

    def disconnect_client(self, client_id: int) -> dict[str, Any]:
        return self._manager.dispatch_host_action("disconnect_client", {"client_id": int(client_id)})

    def disconnect_all_clients(self) -> dict[str, Any]:
        return self._manager.dispatch_host_action("disconnect_all", {})

    def block_device(self, device_id: str, minutes: float = 60) -> dict[str, Any]:
        return self._manager.dispatch_host_action(
            "block_device", {"device_id": device_id, "minutes": float(minutes or 60)}
        )

    def unblock_device(self, device_id: str) -> dict[str, Any]:
        return self._manager.dispatch_host_action("unblock_device", {"device_id": device_id})

    def clear_trust(self, device_id: str) -> dict[str, Any]:
        return self._manager.dispatch_host_action("clear_trust", {"device_id": device_id})

    def set_trust(self, device_id: str, minutes: float = 60) -> dict[str, Any]:
        return self._manager.dispatch_host_action(
            "set_trust", {"device_id": device_id, "minutes": float(minutes or 60)}
        )


class ViewerWindowManager:
    """Owns the pywebview viewer window, compact settings window, and ViewerCore."""

    def __init__(
        self,
        config: ScreenPeekConfig,
        *,
        config_path: Path | None = None,
        server_port_getter: Callable[[], int] | None = None,
        on_config_saved: Callable[[ScreenPeekConfig], None] | None = None,
        on_host_action: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_quit: Callable[[], None] | None = None,
        start_visible: bool = False,
        initial_target: tuple[str, int, bool] | None = None,
        parent_pid: int | None = None,
        debug: bool = False,
        debug_perf: bool = False,
    ) -> None:
        self._config = config
        self._config_path = config_path
        self._server_port_getter = server_port_getter or (lambda: config.port)
        self._on_config_saved = on_config_saved
        self._on_host_action = on_host_action
        self._on_quit = on_quit
        self._start_visible = start_visible
        self._initial_target = initial_target
        self._parent_pid = parent_pid
        self._debug = debug
        self._debug_perf = debug_perf

        self.core = ViewerCore(config, debug_perf=debug_perf)
        self._api = ViewerJsApi(self)
        self._viewer_window: Any = None
        self._settings_window: Any = None
        self._visible = False
        self._quitting = False
        self._last_target: tuple[str, int, bool] | None = initial_target
        self._webview_mod: Any = None
        self._settings_lock = threading.Lock()
        self._latest_release: ReleaseInfo | None = None
        self._last_update_state: dict[str, Any] = {
            "ok": True,
            "current_version": __version__,
            "update_available": False,
            "release": None,
            "error": "",
        }
        self._update_lock = threading.Lock()
        self._perm_watcher = PermissionWatcher(on_change=self._on_permission_changed)

    @property
    def visible(self) -> bool:
        return self._visible

    def _on_permission_changed(self, state: dict[str, Any]) -> None:
        self.core._broadcast_ui_json({"type": "permission", "permission": state})

    def get_permission_state(self) -> dict[str, Any]:
        return self._perm_watcher.current_state

    def check_screen_recording(self) -> dict[str, Any]:
        return self._perm_watcher.check_once(force_emit=True)

    def reset_and_request_screen_recording(self) -> dict[str, Any]:
        res = _reset_and_request_screen_recording()
        if res.get("granted"):
            self._perm_watcher.check_once(force_emit=True)
        else:
            self._perm_watcher.start_action_polling(attempts=10, interval_sec=2.0)
        return res

    def open_screen_recording_settings(self) -> dict[str, Any]:
        res = _open_screen_recording_settings()
        if res.get("ok"):
            self._perm_watcher.start_action_polling(attempts=10, interval_sec=2.0)
        return res

    def get_config_for_ui(self) -> dict[str, Any]:
        data = self._config.to_dict(redact_secret=False)
        data["hotkey_display"] = format_hotkey_display(self._config.hotkey)
        data["fingerprint"] = self.core._security.fingerprint
        data["platform"] = sys.platform
        data["version"] = __version__
        data["update_state"] = self.get_update_state()
        data["permission"] = self.get_permission_state()
        return data

    def get_update_state(self) -> dict[str, Any]:
        with self._update_lock:
            return dict(self._last_update_state)

    def set_update_result(self, result: UpdateCheckResult | dict[str, Any]) -> None:
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        with self._update_lock:
            self._last_update_state = payload
            if isinstance(result, UpdateCheckResult) and result.release is not None and result.update_available:
                self._latest_release = result.release
            elif isinstance(result, dict):
                rel = result.get("release")
                if rel and result.get("update_available"):
                    from .updater import ReleaseAsset

                    asset_raw = rel.get("asset")
                    asset = ReleaseAsset(**asset_raw) if isinstance(asset_raw, dict) else None
                    self._latest_release = ReleaseInfo(
                        tag_name=str(rel.get("tag_name") or ""),
                        version=tuple(int(x) for x in (rel.get("version") or ())),
                        name=str(rel.get("name") or ""),
                        html_url=str(rel.get("html_url") or ""),
                        asset=asset,
                    )
        self.core._broadcast_ui_json({"type": "update", "update_state": payload})

    def check_for_updates(self) -> dict[str, Any]:
        result = check_latest_release_sync(current_version=__version__)
        self.set_update_result(result)
        return result.to_dict()

    def get_host_state(self) -> dict[str, Any]:
        return dict(self.core._host_state)

    def set_host_state(self, host_state: dict[str, Any]) -> None:
        self.core.set_host_state(host_state)

    def dispatch_host_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._on_host_action is None:
            return {"ok": False, "error": "Обработчик хоста недоступен"}
        return self._on_host_action(action, payload)

    def install_update(self) -> dict[str, Any]:
        with self._update_lock:
            release = self._latest_release
        if release is None:
            check = check_latest_release_sync(current_version=__version__)
            self.set_update_result(check)
            if not check.ok:
                return {"ok": False, "error": check.error}
            if not check.update_available or check.release is None:
                return {"ok": False, "error": f"У вас актуальная версия v{__version__}"}
            release = check.release
        wait_pids = [os.getpid()]
        if self._parent_pid and self._parent_pid != os.getpid():
            wait_pids.append(int(self._parent_pid))
        return download_and_apply_update_sync(
            release,
            current_version=__version__,
            wait_pids=wait_pids,
            on_quit=self.request_quit,
        )

    def apply_config_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        try:
            self._config.apply_patch(patch)
            if self._config_path is not None:
                save_config(self._config, self._config_path)
            else:
                save_config(self._config)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self.core.update_config(self._config)
        if self._on_config_saved is not None:
            self._on_config_saved(self._config)
        return {"ok": True, "config": self.get_config_for_ui()}

    def update_config(self, config: ScreenPeekConfig) -> None:
        self._config = config
        self.core.update_config(config)

    def update_peers(self, peers: list[PeerInfo] | list[dict[str, Any]]) -> None:
        self.core.set_peers(peers)

    def connect(self, host: str, port: int, *, is_self_view: bool = False) -> None:
        self._last_target = (host, int(port), is_self_view)
        if not is_self_view:
            self._config.last_target = f"{host}:{int(port)}"
        self.show()
        self.core.connect(host, int(port), is_self_view=is_self_view)

    def connect_self(self) -> None:
        port = self._server_port_getter()
        self.connect("127.0.0.1", port, is_self_view=True)

    def show(self) -> None:
        """Reveal the window WITHOUT auto-connecting to any previous device."""
        win = self._viewer_window
        if win is not None:
            try:
                win.show()
            except Exception as exc:
                logger.debug("viewer.show() error: %s", exc)
        self._visible = True
        self._perm_watcher.check_once(force_emit=True)

    def activate_window(self) -> None:
        """Show and bring the main window to the front (single-instance / launch)."""
        self.show()
        if sys.platform == "darwin":
            try:
                import AppKit  # type: ignore[import-not-found]

                def _bring_to_front() -> None:
                    AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

                try:
                    from PyObjCTools import AppHelper  # type: ignore[import-not-found]

                    AppHelper.callAfter(_bring_to_front)
                except Exception:
                    _bring_to_front()
            except Exception as exc:
                logger.debug("macOS activateIgnoringOtherApps_ failed: %s", exc)

    def hide(self) -> None:
        """Immediately hide window and close remote stream (0% traffic/CPU in idle)."""
        self._visible = False
        self._perm_watcher.stop_polling()
        self.core.disconnect(reason="window_hidden")
        win = self._viewer_window
        if win is not None:
            try:
                win.hide()
            except Exception as exc:
                logger.debug("viewer.hide() error: %s", exc)

    def toggle(self) -> None:
        if self._visible:
            self.hide()
        else:
            self.show()

    def toggle_pause(self) -> None:
        self.core.toggle_pause()

    def open_settings(self) -> None:
        with self._settings_lock:
            if self._settings_window is None and self._webview_mod is not None:
                self._settings_window = self._webview_mod.create_window(
                    "ScreenPeak — Настройки",
                    url=self.core.settings_url(),
                    js_api=self._api,
                    width=460,
                    height=580,
                    min_size=(400, 460),
                    resizable=True,
                    on_top=True,
                    hidden=False,
                )
                self._settings_window.events.closing += self._on_settings_closing
                return
            win = self._settings_window
        if win is not None:
            try:
                win.show()
            except Exception as exc:
                logger.debug("settings.show() error: %s", exc)

    def close_settings(self) -> None:
        if self._settings_window is not None:
            try:
                self._settings_window.hide()
            except Exception:
                pass

    def resize_viewer(self, width: int, height: int) -> None:
        w = max(240, min(3840, width))
        h = max(160, min(2160, height))
        self._config.viewer_width = w
        self._config.viewer_height = h
        if self._viewer_window is not None:
            try:
                self._viewer_window.resize(w, h)
            except Exception:
                pass

    def fit_aspect_ratio(self, frame_w: int, frame_h: int) -> None:
        if frame_w <= 0 or frame_h <= 0:
            return
        target_w = self._config.viewer_width
        target_h = max(160, int(round(target_w * (frame_h / frame_w))))
        self.resize_viewer(target_w, target_h)

    def _on_viewer_closing(self) -> bool:
        if self._quitting:
            return True
        self.hide()
        return False

    def _on_settings_closing(self) -> bool:
        if self._quitting:
            return True
        self.close_settings()
        return False

    def request_quit(self) -> None:
        self._quitting = True
        self._perm_watcher.stop_polling()
        self.core.disconnect(reason="app_quit")
        if self._on_quit is not None:
            self._on_quit()
        # Run destroy asynchronously with a short failsafe so JS API returns cleanly
        # and WKWebView/AppKit never deadlocks on exit.
        def _finish() -> None:
            self.destroy_windows()
            if self._parent_pid is not None:
                os._exit(0)

        t = threading.Timer(0.15, _finish)
        t.daemon = True
        t.start()

    def destroy_windows(self) -> None:
        self._quitting = True
        self._perm_watcher.stop_polling()
        self.core.stop()
        for win in (self._settings_window, self._viewer_window):
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
        self._settings_window = None
        self._viewer_window = None

    def run_blocking(self, *, on_ready: Callable[[], None] | None = None) -> None:
        """Start the local UI bridge and run pywebview's event loop on this (main) thread."""
        try:
            import webview  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "pywebview is not installed. Install dependencies with `pip install -r requirements.txt`."
            ) from exc

        self._webview_mod = webview
        self.core.start()

        if sys.platform == "darwin":
            set_macos_accessory_policy()

        kwargs: dict[str, Any] = {
            "url": self.core.viewer_url(),
            "js_api": self._api,
            "width": self._config.viewer_width,
            "height": self._config.viewer_height,
            "min_size": (260, 160),
            "frameless": True,
            "transparent": True,
            "on_top": True,
            "easy_drag": True,
            "resizable": True,
            "hidden": not self._start_visible,
        }
        if self._config.viewer_x is not None and self._config.viewer_y is not None:
            kwargs["x"] = self._config.viewer_x
            kwargs["y"] = self._config.viewer_y

        self._viewer_window = webview.create_window("ScreenPeak", **kwargs)
        self._viewer_window.events.closing += self._on_viewer_closing

        self._visible = self._start_visible

        def _after_start() -> None:
            if sys.platform == "darwin":
                set_macos_accessory_policy()
            if self._start_visible:
                self.activate_window()
            self._perm_watcher.start_initial_checks()
            # Only auto-connect when explicitly launched with --self-view or --target.
            if self._start_visible and self._initial_target is not None:
                host, port, is_self = self._initial_target
                self.core.connect(host, port, is_self_view=is_self, reason="cli_target")
            if on_ready is not None:
                on_ready()

        try:
            webview.start(_after_start, debug=self._debug, gui=None)
        finally:
            self.destroy_windows()


# ---------------------------------------------------------------------------
# macOS multi-process viewer proxy (lets pystray own Cocoa's main thread)
# ---------------------------------------------------------------------------

def _macos_viewer_worker(
    cmd_queue: Any,
    evt_queue: Any,
    config_path: str | None,
    server_port: int,
    start_visible: bool,
    initial_target: tuple[str, int, bool] | None,
    parent_pid: int,
    debug: bool,
    debug_perf: bool,
) -> None:
    """Entry point for the spawned pywebview process on macOS."""
    setup_logging(debug=debug, debug_perf=debug_perf)
    logger.info(
        "macOS viewer worker started: pid=%d ppid=%d expected_parent=%d start_visible=%s",
        os.getpid(),
        os.getppid(),
        parent_pid,
        start_visible,
    )
    set_macos_accessory_policy()
    cfg = load_config(config_path)

    def _on_cfg_saved(new_cfg: ScreenPeekConfig) -> None:
        evt_queue.put(("config_saved", new_cfg.to_dict()))

    def _on_host_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        evt_queue.put(("host_action", (action, payload)))
        return {"ok": True}

    def _on_quit() -> None:
        evt_queue.put(("quit", None))

    manager = ViewerWindowManager(
        cfg,
        config_path=Path(config_path) if config_path else None,
        server_port_getter=lambda: server_port,
        on_config_saved=_on_cfg_saved,
        on_host_action=_on_host_action,
        on_quit=_on_quit,
        start_visible=start_visible,
        initial_target=initial_target,
        parent_pid=parent_pid,
        debug=debug,
        debug_perf=debug_perf,
    )

    stop_poll = threading.Event()
    exit_once = threading.Lock()
    exiting = False

    def _shutdown_child(reason: str) -> None:
        nonlocal exiting
        with exit_once:
            if exiting:
                return
            exiting = True
        logger.info("macOS viewer worker shutting down: pid=%d reason=%s", os.getpid(), reason)
        stop_poll.set()
        manager._quitting = True
        guard = threading.Timer(0.8, lambda: os._exit(0))
        guard.daemon = True
        guard.start()
        try:
            manager.destroy_windows()
        except Exception:
            pass
        os._exit(0)

    def _on_child_signal(signum: int, _frame: Any) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except Exception:
            sig_name = str(signum)
        threading.Thread(target=_shutdown_child, args=(f"signal:{sig_name}",), daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_child_signal)
        except Exception:
            pass

    def _poll_commands() -> None:
        nonlocal server_port
        while not stop_poll.is_set():
            if not is_parent_alive(parent_pid):
                _shutdown_child("parent_exited")
                return
            try:
                cmd, payload = cmd_queue.get(timeout=0.15)
            except stdlib_queue.Empty:
                continue
            except Exception:
                break

            if cmd == "show":
                manager.show()
            elif cmd == "activate":
                manager.activate_window()
            elif cmd == "hide":
                manager.hide()
            elif cmd == "toggle":
                manager.toggle()
            elif cmd == "toggle_pause":
                manager.toggle_pause()
            elif cmd == "open_settings":
                manager.open_settings()
            elif cmd == "connect":
                host, port, is_self = payload
                manager.connect(host, int(port), is_self_view=bool(is_self))
            elif cmd == "server_port":
                server_port = int(payload)
            elif cmd == "peers":
                manager.update_peers(payload)
            elif cmd == "host_state":
                manager.set_host_state(payload)
            elif cmd == "config":
                manager.update_config(ScreenPeekConfig.from_dict(payload))
            elif cmd == "update_state":
                manager.set_update_result(payload)
            elif cmd == "quit":
                _shutdown_child("cmd_quit")
                return

    poll_thread = threading.Thread(target=_poll_commands, daemon=True)
    poll_thread.start()
    try:
        manager.run_blocking()
    finally:
        stop_poll.set()
        poll_thread.join(timeout=0.5)


class MacOSViewerProxy:
    """Controls the isolated macOS pywebview subprocess from the tray main process."""

    def __init__(
        self,
        config: ScreenPeekConfig,
        *,
        config_path: Path | None,
        server_port: int,
        on_config_saved: Callable[[ScreenPeekConfig], None] | None = None,
        on_host_action: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_quit: Callable[[], None] | None = None,
        start_visible: bool = False,
        initial_target: tuple[str, int, bool] | None = None,
        debug: bool = False,
        debug_perf: bool = False,
    ) -> None:
        self._ctx = multiprocessing.get_context("spawn")
        self._cmd_queue = self._ctx.Queue()
        self._evt_queue = self._ctx.Queue()
        self._config_path = str(config_path) if config_path else None
        self._server_port = server_port
        self._on_config_saved = on_config_saved
        self._on_host_action = on_host_action
        self._on_quit = on_quit
        self._start_visible = start_visible
        self._initial_target = initial_target
        self._debug = debug
        self._debug_perf = debug_perf
        self._proc: Any = None
        self._evt_stop = threading.Event()
        self._evt_thread: threading.Thread | None = None

    def start(self) -> None:
        self._proc = self._ctx.Process(
            target=_macos_viewer_worker,
            args=(
                self._cmd_queue,
                self._evt_queue,
                self._config_path,
                self._server_port,
                self._start_visible,
                self._initial_target,
                os.getpid(),
                self._debug,
                self._debug_perf,
            ),
            daemon=True,
        )
        self._proc.start()
        self._evt_stop.clear()
        self._evt_thread = threading.Thread(target=self._watch_events, daemon=True)
        self._evt_thread.start()

    def _watch_events(self) -> None:
        while not self._evt_stop.is_set():
            try:
                evt, payload = self._evt_queue.get(timeout=0.2)
            except stdlib_queue.Empty:
                continue
            except Exception:
                break
            if evt == "config_saved" and self._on_config_saved is not None:
                self._on_config_saved(ScreenPeekConfig.from_dict(payload))
            elif evt == "host_action" and self._on_host_action is not None:
                action, data = payload
                try:
                    self._on_host_action(action, data)
                except Exception:
                    logger.exception("host_action failed: %s", action)
            elif evt == "quit" and self._on_quit is not None:
                self._on_quit()
                break

    def _send(self, cmd: str, payload: Any = None) -> None:
        try:
            self._cmd_queue.put_nowait((cmd, payload))
        except Exception:
            pass

    def toggle(self) -> None:
        self._send("toggle")

    def show(self) -> None:
        self._send("show")

    def activate_window(self) -> None:
        self._send("activate")

    def hide(self) -> None:
        self._send("hide")

    def toggle_pause(self) -> None:
        self._send("toggle_pause")

    def open_settings(self) -> None:
        self._send("open_settings")

    def connect(self, host: str, port: int, *, is_self_view: bool = False) -> None:
        self._send("connect", (host, int(port), bool(is_self_view)))

    def connect_self(self) -> None:
        self.connect("127.0.0.1", self._server_port, is_self_view=True)

    def update_server_port(self, port: int) -> None:
        self._server_port = int(port)
        self._send("server_port", self._server_port)

    def update_peers(self, peers: list[PeerInfo]) -> None:
        self._send("peers", [p.to_dict() for p in peers])

    def update_config(self, config: ScreenPeekConfig) -> None:
        self._send("config", config.to_dict())

    def set_update_result(self, result: Any) -> None:
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        self._send("update_state", payload)

    def set_host_state(self, host_state: dict[str, Any]) -> None:
        self._send("host_state", dict(host_state))

    def stop(self) -> None:
        self._evt_stop.set()
        self._send("quit")
        if self._proc is not None:
            self._proc.join(timeout=1.2)
            if self._proc.is_alive():
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc.join(timeout=0.5)
            if self._proc.is_alive():
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
