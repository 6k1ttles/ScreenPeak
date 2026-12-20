"""Unit tests for screenpeek.tray menu generation and pystray callback rules."""

from __future__ import annotations

import inspect
import unittest

from screenpeek.discovery import PeerInfo
from screenpeek.tray import TrayManager, create_tray_icon_image


class TestTrayMenu(unittest.TestCase):
    def _make_manager(self) -> tuple[TrayManager, dict[str, list[object]]]:
        calls: dict[str, list[object]] = {
            "toggle": [],
            "self": [],
            "peer": [],
            "pause": [],
            "settings": [],
            "quit": [],
        }
        manager = TrayManager(
            hotkey="Cmd+Option+P",
            server_port=47821,
            on_toggle_viewer=lambda: calls["toggle"].append(True),
            on_connect_self=lambda: calls["self"].append(True),
            on_connect_peer=lambda p: calls["peer"].append(p),
            on_toggle_pause=lambda: calls["pause"].append(True),
            on_open_settings=lambda: calls["settings"].append(True),
            on_quit=lambda: calls["quit"].append(True),
        )
        return manager, calls

    def test_menu_with_peers_passes_pystray_action_validation(self) -> None:
        manager, calls = self._make_manager()
        if not manager.available:
            self.skipTest("pystray is not installed")

        peer_a = PeerInfo(device_id="aaa111", device_name="MacBook", host="192.168.1.10", port=47821)
        peer_b = PeerInfo(device_id="bbb222", device_name="Desktop", host="192.168.1.20", port=47821)
        manager.update_peers([peer_a, peer_b])

        menu = manager._build_menu()
        items = list(menu.items)  # type: ignore[attr-defined]
        self.assertGreaterEqual(len(items), 6)

        # Verify every MenuItem callback (including nested submenu) has <= 2 args.
        submenu_items = []
        for item in items:
            if item.submenu is not None:
                submenu_items.extend(list(item.submenu.items))
            elif item._action is not None:
                argcount = item._action.__code__.co_argcount - (
                    1 if inspect.ismethod(item._action) else 0
                )
                self.assertLessEqual(argcount, 2, f"Too many args on {item.text}: {argcount}")

        peer_actions = [it for it in submenu_items if it.text in (
            "MacBook (192.168.1.10:47821)",
            "Desktop (192.168.1.20:47821)",
        )]
        self.assertEqual(len(peer_actions), 2)

        for it in peer_actions:
            it(None)  # invokes pystray wrapper -> _action(icon, item)

        self.assertEqual(calls["peer"], [peer_a, peer_b])

    def test_menu_without_peers_and_icon_generation(self) -> None:
        manager, _ = self._make_manager()
        if not manager.available:
            self.skipTest("pystray is not installed")

        menu = manager._build_menu()
        self.assertTrue(len(list(menu.items)) > 0)  # type: ignore[attr-defined]

        img = create_tray_icon_image(64)
        self.assertEqual(img.size, (64, 64))
        self.assertEqual(img.mode, "RGBA")


if __name__ == "__main__":
    unittest.main()
