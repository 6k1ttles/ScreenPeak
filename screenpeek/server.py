"""aiohttp WebSocket streaming server (/stream) and REST info endpoint (/info).

Key MVP properties:
1. Strict on-demand capture: the capturer runs ONLY while at least one
   authenticated, unpaused viewer is connected. Zero CPU/traffic when idle.
2. Static frame skipping: unchanged frames are not re-encoded or resent;
   a tiny keepalive packet is sent every ``keepalive_interval`` seconds.
3. Backpressure (drop-oldest): each client has a single-slot LatestFrameSlot
   so slow receivers always get the freshest frame with minimal latency.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import platform
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from aiohttp import WSMsgType, web

from . import __app_name__, __protocol_version__, __version__
from .capture import (
    CapturedFrame,
    MonitorInfo,
    ScreenCaptureError,
    ScreenCapturePermissionError,
    ScreenCapturer,
    create_capturer,
)
from .codec import FrameEncoder, JpegEncoder, compute_frame_signature
from .config import ScreenPeekConfig
from .crypto import SecurityContext
from .protocol import (
    RESERVED_INPUT_TYPES,
    CodecType,
    MessageType,
    ProtocolError,
    decode_control_message,
    encode_binary_frame,
    encode_control_message,
    encode_keepalive_frame,
    now_us,
)

logger = logging.getLogger(__name__)


@dataclass
class PendingFrame:
    """Single frame waiting to be sent to a client (replaces any stale frame)."""

    msg_type: MessageType
    codec: CodecType
    payload: bytes
    seq: int
    timestamp_us: int
    width: int
    height: int
    monitor_idx: int
    encode_ms: float
    is_keyframe: bool
    is_static: bool


class LatestFrameSlot:
    """Single-slot mailbox implementing drop-oldest backpressure per viewer."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._lock = threading.Lock()
        self._item: PendingFrame | None = None
        self._event = asyncio.Event()
        self.dropped_count = 0

    def put(self, frame: PendingFrame) -> bool:
        """Store ``frame``, dropping an older unsent video frame if present.

        Returns True if an older video frame was dropped.
        """
        dropped = False
        with self._lock:
            existing = self._item
            if existing is not None:
                if frame.msg_type == MessageType.VIDEO_KEEPALIVE and existing.msg_type == MessageType.VIDEO_FRAME:
                    # Never overwrite a real pending video frame with a keepalive.
                    return False
                if existing.msg_type == MessageType.VIDEO_FRAME:
                    self.dropped_count += 1
                    dropped = True
            self._item = frame
        self._loop.call_soon_threadsafe(self._event.set)
        return dropped

    async def get(self, timeout: float = 0.5) -> PendingFrame | None:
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


@dataclass
class ClientSession:
    """State for a single authenticated WebSocket viewer."""

    client_id: int
    ws: web.WebSocketResponse
    slot: LatestFrameSlot
    monitor_idx: int = 0
    target_fps: int = 30
    jpeg_quality: int = 80
    scale: float = 1.0
    paused: bool = False
    needs_keyframe: bool = True
    last_sent_time: float = 0.0
    sent_frames: int = 0
    last_signature: bytes | None = None
    last_monitor: int = -1
    last_quality: int = -1
    last_scale: float = -1.0
    cipher: Any = None
    sender_task: asyncio.Task[None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)


