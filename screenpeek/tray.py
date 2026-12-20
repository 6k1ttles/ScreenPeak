"""System tray (Windows) / menu bar status item (macOS) via pystray.

On macOS, enforces ``NSApplicationActivationPolicyAccessory`` so ScreenPeek
lives exclusively in the status bar and does not clutter the Dock.
"""

from __future__ import annotations

import logging
import sys
import threading
from typing import Callable

from PIL import Image, ImageDraw

from .config import format_hotkey_display
from .discovery import PeerInfo

logger = logging.getLogger(__name__)

try:
    import pystray  # type: ignore[import-not-found]
    from pystray import Menu, MenuItem

    _PYSTRAY_AVAILABLE = True
except ImportError:  # pragma: no cover
    pystray = None  # type: ignore[assignment]
    Menu = None  # type: ignore[assignment]
    MenuItem = None  # type: ignore[assignment]
    _PYSTRAY_AVAILABLE = False


def set_macos_accessory_policy() -> bool:
    """Hide ScreenPeek from the macOS Dock (NSApplicationActivationPolicyAccessory)."""
    if sys.platform != "darwin":
        return False
    try:
        import AppKit  # type: ignore[import-not-found]

        ns_app = AppKit.NSApplication.sharedApplication()
        ok = bool(ns_app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory))
        logger.debug("NSApplicationActivationPolicyAccessory applied: %s", ok)
        return ok
    except Exception as exc:
        logger.debug("Could not apply macOS accessory activation policy: %s", exc)
        return False


