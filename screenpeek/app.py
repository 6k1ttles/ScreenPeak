"""Main application orchestrator: server, mDNS, global hotkey, tray, and viewer."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import (
    ScreenPeekConfig,
    default_config_path,
    load_config,
    normalize_hotkey_for_pynput,
)
from .discovery import PeerInfo, ScreenPeekDiscovery
from .instance import SingleInstanceGuard
from .peers import PeerStore
from .server import ScreenPeekServer
from .tray import TrayManager, set_macos_accessory_policy
from .updater import check_latest_release_sync
from .viewer import MacOSViewerProxy, ViewerWindowManager

logger = logging.getLogger(__name__)


def install_macos_termination_observer(on_terminate: Callable[[], None]) -> Any:
    """Subscribe to ``NSApplicationWillTerminateNotification`` on macOS.

    Handles system-initiated "Quit & Reopen" (e.g. after granting Screen
    Recording permission in System Settings) so ScreenPeak stops its server,
    child viewer process, and single-instance lock cleanly instead of hanging.
    """
    if sys.platform != "darwin":
        return None
    try:
        import AppKit  # type: ignore[import-not-found]
        import Foundation  # type: ignore[import-not-found]

        center = Foundation.NSNotificationCenter.defaultCenter()
        name = AppKit.NSApplicationWillTerminateNotification

        def _handle(_notification: Any) -> None:
            logger.info(
                "Received NSApplicationWillTerminateNotification (pid=%d ppid=%d)",
                os.getpid(),
                os.getppid(),
            )
            on_terminate()

        observer = center.addObserverForName_object_queue_usingBlock_(name, None, None, _handle)
        logger.info("Registered macOS NSApplicationWillTerminateNotification observer")
        return observer
    except Exception as exc:
        logger.debug("Could not register macOS termination observer: %s", exc)
        return None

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
        hidden: bool = False,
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
        self._hidden = hidden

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
        self._shutdown_lock = threading.Lock()
        self._stopped = False
        self._instance_guard: SingleInstanceGuard | None = None
        self._mac_term_observer: Any = None

    def _start_server(self) -> int:
        if not self._config.enable_server:
            return self._config.port

        self._server = ScreenPeekServer(
            self._config,
            peer_store=self._peer_store,
            on_host_state_changed=self._on_host_state_changed,
            on_incoming_request=self._on_incoming_request,
            on_activate=self._handle_activate_window,
            instance_token=self._instance_guard.token if self._instance_guard else "",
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

    def _handle_activate_window(self) -> None:
        if self._viewer is not None:
            self._viewer.activate_window()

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

    def _install_signal_handlers(self) -> None:
        """Install SIGTERM/SIGINT handlers across all run modes for clean OS restart/quit."""

        def _on_signal(signum: int, _frame: Any) -> None:
            try:
                sig_name = signal.Signals(signum).name
            except Exception:
                sig_name = str(signum)
            logger.info("Received signal %s (pid=%d ppid=%d)", sig_name, os.getpid(), os.getppid())
            self._shutdown_event.set()
            if not self._server_only:
                # Run shutdown off the signal handler frame to avoid re-entrancy deadlocks.
                threading.Thread(
                    target=self.request_shutdown,
                    kwargs={"reason": f"signal:{sig_name}", "force_exit": False},
                    name="screenpeek-signal-shutdown",
                    daemon=True,
                ).start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                logger.debug("Could not install handler for %s", sig, exc_info=True)

    def _remove_macos_termination_observer(self) -> None:
        obs = self._mac_term_observer
        self._mac_term_observer = None
        if obs is None or sys.platform != "darwin":
            return
        try:
            import Foundation  # type: ignore[import-not-found]

            Foundation.NSNotificationCenter.defaultCenter().removeObserver_(obs)
        except Exception:
            pass

    def request_shutdown(self, *, reason: str = "manual", force_exit: bool = False) -> None:
        with self._shutdown_lock:
            if self._stopped:
                return
            self._stopped = True
        self._shutdown_event.set()
        t0 = time.monotonic()
        logger.info(
            "Shutting down ScreenPeak (pid=%d ppid=%d reason=%s force_exit=%s)...",
            os.getpid(),
            os.getppid(),
            reason,
            force_exit,
        )

        if self._instance_guard is not None:
            self._instance_guard.mark_shutting_down()

        # Failsafe timer prevents process lingering in Activity Monitor / Task Manager.
        def _failsafe() -> None:
            logger.warning("Failsafe exit triggered after %.2fs (reason=%s)", time.monotonic() - t0, reason)
            if self._instance_guard is not None:
                self._instance_guard.release()
            os._exit(0)

        guard = threading.Timer(1.5 if force_exit else 3.0, _failsafe)
        guard.daemon = True
        guard.start()

        def _step(label: str, fn: Any) -> None:
            st = time.monotonic()
            try:
                fn()
            except Exception:
                logger.exception("Shutdown step failed: %s", label)
            logger.info("Shutdown step done: %s (%.0fms)", label, (time.monotonic() - st) * 1000.0)

        if self._update_timer is not None:
            self._update_timer.cancel()
            self._update_timer = None
        self._remove_macos_termination_observer()
        if self._hotkey is not None:
            _step("hotkey", self._hotkey.stop)
        if self._discovery is not None:
            _step("discovery", self._discovery.stop)
        _step("server", self._stop_server)
        if isinstance(self._viewer, MacOSViewerProxy):
            _step("macos_viewer_child", self._viewer.stop)
        elif isinstance(self._viewer, ViewerWindowManager):
            _step("viewer_windows", self._viewer.destroy_windows)
        if self._tray is not None:
            _step("tray", self._tray.stop)
        if self._instance_guard is not None:
            _step("instance_guard", self._instance_guard.release)
        guard.cancel()
        logger.info("Shutdown complete (pid=%d reason=%s total=%.0fms)", os.getpid(), reason, (time.monotonic() - t0) * 1000.0)
        if force_exit:
            os._exit(0)

    def run(self) -> int:
        """Start ScreenPeak according to CLI flags and current platform."""
        if not self._server_only and not self._viewer_only:
            self._instance_guard = SingleInstanceGuard(self._config_path.parent)
            if not self._instance_guard.acquire_or_activate():
                logger.info("Duplicate launch redirected to existing instance (pid=%d)", os.getpid())
                return 0

        self._install_signal_handlers()
        bound_port = self._start_server()
        if self._instance_guard is not None:
            self._instance_guard.mark_port(bound_port)
        self._start_discovery(bound_port)

        if self._server_only:
            logger.info("Running in server-only mode on port %d (Ctrl+C to stop)", bound_port)
            if sys.platform == "darwin":
                set_macos_accessory_policy()
            try:
                while not self._shutdown_event.is_set():
                    time.sleep(0.25)
            except KeyboardInterrupt:
                pass
            finally:
                self.request_shutdown(reason="server_only_exit")
            return 0

        self._hotkey = GlobalHotkeyListener(self._config.hotkey, self._handle_toggle_viewer)
        self._hotkey.start()

        # Always show the main window on launch on BOTH Windows and macOS unless --hidden is passed.
        start_visible = not self._hidden

        if not self._no_tray:
            self._tray = TrayManager(
                hotkey=self._config.hotkey,
                server_port=bound_port,
                on_toggle_viewer=self._handle_toggle_viewer,
                on_connect_self=self._handle_connect_self,
                on_connect_peer=self._handle_connect_peer,
                on_toggle_pause=self._handle_toggle_pause,
                on_open_settings=self._handle_open_settings,
                on_quit=lambda: self.request_shutdown(reason="tray_quit", force_exit=True),
            )

        if sys.platform == "darwin" and self._tray is not None and self._tray.available:
            # macOS: pystray owns Cocoa's main thread; pywebview runs in a spawned child process.
            set_macos_accessory_policy()
            self._mac_term_observer = install_macos_termination_observer(
                lambda: self.request_shutdown(reason="macos:willTerminate", force_exit=False)
            )
            proxy = MacOSViewerProxy(
                self._config,
                config_path=self._config_path,
                server_port=bound_port,
                on_config_saved=self._on_config_saved,
                on_host_action=self._on_host_action,
                on_quit=lambda: self.request_shutdown(reason="viewer_quit", force_exit=True),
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
                self.request_shutdown(reason="tray_loop_exit", force_exit=False)
            return 0

        # Windows / Linux (or macOS with --no-tray): pywebview owns the main thread, pystray is threaded.
        if sys.platform == "darwin":
            self._mac_term_observer = install_macos_termination_observer(
                lambda: self.request_shutdown(reason="macos:willTerminate", force_exit=False)
            )
        if self._tray is not None:
            self._tray.start_threaded()

        manager = ViewerWindowManager(
            self._config,
            config_path=self._config_path,
            server_port_getter=lambda: self._server.port if self._server else self._config.port,
            on_config_saved=self._on_config_saved,
            on_host_action=self._on_host_action,
            on_quit=lambda: self.request_shutdown(reason="viewer_quit", force_exit=True),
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
            self.request_shutdown(reason="webview_loop_exit", force_exit=False)
        return 0
