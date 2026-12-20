"""aiohttp WebSocket streaming server (/stream) and REST info endpoint (/info).

Supports zero-config LAN pairing (approval prompt + temporary trust + temporary
block + persistent device history via PeerStore) and automatic per-session
X25519 + AES-256-GCM encryption. Legacy Bearer auth can still be enforced via
``require_auth=True``.
"""

from __future__ import annotations

import asyncio
import ctypes
import hmac
import logging
import platform
import secrets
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
from .crypto import SecurityContext, derive_session_cipher, generate_ephemeral_keypair
from .peers import PeerStore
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

APPROVAL_TIMEOUT_SEC = 90.0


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
        dropped = False
        with self._lock:
            existing = self._item
            if existing is not None:
                if frame.msg_type == MessageType.VIDEO_KEEPALIVE and existing.msg_type == MessageType.VIDEO_FRAME:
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
class PendingApproval:
    """Incoming connection waiting for host approve / decline / block."""

    request_id: str
    device_id: str
    device_name: str
    ip: str
    platform: str
    session_count: int
    created_at: float
    event: asyncio.Event
    decision: str = "pending"  # pending | approve | decline | block
    trust_minutes: float = 0.0
    block_minutes: float = 60.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "ip": self.ip,
            "platform": self.platform,
            "session_count": self.session_count,
            "created_at": self.created_at,
        }


@dataclass
class ClientSession:
    """State for a single connected WebSocket viewer."""

    client_id: int
    ws: web.WebSocketResponse
    slot: LatestFrameSlot
    device_id: str = ""
    device_name: str = ""
    remote_ip: str = ""
    platform: str = ""
    connected_at: float = field(default_factory=time.time)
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
    session_id: str = field(default_factory=lambda: secrets.token_hex(4))
    close_reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def to_active_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "session_id": self.session_id,
            "device_id": self.device_id,
            "device_name": self.device_name or self.remote_ip or f"Клиент #{self.client_id}",
            "ip": self.remote_ip,
            "platform": self.platform,
            "connected_at": self.connected_at,
            "paused": self.paused,
        }


