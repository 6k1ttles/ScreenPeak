"""Unit tests for screenpeek.updater."""

from __future__ import annotations

import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web

from screenpeek.updater import (
    ReleaseAsset,
    ReleaseInfo,
    _build_windows_update_cmd,
    _clean_env_for_relaunch,
    _find_macos_app_bundle,
    _github_ssl_context,
    _parse_hdiutil_mount_point,
    check_latest_release,
    download_and_apply_update,
    is_newer_version,
    parse_version,
    select_asset,
)


class TestUpdaterPure(unittest.TestCase):
    def test_parse_version_and_semver_compare(self) -> None:
        self.assertEqual(parse_version("v0.1.0"), (0, 1, 0))
        self.assertEqual(parse_version("0.10.2"), (0, 10, 2))
        self.assertEqual(parse_version("V1.2"), (1, 2))
        self.assertEqual(parse_version("v2.0.0-rc.1"), (2, 0, 0))
        self.assertEqual(parse_version("invalid"), ())
        self.assertEqual(parse_version(""), ())

        # Numeric semver comparison (NOT lexicographical string compare!).
        self.assertTrue(is_newer_version(parse_version("v0.10.0"), parse_version("v0.2.0")))
        self.assertTrue(is_newer_version(parse_version("v1.0.1"), parse_version("v1.0")))
        self.assertFalse(is_newer_version(parse_version("v0.1.0"), parse_version("v0.1.0")))
        self.assertFalse(is_newer_version(parse_version("v0.0.9"), parse_version("v0.1.0")))
        self.assertFalse(is_newer_version((), (0, 1, 0)))

    def test_select_asset_by_platform_and_https(self) -> None:
        assets = [
            {
                "name": "ScreenPeek.dmg",
                "browser_download_url": "http://example.com/ScreenPeek.dmg",  # insecure http
                "size": 1000,
            },
            {
                "name": "ScreenPeek-signed.dmg",
                "browser_download_url": "https://github.com/6k1ttles/ScreenPeak/releases/download/v0.2.0/ScreenPeek-signed.dmg",
                "size": 12_345_678,
            },
            {
                "name": "ScreenPeek.exe",
                "browser_download_url": "https://github.com/6k1ttles/ScreenPeak/releases/download/v0.2.0/ScreenPeek.exe",
                "size": 23_456_789,
            },
        ]

        mac_asset = select_asset(assets, platform_name="darwin")
        self.assertIsNotNone(mac_asset)
        assert mac_asset is not None
        self.assertEqual(mac_asset.name, "ScreenPeek-signed.dmg")
        self.assertTrue(mac_asset.download_url.startswith("https://"))

        win_asset = select_asset(assets, platform_name="win32")
        self.assertIsNotNone(win_asset)
        assert win_asset is not None
        self.assertEqual(win_asset.name, "ScreenPeek.exe")

        self.assertIsNone(select_asset(assets, platform_name="linux"))
        self.assertIsNone(select_asset([], platform_name="win32"))

    def test_github_ssl_context(self) -> None:
        ctx = _github_ssl_context(platform_name="darwin")
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_clean_env_for_relaunch_cross_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mei_dir = Path(tmp) / "_MEI12345"
            mei_sub = mei_dir / "lib"
            keep_dir = Path(tmp) / "usr_bin"
            mei_sub.mkdir(parents=True)
            keep_dir.mkdir(parents=True)

            env = {
                "PATH": os.pathsep.join([str(mei_dir), str(keep_dir), str(mei_sub)]),
                "_MEIPASS": str(mei_dir),
                "_MEIPASS2": str(mei_dir),
                "_PYI_APPLICATION_HOME_DIR": str(mei_dir),
                "KEEP_VAR": "hello",
            }
            cleaned = _clean_env_for_relaunch(env, meipass=str(mei_dir))
            self.assertNotIn("_MEIPASS", cleaned)
            self.assertNotIn("_MEIPASS2", cleaned)
            self.assertNotIn("_PYI_APPLICATION_HOME_DIR", cleaned)
            self.assertEqual(cleaned["KEEP_VAR"], "hello")
            self.assertEqual(cleaned["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            self.assertEqual(cleaned["PATH"], str(keep_dir))

    def test_windows_update_cmd_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            new_exe = Path(tmp) / "new.exe"
            old_exe = Path(tmp) / "ScreenPeek.exe"
            script = _build_windows_update_cmd(new_exe, old_exe, pid=4321)
            self.assertIn("chcp 65001", script)
            self.assertIn('set "_MEIPASS="', script)
            self.assertIn('set "_MEIPASS2="', script)
            self.assertIn('set "PYINSTALLER_RESET_ENVIRONMENT=1"', script)
            self.assertIn("tasklist", script)
            self.assertIn("move /y", script)
            self.assertIn('start ""', script)
            self.assertIn('del "%~f0"', script)

    def test_macos_bundle_finder_and_hdiutil_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "ScreenPeek.app"
            exe_file = app_dir / "Contents" / "MacOS" / "ScreenPeek"
            exe_file.parent.mkdir(parents=True)
            exe_file.write_bytes(b"bin")
            self.assertEqual(_find_macos_app_bundle(exe_file), app_dir.resolve())

        sample_plist = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
            b'<plist version="1.0"><dict><key>system-entities</key><array>'
            b'<dict><key>mount-point</key><string>/Volumes/ScreenPeek</string></dict>'
            b'</array></dict></plist>'
        )
        self.assertEqual(_parse_hdiutil_mount_point(sample_plist), Path("/Volumes/ScreenPeek"))

    def test_macos_update_script_preserves_screen_capture_tcc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "ScreenPeek.app"
            exe = app_dir / "Contents" / "MacOS" / "ScreenPeek"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"bin")
            dmg = Path(tmp) / "ScreenPeek.dmg"
            dmg.write_bytes(b"0" * (120 * 1024))
            mount = Path(tmp) / "mnt"
            (mount / "ScreenPeek.app").mkdir(parents=True)

            plist_out = (
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
                b'<plist version="1.0"><dict><key>system-entities</key><array>'
                b'<dict><key>mount-point</key><string>' + str(mount).encode("utf-8") + b'</string></dict>'
                b'</array></dict></plist>'
            )

            from screenpeek.updater import _apply_macos_update

            fake_proc = mock.Mock(returncode=0, stdout=plist_out, stderr=b"")
            updater_log = Path(tmp) / "ScreenPeak-updater.log"
            with mock.patch("screenpeek.updater.subprocess.run", return_value=fake_proc), mock.patch(
                "screenpeek.updater.subprocess.Popen"
            ) as popen_mock:
                res = _apply_macos_update(
                    dmg,
                    executable_path=exe,
                    bundle_id="com.6k1ttles.screenpeek",
                    wait_pids=[1111, 2222],
                    log_path=updater_log,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "restart")
            cmd_args = popen_mock.call_args[0][0]
            self.assertEqual(cmd_args[0], "sh")
            script = cmd_args[2]
            self.assertIn("for pid in 1111 2222;", script)
            self.assertIn('while kill -0 "$pid"', script)
            self.assertIn('rm -rf "$old_app" && ditto "$new_app" "$old_app"', script)
            self.assertIn('hdiutil detach "$mount" -quiet', script)
            # v0.1.7: updater must NOT unconditionally wipe granted TCC permissions.
            self.assertNotIn("tccutil reset ScreenCapture", script)
            self.assertNotIn("tccutil reset Accessibility", script)
            self.assertIn('open -n "$old_app"', script)
            self.assertEqual(cmd_args[7], "com.6k1ttles.screenpeek")
            self.assertEqual(cmd_args[8], str(updater_log))
            self.assertEqual(popen_mock.call_args.kwargs["start_new_session"], True)


