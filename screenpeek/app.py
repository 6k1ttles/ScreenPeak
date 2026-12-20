"""Main application orchestrator: server, mDNS, global hotkey, tray, and viewer."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import (
    ScreenPeekConfig,
    default_config_path,
    load_config,
    normalize_hotkey_for_pynput,
)
from .discovery import PeerInfo, ScreenPeekDiscovery
from .peers import PeerStore
from .server import ScreenPeekServer
from .tray import TrayManager, set_macos_accessory_policy
from .updater import check_latest_release_sync
from .viewer import MacOSViewerProxy, ViewerWindowManager

logger = logging.getLogger(__name__)

try:
    from pynput import keyboard as _pynput_keyboard  # type: ignore[import-not-found]

    _PYNPUT_AVAILABLE = True
except ImportError:  # pragma: no cover
    _pynput_keyboard = None  # type: ignore[assignment]
    _PYNPUT_AVAILABLE = False


def parse_host_port(raw: str, default_port: int) -> tuple[str, int]:
    """Parse 'host' or 'host:port' strings cleanly."""
    value = raw.strip()
    if ":" in value and not value.startswith("["):
        host, port_str = value.rsplit(":", 1)
        return host.strip(), int(port_str.strip())
    if value.startswith("[") and "]:" in value:
        host, port_str = value[1:].split("]:", 1)
        return host.strip(), int(port_str.strip())
    return value, default_port


class GlobalHotkeyListener:
    """Global toggle hotkey backed by pynput.keyboard.GlobalHotKeys."""

    def __init__(self, hotkey: str, on_trigger: Any) -> None:
        self._hotkey = hotkey
        self._on_trigger = on_trigger
        self._listener: Any = None
        self._lock = threading.Lock()

    def start(self) -> bool:
        if not _PYNPUT_AVAILABLE:
            logger.warning("pynput is not installed; global hotkey disabled")
            return False
        with self._lock:
            self._stop_locked()
            try:
                spec = normalize_hotkey_for_pynput(self._hotkey)
                listener = _pynput_keyboard.GlobalHotKeys({spec: self._on_trigger})
                listener.daemon = True
                listener.start()
                self._listener = listener
                logger.info("Global hotkey registered: %s (%s)", self._hotkey, spec)
                return True
            except Exception as exc:
                logger.warning("Failed to register global hotkey %r: %s", self._hotkey, exc)
                self._listener = None
                return False

    def update(self, hotkey: str) -> bool:
        self._hotkey = hotkey
        return self.start()

    def _stop_locked(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


class ScreenPeekApp:
    """Coordinates all Phase 1 ScreenPeek subsystems."""

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        self_view: bool = False,
        target: str | None = None,
        port_override: int | None = None,
        monitor_override: int | None = None,
        fps_override: int | None = None,
        quality_override: int | None = None,
        scale_override: float | None = None,
        server_only: bool = False,
        viewer_only: bool = False,
        no_tray: bool = False,
        debug: bool = False,
        debug_perf: bool = False,
    ) -> None:
        self._config_path = Path(config_path) if config_path else default_config_path()
        self._config: ScreenPeekConfig = load_config(self._config_path)
        self._peer_store = PeerStore(self._config_path.parent / "devices.json")
        self._debug = debug
        self._debug_perf = debug_perf
        self._self_view = self_view
        self._server_only = server_only
        self._viewer_only = viewer_only
        self._no_tray = no_tray

        if port_override is not None:
            self._config.port = max(1024, min(65535, int(port_override)))
        if monitor_override is not None:
            self._config.selected_monitor = max(0, int(monitor_override))
        if fps_override is not None:
            self._config.target_fps = max(1, min(60, int(fps_override)))
        if quality_override is not None:
            self._config.jpeg_quality = max(20, min(95, int(quality_override)))
        if scale_override is not None:
            self._config.scale = max(0.25, min(1.0, float(scale_override)))
        if self_view:
            self._config.enable_server = True
            self._viewer_only = False
        if server_only:
            self._config.enable_server = True
        if viewer_only:
            self._config.enable_server = False

        self._initial_target: tuple[str, int, bool] | None = None
        if target:
            host, port = parse_host_port(target, self._config.port)
            self._initial_target = (host, port, host in ("127.0.0.1", "localhost"))
        elif self_view:
            self._initial_target = ("127.0.0.1", self._config.port, True)

        self._server: ScreenPeekServer | None = None
        self._server_loop: asyncio.AbstractEventLoop | None = None
        self._server_thread: threading.Thread | None = None
        self._server_ready = threading.Event()

        self._discovery: ScreenPeekDiscovery | None = None
        self._hotkey: GlobalHotkeyListener | None = None
        self._tray: TrayManager | None = None
        self._viewer: ViewerWindowManager | MacOSViewerProxy | None = None
        self._update_timer: threading.Timer | None = None
        self._shutdown_event = threading.Event()
        self._stopped = False

    def _start_server(self) -> int:
        if not self._config.enable_server:
            return self._config.port

        self._server = ScreenPeekServer(
            self._config,
            peer_store=self._peer_store,
            on_host_state_changed=self._on_host_state_changed,
            on_incoming_request=self._on_incoming_request,
            require_auth=False,
            debug_perf=self._debug_perf,
        )
        self._server_ready.clear()

        def _server_runner() -> None:
            assert self._server is not None
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._server_loop = loop
            try:
                loop.run_until_complete(self._server.start())
                self._server_ready.set()
                loop.run_forever()
            except Exception as exc:
                logger.exception("Server failed to start: %s", exc)
                self._server_ready.set()
            finally:
                try:
                    loop.run_until_complete(self._server.stop())
                except Exception:
                    pass
                loop.close()

        self._server_thread = threading.Thread(target=_server_runner, name="screenpeek-server", daemon=True)
        self._server_thread.start()
        self._server_ready.wait(timeout=5.0)
        port = self._server.port if self._server else self._config.port

        if self._self_view:
            self._initial_target = ("127.0.0.1", port, True)
        return port

    def _stop_server(self) -> None:
        loop = self._server_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._server_thread is not None:
            self._server_thread.join(timeout=1.5)
            self._server_thread = None
        self._server = None

    def _on_host_state_changed(self, state: dict[str, Any]) -> None:
        if self._viewer is not None:
            self._viewer.set_host_state(state)

    def _on_incoming_request(self, req: dict[str, Any]) -> None:
        name = str(req.get("device_name") or req.get("ip") or "Устройство")
        ip = str(req.get("ip") or "")
        if self._tray is not None:
            self._tray.notify_incoming_request(name, ip)
        if self._viewer is not None:
            self._viewer.show()

    def _on_host_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._server is None:
            return {"ok": False, "error": "Сервер не запущен"}
        return self._server.handle_host_action(action, payload)

    def _on_peers_changed(self, peers: list[PeerInfo]) -> None:
        if self._tray is not None:
            self._tray.update_peers(peers)
            port = self._server.port if self._server else self._config.port
            self._tray.update_status(f"Устройств: {len(peers)} · порт {port}")
        if self._viewer is not None:
            self._viewer.update_peers(peers)

    def _start_discovery(self, bound_port: int) -> None:
        if not self._config.enable_discovery:
            return
        fp = self._server.security.fingerprint if self._server else ""
        self._discovery = ScreenPeekDiscovery(
            device_id=self._config.device_id,
            device_name=self._config.device_name,
            port=bound_port,
            fingerprint=fp,
            advertise_server=self._config.enable_server,
            encrypted=self._config.enable_encryption,
            on_peers_changed=self._on_peers_changed,
        )
        self._discovery.start()

    def _on_config_saved(self, new_cfg: ScreenPeekConfig) -> None:
        old_hotkey = self._config.hotkey
        self._config = new_cfg
        if self._server is not None:
            self._server.update_config(new_cfg)
        if self._discovery is not None and self._server is not None:
            self._discovery.update_metadata(
                device_name=new_cfg.device_name,
                port=self._server.port,
                fingerprint=self._server.security.fingerprint,
                encrypted=new_cfg.enable_encryption,
            )
        if self._hotkey is not None and new_cfg.hotkey != old_hotkey:
            self._hotkey.update(new_cfg.hotkey)
        if self._tray is not None and new_cfg.hotkey != old_hotkey:
            self._tray.update_hotkey(new_cfg.hotkey)

    def _handle_toggle_viewer(self) -> None:
        if self._viewer is not None:
            self._viewer.toggle()

    def _handle_connect_self(self) -> None:
        if self._viewer is not None:
            self._viewer.connect_self()

    def _handle_connect_peer(self, peer: PeerInfo) -> None:
        if self._viewer is not None:
            self._viewer.connect(peer.host, peer.port, is_self_view=False)

    def _handle_toggle_pause(self) -> None:
        if self._viewer is not None:
            self._viewer.toggle_pause()

    def _handle_open_settings(self) -> None:
        if self._viewer is not None:
            self._viewer.open_settings()

    def _schedule_startup_update_check(self, delay_sec: float = 4.0) -> None:
        """Run one quiet update check shortly after launch and notify via tray if newer."""

        def _worker() -> None:
            if self._shutdown_event.is_set():
                return
            result = check_latest_release_sync(current_version=__version__)
            if self._shutdown_event.is_set():
                return
            if self._viewer is not None:
                self._viewer.set_update_result(result)
            if result.ok and result.update_available and result.release is not None:
                ver = result.release.display_version
                logger.info("Update available: %s (current v%s)", ver, __version__)
                if self._tray is not None:
                    self._tray.notify_update(ver)

        timer = threading.Timer(delay_sec, _worker)
        timer.daemon = True
        self._update_timer = timer
        timer.start()

    def request_shutdown(self, *, force_exit: bool = False) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._shutdown_event.set()
        logger.info("Shutting down ScreenPeak (force_exit=%s)...", force_exit)

        # Failsafe timer prevents macOS/Windows process lingering in Activity Monitor / Task Manager.
        def _failsafe() -> None:
            import os

            logger.warning("Failsafe exit triggered (os._exit(0))")
            os._exit(0)

        guard = threading.Timer(1.2 if force_exit else 2.2, _failsafe)
        guard.daemon = True
        guard.start()

        if self._update_timer is not None:
            self._update_timer.cancel()
            self._update_timer = None
        if self._hotkey is not None:
            self._hotkey.stop()
        if self._discovery is not None:
            self._discovery.stop()
        self._stop_server()
        if isinstance(self._viewer, MacOSViewerProxy):
            self._viewer.stop()
        elif isinstance(self._viewer, ViewerWindowManager):
            self._viewer.destroy_windows()
        if self._tray is not None:
            self._tray.stop()
        if force_exit:
            import os

            os._exit(0)

    def run(self) -> int:
        """Start ScreenPeek according to CLI flags and current platform."""
        bound_port = self._start_server()
        self._start_discovery(bound_port)

        if self._server_only:
            logger.info("Running in server-only mode on port %d (Ctrl+C to stop)", bound_port)
            if sys.platform == "darwin":
                set_macos_accessory_policy()
            try:
                signal.signal(signal.SIGINT, lambda *_: self._shutdown_event.set())
                signal.signal(signal.SIGTERM, lambda *_: self._shutdown_event.set())
            except Exception:
                pass
            try:
                while not self._shutdown_event.is_set():
                    time.sleep(0.25)
            except KeyboardInterrupt:
                pass
            finally:
                self.request_shutdown()
            return 0

        self._hotkey = GlobalHotkeyListener(self._config.hotkey, self._handle_toggle_viewer)
        self._hotkey.start()

        start_visible = bool(self._self_view or self._initial_target is not None or self._no_tray)

        if not self._no_tray:
            self._tray = TrayManager(
                hotkey=self._config.hotkey,
                server_port=bound_port,
                on_toggle_viewer=self._handle_toggle_viewer,
                on_connect_self=self._handle_connect_self,
                on_connect_peer=self._handle_connect_peer,
                on_toggle_pause=self._handle_toggle_pause,
                on_open_settings=self._handle_open_settings,
                on_quit=self.request_shutdown,
            )

        if sys.platform == "darwin" and self._tray is not None and self._tray.available:
            # macOS: pystray owns Cocoa's main thread; pywebview runs in a spawned child process.
            set_macos_accessory_policy()
            proxy = MacOSViewerProxy(
                self._config,
                config_path=self._config_path,
                server_port=bound_port,
                on_config_saved=self._on_config_saved,
                on_host_action=self._on_host_action,
                on_quit=lambda: self.request_shutdown(force_exit=True),
                start_visible=start_visible,
                initial_target=self._initial_target,
                debug=self._debug,
                debug_perf=self._debug_perf,
            )
            self._viewer = proxy
            proxy.start()
            if self._server is not None:
                proxy.set_host_state(self._server.get_host_state())
            if self._discovery is not None:
                proxy.update_peers(self._discovery.list_peers())
            self._schedule_startup_update_check()
            try:
                self._tray.run_blocking()
            finally:
                self.request_shutdown(force_exit=False)
            return 0

        # Windows / Linux (or macOS with --no-tray): pywebview owns the main thread, pystray is threaded.
        if self._tray is not None:
            self._tray.start_threaded()

        manager = ViewerWindowManager(
            self._config,
            config_path=self._config_path,
            server_port_getter=lambda: self._server.port if self._server else self._config.port,
            on_config_saved=self._on_config_saved,
            on_host_action=self._on_host_action,
            on_quit=lambda: self.request_shutdown(force_exit=True),
            start_visible=start_visible,
            initial_target=self._initial_target,
            debug=self._debug,
            debug_perf=self._debug_perf,
        )
        self._viewer = manager

        def _on_ready() -> None:
            if self._server is not None:
                manager.set_host_state(self._server.get_host_state())
            if self._discovery is not None:
                manager.update_peers(self._discovery.list_peers())
            self._schedule_startup_update_check()

        try:
            manager.run_blocking(on_ready=_on_ready)
        finally:
            self.request_shutdown(force_exit=False)
        return 0
