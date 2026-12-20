"""Instant local build script for ScreenPeek (macOS .app + .dmg, Windows .exe).

Usage:
    python build.py
    python build.py --skip-dmg
    python build.py --no-clean
"""

from __future__ import annotations

import argparse
import importlib.util
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SPEC_PATH = ROOT / "ScreenPeek.spec"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
ICONS_DIR = BUILD_DIR / "icons"

APP_NAME = "ScreenPeek"
BUNDLE_ID = "com.6k1ttles.screenpeek"
SCREEN_CAPTURE_USAGE = "ScreenPeek requires screen recording permission to stream your display."
LOCAL_NETWORK_USAGE = "ScreenPeek uses the local network to discover and view computers on your LAN."


def _generate_app_icon() -> Path | None:
    """Render ScreenPeek icon assets from screenpeek.tray without committing binaries."""
    try:
        from screenpeek.tray import create_tray_icon_image
    except Exception as exc:
        print(f"[build] Skipping icon generation: {exc}")
        return None

    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        ico_path = ICONS_DIR / "screenpeek.ico"
        base = create_tray_icon_image(256, active=True)
        base.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        print(f"[build] Generated icon: {ico_path}")
        return ico_path

    if sys.platform == "darwin" and shutil.which("iconutil"):
        iconset_dir = ICONS_DIR / "screenpeek.iconset"
        if iconset_dir.exists():
            shutil.rmtree(iconset_dir)
        iconset_dir.mkdir(parents=True, exist_ok=True)
        sizes = [16, 32, 128, 256, 512]
        for sz in sizes:
            create_tray_icon_image(sz, active=True).save(iconset_dir / f"icon_{sz}x{sz}.png")
            create_tray_icon_image(sz * 2, active=True).save(iconset_dir / f"icon_{sz}x{sz}@2x.png")
        icns_path = ICONS_DIR / "screenpeek.icns"
        res = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)],
            check=False,
        )
        if res.returncode == 0 and icns_path.is_file():
            print(f"[build] Generated icon: {icns_path}")
            return icns_path
        print("[build] iconutil failed; continuing without custom .icns icon")

    return None


def _ensure_pyinstaller() -> None:
    if importlib.util.find_spec("PyInstaller") is None:
        print(
            "[build] ERROR: PyInstaller is not installed in this Python environment.\n"
            f"        Run: {sys.executable} -m pip install 'pyinstaller>=6.0'",
            file=sys.stderr,
        )
        sys.exit(1)


def _patch_macos_info_plist(app_path: Path) -> None:
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        raise FileNotFoundError(f"Info.plist not found at {plist_path}")

    with plist_path.open("rb") as fh:
        plist = plistlib.load(fh)

    plist["LSUIElement"] = True
    plist["CFBundleIdentifier"] = BUNDLE_ID
    plist["CFBundleName"] = APP_NAME
    plist["CFBundleDisplayName"] = APP_NAME
    plist["NSScreenCaptureUsageDescription"] = SCREEN_CAPTURE_USAGE
    plist["NSLocalNetworkUsageDescription"] = LOCAL_NETWORK_USAGE

    with plist_path.open("wb") as fh:
        plistlib.dump(plist, fh, sort_keys=False)
    print(f"[build] Updated Info.plist: {plist_path}")


def _create_macos_dmg(app_path: Path) -> Path | None:
    hdiutil = shutil.which("hdiutil")
    if not hdiutil:
        print("[build] hdiutil not found; skipping DMG packaging.")
        return None

    dmg_path = DIST_DIR / f"{APP_NAME}.dmg"
    if dmg_path.exists():
        dmg_path.unlink()

    with tempfile.TemporaryDirectory(prefix="screenpeek-dmg-") as staging:
        stage_dir = Path(staging)
        shutil.copytree(app_path, stage_dir / app_path.name, symlinks=True)
        (stage_dir / "Applications").symlink_to("/Applications")

        cmd = [
            hdiutil,
            "create",
            "-volname",
            APP_NAME,
            "-srcfolder",
            str(stage_dir),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ]
        print("[build] Running:", " ".join(cmd))
        res = subprocess.run(cmd, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"hdiutil failed with exit code {res.returncode}")

    size_mb = dmg_path.stat().st_size / (1024 * 1024)
    print(f"[build] Created DMG: {dmg_path} ({size_mb:.1f} MB)")
    return dmg_path


def build(*, clean: bool = True, skip_dmg: bool = False) -> int:
    _ensure_pyinstaller()
    _generate_app_icon()

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm"]
    if clean:
        cmd.append("--clean")
    cmd.append(str(SPEC_PATH))

    print("[build] Running:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if res.returncode != 0:
        print(f"[build] PyInstaller failed with exit code {res.returncode}", file=sys.stderr)
        return res.returncode

    if sys.platform == "darwin":
        app_path = DIST_DIR / f"{APP_NAME}.app"
        if not app_path.is_dir():
            print(f"[build] Expected app bundle not found: {app_path}", file=sys.stderr)
            return 1
        _patch_macos_info_plist(app_path)
        print(f"[build] Built macOS app: {app_path}")
        if not skip_dmg:
            _create_macos_dmg(app_path)
        return 0

    if sys.platform == "win32":
        exe_path = DIST_DIR / f"{APP_NAME}.exe"
        if not exe_path.is_file():
            print(f"[build] Expected executable not found: {exe_path}", file=sys.stderr)
            return 1
        size_mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"[build] Built Windows executable: {exe_path} ({size_mb:.1f} MB)")
        return 0

    print(f"[build] Build complete in {DIST_DIR}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone ScreenPeek binary locally")
    parser.add_argument("--no-clean", action="store_true", help="Reuse previous PyInstaller cache")
    parser.add_argument("--skip-dmg", action="store_true", help="macOS: build .app only without .dmg")
    args = parser.parse_args()
    return build(clean=not args.no_clean, skip_dmg=args.skip_dmg)


if __name__ == "__main__":
    raise SystemExit(main())