class ScreenPeekServer:
    """Async WebSocket/REST server for ScreenPeak Phase 1."""

    def __init__(
        self,
        config: ScreenPeekConfig,
        *,
        capturer_factory: Callable[..., ScreenCapturer] | None = None,
        encoder_factory: Callable[[], FrameEncoder] | None = None,
        peer_store: PeerStore | None = None,
        on_host_state_changed: Callable[[dict[str, Any]], None] | None = None,
        on_incoming_request: Callable[[dict[str, Any]], None] | None = None,
        on_activate: Callable[[], None] | None = None,
        instance_token: str = "",
        require_auth: bool = False,
        debug_perf: bool = False,
    ) -> None:
        self._config = config
        self._debug_perf = bool(debug_perf)
        self._require_auth = bool(require_auth)
        self._security = SecurityContext(config.shared_secret)
        self._peer_store = peer_store or PeerStore()
        self._on_host_state_changed = on_host_state_changed
        self._on_incoming_request = on_incoming_request
        self._on_activate = on_activate
        self._instance_token = str(instance_token or "")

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

        self._pending_lock = threading.Lock()
        self._pending: dict[str, PendingApproval] = {}

        self._capture_thread: threading.Thread | None = None
        self._capture_stop = threading.Event()
        self._active_capture_backend: str = "idle"
        self._monitors_cache: list[MonitorInfo] = []
        self._monitors_lock = threading.Lock()
        self._last_error: str = ""

        self._stats_lock = threading.Lock()
        self._capture_fps: float = 0.0
        self._sent_fps: float = 0.0
        self._last_encode_ms: float = 0.0
        self._total_skipped_static: int = 0
        self._total_dropped: int = 0
        self._frame_seq: int = 0
        self._perf_send_count: int = 0
        self._perf_send_ms_sum: float = 0.0
        self._perf_send_ms_max: float = 0.0
        self._perf_send_bytes: int = 0

    @property
    def security(self) -> SecurityContext:
        return self._security

    @property
    def peer_store(self) -> PeerStore:
        return self._peer_store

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
        old_secret = self._config.shared_secret
        self._config = config
        if config.shared_secret != old_secret:
            self._security = SecurityContext(config.shared_secret)
            logger.info("Server secret updated (fingerprint %s)", self._security.fingerprint)

    def get_host_state(self) -> dict[str, Any]:
        with self._pending_lock:
            pending = [p.to_dict() for p in self._pending.values()]
        with self._clients_lock:
            active = [c.to_active_dict() for c in self._clients.values() if not c.ws.closed]
        return {
            "pending_requests": pending,
            "active_sessions": active,
            "devices": self._peer_store.list_devices(),
        }

    def _emit_host_state(self) -> None:
        if self._on_host_state_changed is None:
            return
        try:
            self._on_host_state_changed(self.get_host_state())
        except Exception:
            logger.exception("on_host_state_changed callback failed")

    # ------------------------------------------------------------------
    # Host control actions (thread-safe, called from UI / IPC)
    # ------------------------------------------------------------------

    def approve_request(self, request_id: str, *, trust_minutes: float = 0.0) -> dict[str, Any]:
        with self._pending_lock:
            req = self._pending.get(str(request_id))
        if req is None:
            return {"ok": False, "error": "Запрос уже неактуален"}
        req.decision = "approve"
        req.trust_minutes = max(0.0, float(trust_minutes or 0.0))
        logger.info("Host approved request %s (device=%s trust_min=%.1f)", req.request_id, req.device_id, req.trust_minutes)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(req.event.set)
        return {"ok": True}

    def decline_request(self, request_id: str) -> dict[str, Any]:
        with self._pending_lock:
            req = self._pending.get(str(request_id))
        if req is None:
            return {"ok": False, "error": "Запрос уже неактуален"}
        req.decision = "decline"
        logger.info("Host declined request %s (device=%s)", req.request_id, req.device_id)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(req.event.set)
        return {"ok": True}

    def block_request(self, request_id: str, *, block_minutes: float = 60.0) -> dict[str, Any]:
        with self._pending_lock:
            req = self._pending.get(str(request_id))
        if req is None:
            return {"ok": False, "error": "Запрос уже неактуален"}
        req.decision = "block"
        req.block_minutes = max(1.0, min(43200.0, float(block_minutes or 60.0)))
        logger.info("Host blocked request %s (device=%s minutes=%.1f)", req.request_id, req.device_id, req.block_minutes)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(req.event.set)
        return {"ok": True}

    def _schedule_close_ws(
        self,
        ws: web.WebSocketResponse,
        message: str = "Отключено хостом",
        *,
        reason: str = "host_disconnect",
    ) -> None:
        loop = self._loop
        if loop is None or not loop.is_running() or ws.closed:
            return

        async def _close() -> None:
            try:
                await self._send_control(ws, "rejected", {"reason": reason, "message": message})
                await ws.close(code=1000, message=message.encode("utf-8", errors="ignore")[:100])
            except Exception:
                pass

        loop.call_soon_threadsafe(lambda: asyncio.create_task(_close()))

    def disconnect_client(self, client_id: int) -> dict[str, Any]:
        with self._clients_lock:
            session = self._clients.get(int(client_id))
        if session is None:
            return {"ok": False, "error": "Сессия не найдена"}
        session.close_reason = "host_disconnect"
        logger.info(
            "Host disconnecting viewer #%d (session=%s device=%s ip=%s reason=host_disconnect)",
            session.client_id,
            session.session_id,
            session.device_id,
            session.remote_ip,
        )
        self._schedule_close_ws(
            session.ws,
            "Сессия завершена принимающим компьютером.",
            reason="host_disconnect",
        )
        return {"ok": True}

    def disconnect_all_clients(self) -> dict[str, Any]:
        with self._clients_lock:
            sessions = list(self._clients.values())
        for session in sessions:
            session.close_reason = "host_disconnect"
            logger.info(
                "Host disconnecting viewer #%d (session=%s device=%s ip=%s reason=host_disconnect)",
                session.client_id,
                session.session_id,
                session.device_id,
                session.remote_ip,
            )
            self._schedule_close_ws(
                session.ws,
                "Сессия завершена принимающим компьютером.",
                reason="host_disconnect",
            )
        return {"ok": True, "count": len(sessions)}

    def block_device(self, device_id: str, *, minutes: float = 60.0) -> dict[str, Any]:
        did = str(device_id).strip()
        if not did:
            return {"ok": False, "error": "Не указан ID устройства"}
        mins = max(1.0, min(43200.0, float(minutes or 60.0)))
        rec = self._peer_store.set_block(did, mins)
        with self._clients_lock:
            active_for_device = [c for c in self._clients.values() if c.device_id == did]
        for session in active_for_device:
            session.close_reason = "blocked"
            logger.info(
                "Blocking active viewer #%d (session=%s device=%s minutes=%.1f)",
                session.client_id,
                session.session_id,
                session.device_id,
                mins,
            )
            self._schedule_close_ws(
                session.ws,
                f"Устройство заблокировано на {int(mins)} мин.",
                reason="blocked",
            )
        self._emit_host_state()
        return {"ok": True, "device": rec.to_dict()}

    def unblock_device(self, device_id: str) -> dict[str, Any]:
        rec = self._peer_store.unblock(device_id)
        self._emit_host_state()
        return {"ok": rec is not None, "device": rec.to_dict() if rec else None}

    def set_trust(self, device_id: str, *, minutes: float = 60.0) -> dict[str, Any]:
        did = str(device_id).strip()
        if not did:
            return {"ok": False, "error": "Не указан ID устройства"}
        rec = self._peer_store.set_trust(did, max(0.0, float(minutes or 0.0)))
        self._emit_host_state()
        return {"ok": True, "device": rec.to_dict()}

    def clear_trust(self, device_id: str) -> dict[str, Any]:
        rec = self._peer_store.clear_trust(device_id)
        self._emit_host_state()
        return {"ok": rec is not None, "device": rec.to_dict() if rec else None}

    def handle_host_action(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = payload or {}
        if action == "approve_request":
            return self.approve_request(str(data.get("request_id") or ""), trust_minutes=float(data.get("trust_minutes") or 0))
        if action == "decline_request":
            return self.decline_request(str(data.get("request_id") or ""))
        if action == "block_request":
            return self.block_request(str(data.get("request_id") or ""), block_minutes=float(data.get("block_minutes") or 60))
        if action == "disconnect_client":
            return self.disconnect_client(int(data.get("client_id") or 0))
        if action == "disconnect_all":
            return self.disconnect_all_clients()
        if action == "block_device":
            return self.block_device(str(data.get("device_id") or ""), minutes=float(data.get("minutes") or 60))
        if action == "unblock_device":
            return self.unblock_device(str(data.get("device_id") or ""))
        if action == "set_trust":
            return self.set_trust(str(data.get("device_id") or ""), minutes=float(data.get("minutes") or 60))
        if action == "clear_trust":
            return self.clear_trust(str(data.get("device_id") or ""))
        return {"ok": False, "error": f"Неизвестное действие: {action}"}

    # ------------------------------------------------------------------
    # HTTP / WebSocket lifecycle
    # ------------------------------------------------------------------

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/info", self._handle_info)
        app.router.add_get("/stream", self._handle_stream)
        app.router.add_post("/activate", self._handle_activate)
        return app

    async def _handle_activate(self, request: web.Request) -> web.Response:
        if request.remote not in ("127.0.0.1", "::1"):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        token = request.headers.get("X-ScreenPeak-Instance", "")
        if not self._instance_token or not hmac.compare_digest(token, self._instance_token):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        logger.info("Received single-instance /activate request; revealing window")
        if self._on_activate is not None:
            try:
                self._on_activate()
            except Exception:
                logger.exception("on_activate callback failed")
        return web.json_response({"ok": True})

    async def start(self) -> None:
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

        server = getattr(self._site, "_server", None)
        if server and getattr(server, "sockets", None):
            sock_addr = server.sockets[0].getsockname()
            if isinstance(sock_addr, tuple) and len(sock_addr) >= 2:
                self._bound_port = int(sock_addr[1])

        logger.info(
            "ScreenPeak server listening on %s:%d (encoder=%s, enc=%s, require_auth=%s)",
            self._config.bind_host,
            self._bound_port,
            self._encoder.backend_name,
            self._config.enable_encryption,
            self._require_auth,
        )

    async def stop(self) -> None:
        t0 = time.monotonic()
        # Cancel any pending approval waiters immediately so shutdown never hangs.
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for req in pending:
            req.decision = "shutdown"
            req.event.set()

        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()

        for client in clients:
            client.close_reason = client.close_reason or "server_shutdown"
            if client.sender_task is not None:
                client.sender_task.cancel()
            try:
                await asyncio.wait_for(
                    client.ws.close(code=1001, message=b"Server shutting down"),
                    timeout=0.5,
                )
            except Exception:
                pass

        await self._stop_capture_worker_async()
        t_cap = (time.monotonic() - t0) * 1000.0

        if self._site is not None:
            try:
                await asyncio.wait_for(self._site.stop(), timeout=0.8)
            except Exception:
                pass
            self._site = None
        if self._runner is not None:
            try:
                await asyncio.wait_for(self._runner.cleanup(), timeout=0.8)
            except Exception:
                pass
            self._runner = None
        logger.info("ScreenPeak server stopped (capture_stop=%.0fms total=%.0fms)", t_cap, (time.monotonic() - t0) * 1000.0)

    def _is_authorized(self, request: web.Request) -> bool:
        auth_header = request.headers.get("Authorization")
        return self._security.authenticator.verify_header(auth_header)

    def _probe_monitors_sync(self) -> list[MonitorInfo]:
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
        if self._require_auth and not self._is_authorized(request):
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
        bearer_ok = self._is_authorized(request)
        if self._require_auth and not bearer_ok:
            return web.Response(status=401, text="Unauthorized")

        assert self._loop is not None
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        remote_ip = str(request.remote or "")
        client_device_id = ""
        client_name = remote_ip or "Устройство"
        client_platform = ""
        client_pub = ""
        initial_hello: dict[str, Any] | None = None

        # Zero-config pairing: wait briefly for hello to identify device_id + ephemeral X25519 key.
        if not self._require_auth:
            try:
                first_msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
            except asyncio.TimeoutError:
                await ws.close(code=1008, message=b"Hello timeout")
                return ws
            if first_msg.type != WSMsgType.TEXT:
                await ws.close(code=1008, message=b"Expected hello")
                return ws
            try:
                decoded_hello = decode_control_message(first_msg.data)
            except ProtocolError as exc:
                await self._send_control(ws, "error", {"code": "bad_message", "message": str(exc)})
                await ws.close(code=1008)
                return ws
            if decoded_hello.get("type") != "hello":
                await self._send_control(ws, "error", {"code": "expected_hello", "message": "Expected hello message"})
                await ws.close(code=1008)
                return ws

            initial_hello = decoded_hello
            client_device_id = str(decoded_hello.get("device_id") or "").strip() or f"ip-{remote_ip}"
            client_name = str(decoded_hello.get("device_name") or remote_ip or "Устройство").strip()[:64]
            client_platform = str(decoded_hello.get("platform") or "").strip()[:32]
            client_pub = str(decoded_hello.get("client_pub") or "").strip()

            is_self = client_device_id == self._config.device_id
            if not is_self:
                if self._peer_store.is_blocked(client_device_id):
                    rec = self._peer_store.get(client_device_id)
                    label = rec.status()[1] if rec else "Заблокировано"
                    logger.info("Auto-rejected blocked device %s (%s) from %s", client_name, client_device_id, remote_ip)
                    await self._send_control(
                        ws,
                        "rejected",
                        {
                            "reason": "blocked",
                            "message": f"Подключение отклонено ({label}).",
                        },
                    )
                    await ws.close(code=1008, message=b"Blocked")
                    return ws

                if not self._peer_store.is_trusted(client_device_id):
                    rec = self._peer_store.record_seen(
                        client_device_id,
                        device_name=client_name,
                        ip=remote_ip,
                        platform=client_platform,
                    )
                    request_id = str(decoded_hello.get("request_id") or "").strip()[:32] or secrets.token_hex(6)
                    conn_reason = str(decoded_hello.get("connect_reason") or "manual").strip()[:32]
                    conn_attempt = int(decoded_hello.get("reconnect_attempt") or 0)
                    approval = PendingApproval(
                        request_id=request_id,
                        device_id=client_device_id,
                        device_name=client_name,
                        ip=remote_ip,
                        platform=client_platform,
                        session_count=rec.session_count,
                        created_at=time.time(),
                        event=asyncio.Event(),
                    )
                    # Deduplicate: supersede any stale pending request from the same device_id.
                    superseded: list[PendingApproval] = []
                    with self._pending_lock:
                        for old_id, old_req in list(self._pending.items()):
                            if old_req.device_id == client_device_id:
                                old_req.decision = "superseded"
                                superseded.append(self._pending.pop(old_id))
                        self._pending[request_id] = approval
                    for old_req in superseded:
                        logger.info(
                            "Superseding duplicate pending request %s from device=%s with %s",
                            old_req.request_id,
                            client_device_id,
                            request_id,
                        )
                        old_req.event.set()
                    logger.info(
                        "Incoming request %s from %s (%s, ip=%s, sessions=%d, reason=%s, attempt=%d)",
                        request_id,
                        client_name,
                        client_device_id,
                        remote_ip,
                        rec.session_count,
                        conn_reason,
                        conn_attempt,
                    )
                    await self._send_control(
                        ws,
                        "awaiting_approval",
                        {
                            "request_id": request_id,
                            "device_name": self._config.device_name,
                        },
                    )
                    self._emit_host_state()
                    if self._on_incoming_request is not None:
                        try:
                            self._on_incoming_request(approval.to_dict())
                        except Exception:
                            logger.exception("on_incoming_request callback failed")

                    deadline = time.monotonic() + APPROVAL_TIMEOUT_SEC
                    try:
                        while not approval.event.is_set() and not ws.closed and time.monotonic() < deadline:
                            try:
                                await asyncio.wait_for(approval.event.wait(), timeout=0.25)
                            except asyncio.TimeoutError:
                                continue
                    finally:
                        with self._pending_lock:
                            if self._pending.get(request_id) is approval:
                                self._pending.pop(request_id, None)
                        self._emit_host_state()

                    if ws.closed:
                        logger.info("Pending request %s cancelled by client disconnect (device=%s)", request_id, client_device_id)
                        return ws
                    if approval.decision == "superseded":
                        await self._send_control(
                            ws,
                            "rejected",
                            {
                                "reason": "superseded",
                                "message": "Запрос заменён новым подключением.",
                            },
                        )
                        await ws.close(code=1000, message=b"Superseded")
                        return ws
                    if approval.decision == "shutdown":
                        await self._send_control(
                            ws,
                            "rejected",
                            {
                                "reason": "host_disconnect",
                                "message": "Принимающий компьютер завершает работу.",
                            },
                        )
                        await ws.close(code=1001, message=b"Server shutting down")
                        return ws
                    if approval.decision == "block":
                        self._peer_store.set_block(
                            client_device_id,
                            approval.block_minutes,
                            device_name=client_name,
                            ip=remote_ip,
                            platform=client_platform,
                        )
                        self._emit_host_state()
                        await self._send_control(
                            ws,
                            "rejected",
                            {
                                "reason": "blocked",
                                "message": f"Устройство заблокировано на {int(approval.block_minutes)} мин.",
                            },
                        )
                        await ws.close(code=1008, message=b"Blocked")
                        return ws
                    if approval.decision != "approve":
                        timed_out = approval.decision == "pending"
                        reason_code = "approval_timeout" if timed_out else "declined"
                        msg_text = (
                            "Время ожидания подтверждения истекло."
                            if timed_out
                            else "Запрос на подключение отклонён."
                        )
                        logger.info("Request %s closed with reason=%s (device=%s)", request_id, reason_code, client_device_id)
                        await self._send_control(
                            ws,
                            "rejected",
                            {
                                "reason": reason_code,
                                "message": msg_text,
                            },
                        )
                        await ws.close(code=1008, message=reason_code.encode("ascii"))
                        return ws
                    if approval.trust_minutes > 0:
                        self._peer_store.set_trust(
                            client_device_id,
                            approval.trust_minutes,
                            device_name=client_name,
                            ip=remote_ip,
                            platform=client_platform,
                        )

            if not is_self:
                self._peer_store.increment_session(
                    client_device_id,
                    device_name=client_name,
                    ip=remote_ip,
                    platform=client_platform,
                )

        # Negotiate encryption: automatic X25519 session cipher when client sent client_pub,
        # else legacy shared-secret cipher if require_auth=True.
        server_pub = ""
        cipher: Any = None
        if self._config.enable_encryption:
            if client_pub:
                try:
                    priv, server_pub = generate_ephemeral_keypair()
                    cipher = derive_session_cipher(priv, client_pub)
                except Exception as exc:
                    logger.warning("X25519 handshake failed (%s); rejecting client", exc)
                    await self._send_control(ws, "error", {"code": "crypto_error", "message": str(exc)})
                    await ws.close(code=1008)
                    return ws
            elif self._require_auth:
                cipher = self._security.create_cipher()

        with self._clients_lock:
            client_id = self._next_client_id
            self._next_client_id += 1
            session = ClientSession(
                client_id=client_id,
                ws=ws,
                slot=LatestFrameSlot(self._loop),
                device_id=client_device_id,
                device_name=client_name,
                remote_ip=remote_ip,
                platform=client_platform,
                monitor_idx=self._config.selected_monitor,
                target_fps=self._config.target_fps,
                jpeg_quality=self._config.jpeg_quality,
                scale=self._config.scale,
                cipher=cipher,
            )
            if initial_hello is not None:
                self._apply_session_params(session, initial_hello)
            self._clients[client_id] = session

        logger.info(
            "Viewer #%d connected: session=%s name=%s id=%s ip=%s",
            client_id,
            session.session_id,
            client_name,
            client_device_id,
            remote_ip,
        )
        self._emit_host_state()
        session.sender_task = asyncio.create_task(self._client_sender_loop(session))

        with self._monitors_lock:
            monitors = list(self._monitors_cache)
        welcome_payload: dict[str, Any] = {
            "session_id": session.session_id,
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
        }
        if server_pub:
            welcome_payload["server_pub"] = server_pub
        await self._send_control(ws, "welcome", welcome_payload)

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

    def _apply_session_params(self, session: ClientSession, msg: dict[str, Any]) -> bool:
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
            if changed:
                session.needs_keyframe = True
                session.last_signature = None
        return changed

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
                {"code": "unsupported_in_phase1", "message": "Удалённое управление пока не поддерживается."},
            )
            return

        if msg_type in ("hello", "configure"):
            self._apply_session_params(session, msg)
            if msg_type == "hello":
                with session._lock:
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
            self._emit_host_state()
            return

        if msg_type == "resume":
            with session._lock:
                session.paused = False
                session.needs_keyframe = True
                session.last_signature = None
            await self._send_control(session.ws, "status", {"paused": False})
            self._ensure_capture_state()
            self._emit_host_state()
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
            logger.info(
                "Viewer #%d disconnected (session=%s name=%s reason=%s sent=%d)",
                client_id,
                session.session_id,
                session.device_name,
                session.close_reason or "client_close",
                session.sent_frames,
            )
        self._ensure_capture_state()
        self._emit_host_state()

    def _has_active_unpaused_clients(self) -> bool:
        with self._clients_lock:
            return any(not c.paused and not c.ws.closed for c in self._clients.values())

    def _ensure_capture_state(self) -> None:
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
            await loop.run_in_executor(None, lambda: thread.join(timeout=1.5))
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
        wait_start = time.perf_counter()
        while not self._capture_stop.is_set():
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            if remaining > 0.002:
                time.sleep(min(remaining - 0.001, 0.05))
            else:
                time.sleep(0)
        return (time.perf_counter() - wait_start) * 1000.0

    def _capture_worker_loop(self) -> None:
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
                        next_deadline = now_perf + interval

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
                        logger.info(
                            "[PERF srv] fps=%.1f/%d cap=%.1f | grab=%.2f(max %.2f)ms sig=%.2fms "
                            "enc=%.2f(max %.2f)ms encrypt_send=%.2f(max %.2f)ms wait=%.2fms | "
                            "avg=%.1fKB static=%d drop=%d res=%dx%d backend=%s/%s",
                            sent_fps,
                            max_fps,
                            cap_fps,
                            grab_ms_sum / max(1, grab_calls),
                            grab_ms_max,
                            sig_ms_sum / max(1, sig_calls),
                            enc_ms_sum / max(1, enc_calls),
                            enc_ms_max,
                            send_sum / max(1, send_cnt),
                            send_max,
                            wait_ms_sum / max(1, tick_calls),
                            (send_bytes / max(1, send_cnt)) / 1024.0,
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