class TestUpdaterAsync(unittest.IsolatedAsyncioTestCase):
    async def test_check_latest_release_headers_semver_and_draft_filter(self) -> None:
        captured_headers: dict[str, str] = {}
        payload_box: dict[str, object] = {}

        async def _handler(request: web.Request) -> web.Response:
            captured_headers.update(dict(request.headers))
            return web.json_response(payload_box["body"], status=int(payload_box["status"]))

        app = web.Application()
        app.router.add_get("/repos/owner/repo/releases/latest", _handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            api_url = f"http://127.0.0.1:{port}/repos/owner/repo/releases/latest"
            with mock.patch("screenpeek.updater._releases_api_url", return_value=api_url), mock.patch(
                "screenpeek.updater._github_ssl_context", return_value=None
            ):
                # 1. Newer release available
                payload_box["status"] = 200
                payload_box["body"] = {
                    "tag_name": "v0.2.0",
                    "name": "ScreenPeek v0.2.0",
                    "html_url": "https://github.com/owner/repo/releases/tag/v0.2.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "ScreenPeek.exe",
                            "browser_download_url": "https://github.com/owner/repo/releases/download/v0.2.0/ScreenPeek.exe",
                            "size": 1024,
                        }
                    ],
                }
                res = await check_latest_release("0.1.0", owner="owner", repo="repo", platform_name="win32")
                self.assertTrue(res.ok)
                self.assertTrue(res.update_available)
                self.assertIsNotNone(res.release)
                assert res.release is not None
                self.assertEqual(res.release.display_version, "v0.2.0")
                assert res.release.asset is not None
                self.assertEqual(res.release.asset.name, "ScreenPeek.exe")
                self.assertEqual(captured_headers.get("Accept"), "application/vnd.github+json")
                self.assertEqual(captured_headers.get("Accept-Encoding"), "identity")
                self.assertEqual(captured_headers.get("User-Agent"), "ScreenPeak/0.1.0")

                # 2. Draft / prerelease ignored
                payload_box["body"] = {
                    "tag_name": "v0.9.0",
                    "draft": False,
                    "prerelease": True,
                    "assets": [],
                }
                res_pre = await check_latest_release("0.1.0", owner="owner", repo="repo", platform_name="win32")
                self.assertTrue(res_pre.ok)
                self.assertFalse(res_pre.update_available)

                # 3. HTTP error logged and reported cleanly
                payload_box["status"] = 500
                payload_box["body"] = {"message": "boom"}
                with self.assertLogs("screenpeek.updater", level="ERROR") as logs:
                    res_err = await check_latest_release("0.1.0", owner="owner", repo="repo")
                self.assertFalse(res_err.ok)
                self.assertIn("500", res_err.error)
                self.assertTrue(any("Traceback" in line for line in logs.output))
        finally:
            await runner.cleanup()

    async def test_download_and_apply_opens_browser_when_not_frozen(self) -> None:
        release = ReleaseInfo(
            tag_name="v0.2.0",
            version=(0, 2, 0),
            name="v0.2.0",
            html_url="https://github.com/6k1ttles/ScreenPeak/releases/tag/v0.2.0",
            asset=ReleaseAsset(
                name="ScreenPeek.exe",
                download_url="https://github.com/6k1ttles/ScreenPeak/releases/download/v0.2.0/ScreenPeek.exe",
                size=1234,
            ),
        )
        with mock.patch("screenpeek.updater.webbrowser.open") as open_mock:
            result = await download_and_apply_update(release, is_frozen=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "browser")
        open_mock.assert_called_once_with(release.html_url)


if __name__ == "__main__":
    unittest.main()
