"""CLI entrypoint for `python -m screenpeek`."""

from __future__ import annotations

import argparse
import logging
import multiprocessing
import os
import sys

from . import __app_name__, __version__
from .app import ScreenPeekApp
from .logging_setup import setup_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="screenpeek",
        description=f"{__app_name__} v{__version__} — ultra-lightweight LAN screen peeking viewer (Phase 1 MVP)",
    )
    parser.add_argument("--config", type=str, default=None, help="Path to config.json")
    parser.add_argument(
        "--self-view",
        action="store_true",
        help="Open viewer immediately on loopback (127.0.0.1) to test capture, FPS, and latency on one PC",
    )
    parser.add_argument(
        "--target",
        type=str,
        default=None,
        help="Direct peer address HOST or HOST:PORT (skips waiting for mDNS)",
    )
    parser.add_argument("--port", type=int, default=None, help="Override server listening port (default: 47821)")
    parser.add_argument("--monitor", type=int, default=None, help="Override selected monitor index")
    parser.add_argument("--fps", type=int, default=None, help="Override target FPS (1..60)")
    parser.add_argument("--quality", type=int, default=None, help="Override JPEG quality (20..95)")
    parser.add_argument("--scale", type=float, default=None, help="Override frame scale (0.25..1.0)")
    parser.add_argument(
        "--server-only",
        action="store_true",
        help="Run headless capture server + mDNS without creating a viewer window",
    )
    parser.add_argument(
        "--viewer-only",
        action="store_true",
        help="Run viewer client only without starting local capture server",
    )
    parser.add_argument("--no-tray", action="store_true", help="Disable tray / status bar icon")
    parser.add_argument(
        "--hidden",
        action="store_true",
        help="Start hidden in the tray / menu bar instead of opening the main window immediately",
    )
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging and WebView debug tools")
    parser.add_argument(
        "--debug-perf",
        action="store_true",
        help="Log per-second pipeline timings (grab_ms, sig_ms, enc_ms, encrypt_send_ms, rx/decrypt/ping)",
    )
    parser.add_argument("--version", action="version", version=f"{__app_name__} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    args = build_parser().parse_args(argv)

    setup_logging(debug=args.debug, debug_perf=args.debug_perf)
    logging.getLogger(__name__).info(
        "Process start: pid=%d ppid=%d role=main version=%s argv=%s",
        os.getpid(),
        os.getppid(),
        __version__,
        sys.argv[1:] if argv is None else argv,
    )

    app = ScreenPeekApp(
        config_path=args.config,
        self_view=args.self_view,
        target=args.target,
        port_override=args.port,
        monitor_override=args.monitor,
        fps_override=args.fps,
        quality_override=args.quality,
        scale_override=args.scale,
        server_only=args.server_only,
        viewer_only=args.viewer_only,
        no_tray=args.no_tray,
        hidden=args.hidden,
        debug=args.debug,
        debug_perf=args.debug_perf,
    )
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
