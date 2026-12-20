# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for ScreenPeek (Windows single-file EXE & macOS .app bundle)."""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

ROOT = Path(SPECPATH).resolve()
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"


def _safe_submodules(pkg: str) -> list[str]:
    try:
        return collect_submodules(pkg)
    except Exception:
        return []


def _safe_data_files(pkg: str) -> list[tuple[str, str]]:
    try:
        return collect_data_files(pkg)
    except Exception:
        return []


def _safe_dynamic_libs(pkg: str) -> list[tuple[str, str]]:
    try:
        return collect_dynamic_libs(pkg)
    except Exception:
        return []


datas = [
    (str(ROOT / "screenpeek" / "ui"), "screenpeek/ui"),
]
datas += _safe_data_files("webview")
datas += _safe_data_files("simplejpeg")
datas += _safe_data_files("certifi")

binaries = []
binaries += _safe_dynamic_libs("simplejpeg")

# Core cross-platform hidden imports (using Python import names alongside PyPI package mapping).
hiddenimports = [
    "pystray",
    "webview",  # PyPI: pywebview
    "simplejpeg",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.JpegImagePlugin",
    "zeroconf",
    "cryptography",
    "cryptography.hazmat.primitives.ciphers.aead",
    "cryptography.hazmat.primitives.kdf.hkdf",
    "cryptography.hazmat.backends.openssl",
    "certifi",
    "pynput",
    "mss",
    "aiohttp",
    "numpy",
]

hiddenimports += _safe_submodules("pystray")
hiddenimports += _safe_submodules("webview")
hiddenimports += _safe_submodules("zeroconf")
hiddenimports += _safe_submodules("pynput")

if IS_WIN:
    hiddenimports += [
        "dxcam",
        "dxcam.processor",
        "dxcam.processor.cv2_processor",
        "dxcam.processor.numpy_processor",
        "win32api",
        "win32con",
        "win32gui",
    ]
    hiddenimports += _safe_submodules("dxcam")

if IS_MAC:
    hiddenimports += [
        "objc",                # PyPI: pyobjc-core
        "PyObjCTools",
        "PyObjCTools.AppHelper",
        "AppKit",              # PyPI: pyobjc-framework-Cocoa
        "Foundation",          # PyPI: pyobjc-framework-Cocoa
        "Cocoa",               # PyPI: pyobjc-framework-Cocoa
        "ScreenCaptureKit",    # PyPI: pyobjc-framework-ScreenCaptureKit
        "CoreMedia",           # PyPI: pyobjc-framework-CoreMedia
        "dispatch",            # PyPI: pyobjc-framework-libdispatch
        "libdispatch",         # PyPI: pyobjc-framework-libdispatch
        "Quartz",              # PyPI: pyobjc-framework-Quartz (includes CoreVideo + CoreGraphics)
        "Quartz.CoreVideo",    # Bundled inside pyobjc-framework-Quartz
        "WebKit",              # PyPI: pyobjc-framework-WebKit
    ]

# Exclude heavy optional packages we intentionally do not depend on.
excludes = [
    "cv2",
    "tkinter",
    "matplotlib",
    "pandas",
    "scipy",
    "torch",
    "tensorflow",
    "pytest",
]

icon_path = None
if IS_WIN:
    candidate = ROOT / "build" / "icons" / "screenpeek.ico"
    if candidate.is_file():
        icon_path = str(candidate)
elif IS_MAC:
    candidate = ROOT / "build" / "icons" / "screenpeek.icns"
    if candidate.is_file():
        icon_path = str(candidate)

block_cipher = None

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if IS_MAC:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="ScreenPeek",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        icon=icon_path,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name="ScreenPeek",
    )
    app = BUNDLE(
        coll,
        name="ScreenPeek.app",
        icon=icon_path,
        bundle_identifier="com.6k1ttles.screenpeek",
        info_plist={
            "LSUIElement": True,
            "CFBundleIdentifier": "com.6k1ttles.screenpeek",
            "CFBundleName": "ScreenPeek",
            "CFBundleDisplayName": "ScreenPeek",
            "CFBundleShortVersionString": "0.1.0",
            "CFBundleVersion": "0.1.0",
            "NSHighResolutionCapable": True,
            "NSScreenCaptureUsageDescription": (
                "ScreenPeek requires screen recording permission to stream your display."
            ),
            "NSLocalNetworkUsageDescription": (
                "ScreenPeek uses the local network to discover and view computers on your LAN."
            ),
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="ScreenPeek",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        icon=icon_path,
    )