def create_tray_icon_image(size: int = 64, *, active: bool = True) -> Image.Image:
    """Generate a crisp ScreenPeek 'eye-screen' icon programmatically (no asset files)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    bg_color = (17, 24, 39, 255) if active else (55, 65, 81, 255)
    border_color = (56, 189, 248, 255) if active else (156, 163, 175, 255)
    draw.rounded_rectangle(
        (pad, pad, size - pad, size - pad),
        radius=size // 4,
        fill=bg_color,
        outline=border_color,
        width=max(2, size // 18),
    )

    # Eye outline (almond viewport)
    cx = size // 2
    cy = size // 2
    rx = int(size * 0.30)
    ry = int(size * 0.18)
    draw.arc(
        (cx - rx, cy - ry, cx + rx, cy + ry),
        start=180,
        end=360,
        fill=(248, 250, 252, 255),
        width=max(2, size // 16),
    )
    draw.arc(
        (cx - rx, cy - ry, cx + rx, cy + ry),
        start=0,
        end=180,
        fill=(248, 250, 252, 255),
        width=max(2, size // 16),
    )

    # Cyan iris + crisp pupil
    iris_r = max(4, size // 8)
    draw.ellipse(
        (cx - iris_r, cy - iris_r, cx + iris_r, cy + iris_r),
        fill=(56, 189, 248, 255),
    )
    pupil_r = max(2, size // 16)
    draw.ellipse(
        (cx - pupil_r, cy - pupil_r, cx + pupil_r, cy + pupil_r),
        fill=(15, 23, 42, 255),
    )
    return img


class TrayManager:
    """Cross-platform pystray wrapper for ScreenPeek."""

    def __init__(
        self,
        *,
        hotkey: str,
        server_port: int,
        on_toggle_viewer: Callable[[], None],
        on_connect_self: Callable[[], None],
        on_connect_peer: Callable[[PeerInfo], None],
        on_toggle_pause: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._hotkey = hotkey
        self._server_port = server_port
        self._on_toggle_viewer = on_toggle_viewer
        self._on_connect_self = on_connect_self
        self._on_connect_peer = on_connect_peer
        self._on_toggle_pause = on_toggle_pause
        self._on_open_settings = on_open_settings
        self._on_quit = on_quit

        self._peers: list[PeerInfo] = []
        self._status_text = f"Готово · порт {server_port}"
        self._available_update: str = ""
        self._icon: object | None = None
        self._thread: threading.Thread | None = None

    @property
    def available(self) -> bool:
        return _PYSTRAY_AVAILABLE

    @staticmethod
    def _make_action(callback: Callable[[], None]) -> Callable[[object, object], None]:
        """Return a 2-arg pystray MenuItem callback (pystray enforces 0 <= co_argcount <= 2)."""

        def _action(_icon: object, _item: object) -> None:
            callback()

        return _action

    def _make_peer_action(self, target_peer: PeerInfo) -> Callable[[object, object], None]:
        """Return a 2-arg pystray MenuItem callback bound to ``target_peer``."""

        def _action(_icon: object, _item: object) -> None:
            self._on_connect_peer(target_peer)

        return _action

    def _build_menu(self) -> object:
        assert Menu is not None and MenuItem is not None
        hotkey_label = format_hotkey_display(self._hotkey)

        peer_items: list[object] = [
            MenuItem("Этот экран (локально)", self._make_action(self._on_connect_self)),
        ]
        if self._peers:
            peer_items.append(Menu.SEPARATOR)
            for peer in self._peers:
                label = f"{peer.device_name} ({peer.host}:{peer.port})"
                peer_items.append(MenuItem(label, self._make_peer_action(peer)))
        else:
            peer_items.append(MenuItem("Устройства в сети не найдены", None, enabled=False))

        menu_items: list[object] = [
            MenuItem(
                f"Показать / скрыть окно ({hotkey_label})",
                self._make_action(self._on_toggle_viewer),
                default=True,
            ),
            MenuItem("Подключиться к…", Menu(*peer_items)),
            MenuItem("Пауза / продолжить", self._make_action(self._on_toggle_pause)),
            Menu.SEPARATOR,
            MenuItem(self._status_text, None, enabled=False),
            MenuItem("Настройки…", self._make_action(self._on_open_settings)),
        ]
        if self._available_update:
            menu_items.append(
                MenuItem(
                    f"Доступно обновление {self._available_update} ↑",
                    self._make_action(self._on_open_settings),
                )
            )
        menu_items.extend(
            [
                Menu.SEPARATOR,
                MenuItem("Выйти из ScreenPeak", self._make_action(self._on_quit)),
            ]
        )
        return Menu(*menu_items)

    def _create_icon(self) -> object:
        assert pystray is not None
        image = create_tray_icon_image(64, active=True)
        return pystray.Icon(
            "ScreenPeak",
            image,
            f"ScreenPeak — {self._status_text}",
            menu=self._build_menu(),
        )

    def update_peers(self, peers: list[PeerInfo]) -> None:
        self._peers = list(peers)
        self._refresh_menu()

    def update_hotkey(self, hotkey: str) -> None:
        self._hotkey = hotkey
        self._refresh_menu()

    def update_status(self, text: str) -> None:
        self._status_text = text
        icon = self._icon
        if icon is not None:
            try:
                icon.title = f"ScreenPeak — {text}"  # type: ignore[attr-defined]
            except Exception:
                pass
        self._refresh_menu()

    def notify_update(self, version_label: str) -> None:
        """Show a tray notification and menu item when a newer release is available."""
        self._available_update = version_label
        self._refresh_menu()
        icon = self._icon
        if icon is not None:
            try:
                icon.notify(  # type: ignore[attr-defined]
                    f"Вышла версия {version_label}. Нажмите на версию в окне или откройте «Настройки».",
                    "ScreenPeak — доступно обновление",
                )
            except Exception:
                logger.debug("Tray notification unavailable", exc_info=True)

    def notify_incoming_request(self, device_name: str, ip: str) -> None:
        """Notify the user about an incoming screen-view connection request."""
        icon = self._icon
        if icon is not None:
            try:
                label = f"{device_name} ({ip})" if ip else device_name
                icon.notify(  # type: ignore[attr-defined]
                    f"Запрос на просмотр экрана от {label}",
                    "ScreenPeak — входящее подключение",
                )
            except Exception:
                logger.debug("Tray notification unavailable", exc_info=True)

    def _refresh_menu(self) -> None:
        icon = self._icon
        if icon is None or not _PYSTRAY_AVAILABLE:
            return
        try:
            icon.menu = self._build_menu()  # type: ignore[attr-defined]
            icon.update_menu()  # type: ignore[attr-defined]
        except Exception:
            pass

    def start_threaded(self) -> bool:
        """Start pystray in a daemon thread (used on Windows/Linux alongside pywebview)."""
        if not _PYSTRAY_AVAILABLE:
            logger.warning("pystray is not installed; tray icon disabled")
            return False
        if self._thread is not None and self._thread.is_alive():
            return True

        icon = self._create_icon()
        self._icon = icon

        def _runner() -> None:
            try:
                icon.run()  # type: ignore[attr-defined]
            except Exception as exc:
                logger.warning("Tray loop exited: %s", exc)

        self._thread = threading.Thread(target=_runner, name="screenpeek-tray", daemon=True)
        self._thread.start()
        return True

    def run_blocking(self) -> None:
        """Run pystray on the current (main) thread (used on macOS)."""
        if not _PYSTRAY_AVAILABLE:
            logger.warning("pystray is not installed; cannot start macOS status bar icon")
            return
        set_macos_accessory_policy()
        icon = self._create_icon()
        self._icon = icon
        icon.run()  # type: ignore[attr-defined]

    def stop(self) -> None:
        icon = self._icon
        if icon is not None:
            try:
                icon.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._icon = None