class ScreenPeekServer:
    """Async WebSocket/REST server for ScreenPeek Phase 1."""

    def __init__(
        self,
        config: ScreenPeekConfig,
        *,
        capturer_factory: Callable[..., ScreenCapturer] | None = None,
        encoder_factory: Callable[[], FrameEncoder] | None = None,
        debug_perf: bool = False,
    ) -> None:
        self._config = config
        self._debug_perf = bool(debug_perf)
        self._security = SecurityContext(config.shared_secret)
        self._capturer_factory = capturer_factory or create_capturer
        self._encoder_factory = encoder_factory or JpegEncoder
        self._encoder: FrameEncoder | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bound_port: int = config.port

        self._clients_lock = threading.Lock()
        self._clients: dict[int, ClientSession] = {}
        self._next_client_id = 1

        self._capture_thread: threading.Thread | None = None
        self._capture_stop = threading.Event()
        self._active_capture_backend: str = "idle"
        self._monitors_cache: list[MonitorInfo] = []
        self._monitors_lock = threading.Lock()
        self._last_error: str = ""

        # Lightweight rolling telemetry reported in pong packets
        self._stats_lock = threading.Lock()
        self._capture_fps: float = 0.0
        self._sent_fps: float = 0.0
        self._last_encode_ms: float = 0.0
        self._total_skipped_static: int = 0
        self._total_dropped: int = 0
        self._frame_seq: int = 0
        # Detailed send-stage timings for --debug-perf
        self._perf_send_count: int = 0
        self._perf_send_ms_sum: float = 0.0
        self._perf_send_ms_max: float = 0.0
        self._perf_send_bytes: int = 0

    @property
    def security(self) -> SecurityContext:
        return self._security

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def active_viewer_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    @property
    def is_capturing(self) -> bool:
        t = self._capture_thread
        return t is not None and t.is_alive()

    @property
    def encoder_backend(self) -> str:
        if self._encoder is not None:
            return self._encoder.backend_name
        try:
            self._encoder = self._encoder_factory()
            return self._encoder.backend_name
        except Exception:
            return "unavailable"

    def update_config(self, config: ScreenPeekConfig) -> None:
        """Apply updated runtime configuration (secret, cursor, encryption, keepalive)."""
        old_secret = self._config.shared_secret
        self._config = config
        if config.shared_secret != old_secret:
            self._security = SecurityContext(config.shared_secret)
            logger.info("Server shared secret updated (fingerprint %s)", self._security.fingerprint)

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/info", self._handle_info)
        app.router.add_get("/stream", self._handle_stream)
        return app

    async def start(self) -> None:
        """Start the aiohttp HTTP/WebSocket server."""
        self._loop = asyncio.get_running_loop()
        if self._encoder is None:
            self._encoder = self._encoder_factory()

        app = self._build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            host=self._config.bind_host,
            port=self._config.port,
            reuse_address=True,
        )
        await self._site.start()

        # Resolve ephemeral port when config.port == 0 (useful in tests).
        server = getattr(self._site, "_server", None)
        if server and getattr(server, "sockets", None):
            sock_addr = server.sockets[0].getsockname()
            if isinstance(sock_addr, tuple) and len(sock_addr) >= 2:
                self._bound_port = int(sock_addr[1])

        logger.info(
            "ScreenPeek server listening on %s:%d (encoder=%s, enc=%s, fp=%s)",
            self._config.bind_host,
            self._bound_port,
            self._encoder.backend_name,
            self._config.enable_encryption,
            self._security.fingerprint,
        )

    async def stop(self) -> None:
        """Disconnect all viewers, stop capture immediately, and close HTTP server."""
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()

        for client in clients:
            if client.sender_task is not None:
                client.sender_task.cancel()
            try:
                await client.ws.close(code=1001, message=b"Server shutting down")
            except Exception:
                pass

        await self._stop_capture_worker_async()

        if self._site is not None:
            try:
                await self._site.stop()
            except Exception:
                pass
            self._site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None
        logger.info("ScreenPeek server stopped")

    def _is_authorized(self, request: web.Request) -> bool:
        auth_header = request.headers.get("Authorization")
        return self._security.authenticator.verify_header(auth_header)

    def _probe_monitors_sync(self) -> list[MonitorInfo]:
        """Query available monitors without leaving any capture stream running."""
        with self._monitors_lock:
            if self._monitors_cache and self.is_capturing:
                return list(self._monitors_cache)

        temp_capturer: ScreenCapturer | None = None
        try:
            temp_capturer = self._capturer_factory(
                show_cursor=self._config.show_cursor,
                target_fps=self._config.target_fps,
            )
            self._active_capture_backend = temp_capturer.backend_name
            monitors = temp_capturer.list_monitors()
            with self._monitors_lock:
                self._monitors_cache = list(monitors)
            return monitors
        except ScreenCapturePermissionError as exc:
            self._last_error = str(exc)
            logger.warning("Monitor probe permission error: %s", exc)
            return []
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("Monitor probe failed: %s", exc)
            return []
        finally:
            if temp_capturer is not None:
                try:
                    temp_capturer.close()
                except Exception:
                    pass

    async def _handle_health(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"ok": True, "app": __app_name__, "version": __version__})

    async def _handle_info(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)

        loop = asyncio.get_running_loop()
        monitors = await loop.run_in_executor(None, self._probe_monitors_sync)
        payload = {
            "app": __app_name__,
            "version": __version__,
            "protocol_version": __protocol_version__,
            "device_id": self._config.device_id,
            "device_name": self._config.device_name,
            "platform": platform.system().lower(),
            "fingerprint": self._security.fingerprint,
            "encrypted": self._config.enable_encryption,
            "capture_backend": self._active_capture_backend,
            "encoder_backend": self.encoder_backend,
            "active_viewers": self.active_viewer_count,
            "monitors": [m.to_dict() for m in monitors],
            "error": self._last_error,
        }
        return web.json_response(payload)

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        if not self._is_authorized(request):
            return web.Response(status=401, text="Unauthorized")

        assert self._loop is not None
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        cipher = self._security.create_cipher() if self._config.enable_encryption else None
        with self._clients_lock:
            client_id = self._next_client_id
            self._next_client_id += 1
            session = ClientSession(
                client_id=client_id,
                ws=ws,
                slot=LatestFrameSlot(self._loop),
                monitor_idx=self._config.selected_monitor,
                target_fps=self._config.target_fps,
                jpeg_quality=self._config.jpeg_quality,
                scale=self._config.scale,
                cipher=cipher,
            )
            self._clients[client_id] = session

        logger.info("Viewer #%d connected from %s", client_id, request.remote)
        session.sender_task = asyncio.create_task(self._client_sender_loop(session))

        # Avoid double-initializing dxcam: reuse cached monitors when idle and let
        # the capture worker probe once and broadcast live monitors + backend.
        with self._monitors_lock:
            monitors = list(self._monitors_cache)
        await self._send_control(
            ws,
            "welcome",
            {
                "device_id": self._config.device_id,
                "device_name": self._config.device_name,
                "platform": platform.system().lower(),
                "server_version": __version__,
                "protocol_version": __protocol_version__,
                "codec": int(self._encoder.codec_type) if self._encoder else int(CodecType.JPEG),
                "encoder_backend": self.encoder_backend,
                "capture_backend": self._active_capture_backend,
                "encrypted": cipher is not None,
                "fingerprint": self._security.fingerprint,
                "active_monitor": session.monitor_idx,
                "monitors": [m.to_dict() for m in monitors],
                "error": self._last_error,
            },
        )

        self._ensure_capture_state()

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._handle_control_message(session, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    logger.debug("Viewer #%d WS error: %s", client_id, ws.exception())
                    break
        finally:
            await self._remove_client(client_id)

        return ws

    async def _handle_control_message(self, session: ClientSession, raw_text: str) -> None:
        try:
            msg = decode_control_message(raw_text)
        except ProtocolError as exc:
            await self._send_control(session.ws, "error", {"code": "bad_message", "message": str(exc)})
            return

        msg_type = msg["type"]
        if msg_type in RESERVED_INPUT_TYPES:
            await self._send_control(
                session.ws,
                "error",
                {"code": "unsupported_in_phase1", "message": "Remote input is reserved for a future phase."},
            )
            return

        if msg_type in ("hello", "configure"):
            changed = False
            with session._lock:
                if "monitor_idx" in msg:
                    new_mon = max(0, min(31, int(msg["monitor_idx"])))
                    if new_mon != session.monitor_idx:
                        session.monitor_idx = new_mon
                        changed = True
                if "target_fps" in msg:
                    session.target_fps = max(1, min(60, int(msg["target_fps"])))
                if "jpeg_quality" in msg:
                    new_q = max(20, min(95, int(msg["jpeg_quality"])))
                    if new_q != session.jpeg_quality:
                        session.jpeg_quality = new_q
                        changed = True
                if "scale" in msg:
                    new_s = round(max(0.25, min(1.0, float(msg["scale"]))), 2)
                    if new_s != session.scale:
                        session.scale = new_s
                        changed = True
                if changed or msg_type == "hello":
                    session.needs_keyframe = True
                    session.last_signature = None
            await self._send_control(
                session.ws,
                "status",
                {
                    "paused": session.paused,
                    "monitor_idx": session.monitor_idx,
                    "target_fps": session.target_fps,
                    "jpeg_quality": session.jpeg_quality,
                    "scale": session.scale,
                },
            )
            return

        if msg_type == "pause":
            with session._lock:
                session.paused = True
            session.slot.clear()
            await self._send_control(session.ws, "status", {"paused": True})
            self._ensure_capture_state()
            return

        if msg_type == "resume":
            with session._lock:
                session.paused = False
                session.needs_keyframe = True
                session.last_signature = None
            await self._send_control(session.ws, "status", {"paused": False})
            self._ensure_capture_state()
            return

        if msg_type == "ping":
            with self._stats_lock:
                cap_fps = self._capture_fps
                sent_fps = self._sent_fps
                encode_ms = self._last_encode_ms
                skipped = self._total_skipped_static
                dropped = self._total_dropped
            await self._send_control(
                session.ws,
                "pong",
                {
                    "id": msg.get("id", 0),
                    "t": msg.get("t", 0),
                    "server_ts_us": now_us(),
                    "capture_fps": round(cap_fps, 1),
                    "sent_fps": round(sent_fps, 1),
                    "encode_ms": round(encode_ms, 2),
                    "skipped_static": skipped,
                    "dropped_frames": dropped + session.slot.dropped_count,
                },
            )
            return

        await self._send_control(
            session.ws,
            "error",
            {"code": "unknown_type", "message": f"Unknown control message type: {msg_type}"},
        )

    async def _send_control(self, ws: web.WebSocketResponse, msg_type: str, payload: dict[str, Any]) -> None:
        if ws.closed:
            return
        try:
            await ws.send_str(encode_control_message(msg_type, payload))
        except Exception:
            pass

    def _schedule_control(self, session: ClientSession, msg_type: str, payload: dict[str, Any]) -> None:
        if self._loop is None or session.ws.closed:
            return
        self._loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self._send_control(session.ws, msg_type, payload))
        )

    async def _client_sender_loop(self, session: ClientSession) -> None:
        """Dedicated sender draining only the latest frame for this client."""
        try:
            while not session.ws.closed:
                frame = await session.slot.get(timeout=0.5)
                if frame is None:
                    continue
                if session.ws.closed or session.paused:
                    continue

                send_start = time.perf_counter()
                if frame.msg_type == MessageType.VIDEO_KEEPALIVE:
                    packet = encode_keepalive_frame(
                        seq=frame.seq,
                        width=frame.width,
                        height=frame.height,
                        monitor_idx=frame.monitor_idx,
                        timestamp_us=frame.timestamp_us,
                        cipher=session.cipher,
                    )
                else:
                    packet = encode_binary_frame(
                        frame.payload,
                        msg_type=frame.msg_type,
                        codec=frame.codec,
                        seq=frame.seq,
                        width=frame.width,
                        height=frame.height,
                        monitor_idx=frame.monitor_idx,
                        timestamp_us=frame.timestamp_us,
                        encode_ms=frame.encode_ms,
                        is_keyframe=frame.is_keyframe,
                        is_static=frame.is_static,
                        cipher=session.cipher,
                    )

                try:
                    await asyncio.wait_for(session.ws.send_bytes(packet), timeout=1.5)
                    send_ms = (time.perf_counter() - send_start) * 1000.0
                    session.sent_frames += 1
                    session.last_sent_time = time.monotonic()
                    if frame.msg_type == MessageType.VIDEO_FRAME:
                        with self._stats_lock:
                            self._perf_send_count += 1
                            self._perf_send_ms_sum += send_ms
                            if send_ms > self._perf_send_ms_max:
                                self._perf_send_ms_max = send_ms
                            self._perf_send_bytes += len(packet)
                except asyncio.TimeoutError:
                    logger.debug("Viewer #%d send timed out; dropping frame", session.client_id)
                except ConnectionResetError:
                    break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Viewer #%d sender ended: %s", session.client_id, exc)

    async def _remove_client(self, client_id: int) -> None:
        with self._clients_lock:
            session = self._clients.pop(client_id, None)
        if session is not None:
            if session.sender_task is not None:
                session.sender_task.cancel()
                try:
                    await session.sender_task
                except (asyncio.CancelledError, Exception):
                    pass
            session.slot.clear()
            logger.info("Viewer #%d disconnected (sent %d frames)", client_id, session.sent_frames)
        self._ensure_capture_state()

    def _has_active_unpaused_clients(self) -> bool:
        with self._clients_lock:
            return any(not c.paused and not c.ws.closed for c in self._clients.values())

    def _ensure_capture_state(self) -> None:
        """Start capture worker if any viewer needs frames; stop immediately otherwise."""
        need_capture = self._has_active_unpaused_clients()
        if need_capture:
            if self._capture_thread is None or not self._capture_thread.is_alive():
                self._capture_stop.clear()
                self._capture_thread = threading.Thread(
                    target=self._capture_worker_loop,
                    name="screenpeek-capture",
                    daemon=True,
                )
                self._capture_thread.start()
        else:
            self._capture_stop.set()

    async def _stop_capture_worker_async(self) -> None:
        self._capture_stop.set()
        thread = self._capture_thread
        if thread is not None and thread.is_alive():
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: thread.join(timeout=3.0))
        self._capture_thread = None

    def _broadcast_monitors(self, monitors: list[MonitorInfo], backend_name: str) -> None:
        payload = {
            "monitors": [m.to_dict() for m in monitors],
            "capture_backend": backend_name,
        }
        with self._clients_lock:
            clients = list(self._clients.values())
        for c in clients:
            self._schedule_control(c, "monitors", payload)

    def _broadcast_error(self, code: str, message: str) -> None:
        with self._clients_lock:
            clients = list(self._clients.values())
        for c in clients:
            self._schedule_control(c, "error", {"code": code, "message": message})

    def _pace_until(self, deadline: float) -> float:
        """Sleep accurately until ``deadline`` (perf_counter) while staying responsive to stop.

        Avoids ``threading.Event.wait(timeout)`` on Windows, which quantizes
        10-16 ms waits up to 15.6-31.2 ms (~30 FPS cap).
        """
        wait_start = time.perf_counter()
        while not self._capture_stop.is_set():
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            if remaining > 0.002:
                # Cap sleep chunk at 50 ms so shutdown/config changes stay snappy.
                time.sleep(min(remaining - 0.001, 0.05))
            else:
                time.sleep(0)
        return (time.perf_counter() - wait_start) * 1000.0

    def _capture_worker_loop(self) -> None:
        """Dedicated thread capturing, diffing, encoding, and pushing latest frames."""
        capturer: ScreenCapturer | None = None
        last_frames_by_monitor: dict[int, CapturedFrame] = {}
        last_sig_by_monitor: dict[int, bytes] = {}
        last_sent_w_h: tuple[int, int] = (0, 0)
        last_monitor_idx = -1

        winmm = None
        if sys.platform == "win32":
            try:
                winmm = ctypes.windll.winmm
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None

        fps_window_start = time.perf_counter()
        cap_count = 0
        sent_count = 0
        static_skip_win = 0
        grab_ms_sum = 0.0
        grab_ms_max = 0.0
        grab_calls = 0
        sig_ms_sum = 0.0
        sig_calls = 0
        enc_ms_sum = 0.0
        enc_ms_max = 0.0
        enc_calls = 0
        wait_ms_sum = 0.0
        tick_calls = 0
        last_interval = 1.0 / max(1, self._config.target_fps)
        next_deadline = time.perf_counter() + last_interval

        try:
            capturer = self._capturer_factory(
                show_cursor=self._config.show_cursor,
                target_fps=self._config.target_fps,
            )
            self._active_capture_backend = capturer.backend_name
            monitors = capturer.list_monitors()
            with self._monitors_lock:
                self._monitors_cache = list(monitors)
            self._last_error = ""
            self._broadcast_monitors(monitors, capturer.backend_name)
            logger.info("On-demand capture started (%s, %d monitor(s))", capturer.backend_name, len(monitors))

            encoder = self._encoder or self._encoder_factory()
            self._encoder = encoder
            next_deadline = time.perf_counter()

            while not self._capture_stop.is_set():
                with self._clients_lock:
                    active_clients = [c for c in self._clients.values() if not c.paused and not c.ws.closed]

                if not active_clients:
                    break

                max_fps = max(c.target_fps for c in active_clients)
                capturer.set_target_fps(max_fps)
                interval = 1.0 / max(1, max_fps)
                if abs(interval - last_interval) > 1e-6:
                    last_interval = interval
                    next_deadline = time.perf_counter() + interval
                else:
                    next_deadline += interval
                    now_perf = time.perf_counter()
                    if next_deadline < now_perf - interval:
                        # Drift guard: never burst-send after a stall or slow frame.
                        next_deadline = now_perf + interval

                # Group active viewers by requested monitor so we grab each display once.
                clients_by_monitor: dict[int, list[ClientSession]] = {}
                for client in active_clients:
                    with client._lock:
                        mon_idx = client.monitor_idx
                    clients_by_monitor.setdefault(mon_idx, []).append(client)

                keepalive_interval = self._config.keepalive_interval

                for mon_idx, group in clients_by_monitor.items():
                    if self._capture_stop.is_set():
                        break

                    grab_start = time.perf_counter()
                    try:
                        grabbed = capturer.grab_frame(mon_idx)
                    except ScreenCapturePermissionError as exc:
                        self._last_error = str(exc)
                        logger.error("Screen capture permission denied: %s", exc)
                        self._broadcast_error("permission_denied", str(exc))
                        self._capture_stop.wait(timeout=2.0)
                        continue
                    except ScreenCaptureError as exc:
                        self._last_error = str(exc)
                        logger.warning("Capture error on monitor %d: %s", mon_idx, exc)
                        self._broadcast_error("capture_error", str(exc))
                        self._capture_stop.wait(timeout=0.5)
                        continue
                    grab_ms = (time.perf_counter() - grab_start) * 1000.0
                    grab_ms_sum += grab_ms
                    if grab_ms > grab_ms_max:
                        grab_ms_max = grab_ms
                    grab_calls += 1

                    if grabbed is not None:
                        sig_start = time.perf_counter()
                        sig = compute_frame_signature(grabbed)
                        sig_ms_sum += (time.perf_counter() - sig_start) * 1000.0
                        sig_calls += 1
                        prev_sig = last_sig_by_monitor.get(mon_idx)
                        is_changed = prev_sig is None or sig != prev_sig
                        last_frames_by_monitor[mon_idx] = grabbed
                        last_sig_by_monitor[mon_idx] = sig
                        if is_changed:
                            cap_count += 1
                    else:
                        is_changed = False
                        sig = last_sig_by_monitor.get(mon_idx)
                        grabbed = last_frames_by_monitor.get(mon_idx)

                    last_monitor_idx = mon_idx
                    if grabbed is None:
                        continue

                    # Cache encoded JPEG per unique (quality, scale) within this monitor tick.
                    encoded_cache: dict[tuple[int, float], tuple[bytes, int, int, float]] = {}
                    now_mono = time.monotonic()

                    for client in group:
                        with client._lock:
                            quality = client.jpeg_quality
                            scale = client.scale
                            need_frame = (
                                client.needs_keyframe
                                or client.last_monitor != mon_idx
                                or client.last_quality != quality
                                or client.last_scale != scale
                                or client.last_signature != sig
                            )

                        if not need_frame and not is_changed:
                            static_skip_win += 1
                            with self._stats_lock:
                                self._total_skipped_static += 1
                            if now_mono - client.last_sent_time >= keepalive_interval:
                                self._frame_seq += 1
                                ka = PendingFrame(
                                    msg_type=MessageType.VIDEO_KEEPALIVE,
                                    codec=CodecType.NONE,
                                    payload=b"",
                                    seq=self._frame_seq,
                                    timestamp_us=now_us(),
                                    width=last_sent_w_h[0] or grabbed.width,
                                    height=last_sent_w_h[1] or grabbed.height,
                                    monitor_idx=mon_idx,
                                    encode_ms=0.0,
                                    is_keyframe=False,
                                    is_static=True,
                                )
                                client.slot.put(ka)
                                client.last_sent_time = now_mono
                            continue

                        cache_key = (quality, scale)
                        cached = encoded_cache.get(cache_key)
                        if cached is None:
                            enc_start = time.perf_counter()
                            jpeg_bytes, out_w, out_h = encoder.encode(
                                grabbed, quality=quality, scale=scale
                            )
                            enc_ms = (time.perf_counter() - enc_start) * 1000.0
                            enc_ms_sum += enc_ms
                            if enc_ms > enc_ms_max:
                                enc_ms_max = enc_ms
                            enc_calls += 1
                            cached = (jpeg_bytes, out_w, out_h, enc_ms)
                            encoded_cache[cache_key] = cached
                            with self._stats_lock:
                                self._last_encode_ms = enc_ms
                        jpeg_bytes, out_w, out_h, enc_ms = cached
                        last_sent_w_h = (out_w, out_h)

                        self._frame_seq += 1
                        pending = PendingFrame(
                            msg_type=MessageType.VIDEO_FRAME,
                            codec=encoder.codec_type,
                            payload=jpeg_bytes,
                            seq=self._frame_seq,
                            timestamp_us=grabbed.timestamp_us,
                            width=out_w,
                            height=out_h,
                            monitor_idx=mon_idx,
                            encode_ms=enc_ms,
                            is_keyframe=True,
                            is_static=False,
                        )
                        dropped = client.slot.put(pending)
                        if dropped:
                            with self._stats_lock:
                                self._total_dropped += 1
                        sent_count += 1
                        with client._lock:
                            client.last_sent_time = now_mono
                            client.needs_keyframe = False
                            client.last_monitor = mon_idx
                            client.last_quality = quality
                            client.last_scale = scale
                            client.last_signature = sig

                waited_ms = self._pace_until(next_deadline)
                wait_ms_sum += waited_ms
                tick_calls += 1

                now_perf = time.perf_counter()
                elapsed_win = now_perf - fps_window_start
                if elapsed_win >= 1.0:
                    cap_fps = cap_count / elapsed_win
                    sent_fps = sent_count / elapsed_win
                    with self._stats_lock:
                        self._capture_fps = cap_fps
                        self._sent_fps = sent_fps
                        send_cnt = self._perf_send_count
                        send_sum = self._perf_send_ms_sum
                        send_max = self._perf_send_ms_max
                        send_bytes = self._perf_send_bytes
                        self._perf_send_count = 0
                        self._perf_send_ms_sum = 0.0
                        self._perf_send_ms_max = 0.0
                        self._perf_send_bytes = 0
                        total_drop = self._total_dropped

                    if self._debug_perf:
                        avg_grab = grab_ms_sum / max(1, grab_calls)
                        avg_sig = sig_ms_sum / max(1, sig_calls)
                        avg_enc = enc_ms_sum / max(1, enc_calls)
                        avg_send = send_sum / max(1, send_cnt)
                        avg_wait = wait_ms_sum / max(1, tick_calls)
                        avg_kb = (send_bytes / max(1, send_cnt)) / 1024.0
                        logger.info(
                            "[PERF srv] fps=%.1f/%d cap=%.1f | grab=%.2f(max %.2f)ms sig=%.2fms "
                            "enc=%.2f(max %.2f)ms encrypt_send=%.2f(max %.2f)ms wait=%.2fms | "
                            "avg=%.1fKB static=%d drop=%d res=%dx%d backend=%s/%s",
                            sent_fps,
                            max_fps,
                            cap_fps,
                            avg_grab,
                            grab_ms_max,
                            avg_sig,
                            avg_enc,
                            enc_ms_max,
                            avg_send,
                            send_max,
                            avg_wait,
                            avg_kb,
                            static_skip_win,
                            total_drop,
                            last_sent_w_h[0],
                            last_sent_w_h[1],
                            capturer.backend_name,
                            encoder.backend_name,
                        )

                    fps_window_start = now_perf
                    cap_count = 0
                    sent_count = 0
                    static_skip_win = 0
                    grab_ms_sum = 0.0
                    grab_ms_max = 0.0
                    grab_calls = 0
                    sig_ms_sum = 0.0
                    sig_calls = 0
                    enc_ms_sum = 0.0
                    enc_ms_max = 0.0
                    enc_calls = 0
                    wait_ms_sum = 0.0
                    tick_calls = 0

        except Exception as exc:
            self._last_error = str(exc)
            logger.exception("Fatal capture worker error: %s", exc)
            self._broadcast_error("capture_fatal", str(exc))
        finally:
            last_frames_by_monitor.clear()
            last_sig_by_monitor.clear()
            if capturer is not None:
                try:
                    capturer.close()
                except Exception:
                    pass
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass
            with self._stats_lock:
                self._capture_fps = 0.0
                self._sent_fps = 0.0
            self._active_capture_backend = "idle"
            logger.info("On-demand capture stopped (last monitor=%d)", last_monitor_idx)
