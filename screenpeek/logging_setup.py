"""Detailed rotating file logging for ScreenPeak and cross-platform log opener."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .config import default_config_dir

logger = logging.getLogger(__name__)

_LOG_INITIALIZED = False
_CURRENT_LOG_PATH: Path | None = None
_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB
_LOG_BACKUP_COUNT = 3


def default_log_path(platform_name: str | None = None) -> Path:
    """Return the platform-standard path to ``screenpeek.log``."""
    return default_config_dir(platform_name) / "logs" / "screenpeek.log"


def get_log_path() -> Path:
    """Return the active log file path (defaulting if logging not yet configured)."""
    return _CURRENT_LOG_PATH or default_log_path()


def setup_logging(
    *,
    debug: bool = False,
    debug_perf: bool = False,
    log_path: str | Path | None = None,
) -> Path:
    """Configure console + detailed rotating file logging for ScreenPeak."""
    global _LOG_INITIALIZED, _CURRENT_LOG_PATH

    target_path = Path(log_path) if log_path is not None else default_log_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _CURRENT_LOG_PATH = target_path

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Avoid duplicating handlers if called more than once (e.g. macOS child process / tests).
    existing_file_handlers = [
        h for h in root.handlers if getattr(h, "_screenpeek_file_handler", False)
    ]
    for h in existing_file_handlers:
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    file_handler = RotatingFileHandler(
        target_path,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    file_handler._screenpeek_file_handler = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)

    if not _LOG_INITIALIZED:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.DEBUG if debug else logging.INFO)
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        console_handler._screenpeek_console_handler = True  # type: ignore[attr-defined]
        root.addHandler(console_handler)
        _LOG_INITIALIZED = True
    else:
        for h in root.handlers:
            if getattr(h, "_screenpeek_console_handler", False):
                h.setLevel(logging.DEBUG if debug else logging.INFO)

    # Detailed DEBUG for our own code; suppress noisy third-party protocol chatter.
    logging.getLogger("screenpeek").setLevel(logging.DEBUG)
    for noisy in ("zeroconf", "asyncio", "PIL", "urllib3", "aiohttp.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING if not debug else logging.INFO)

    if debug_perf:
        logging.getLogger("screenpeek.server").setLevel(logging.DEBUG)
        logging.getLogger("screenpeek.viewer").setLevel(logging.DEBUG)

    logger.info(
        "Logging initialized: path=%s platform=%s frozen=%s python=%s exe=%s",
        target_path,
        sys.platform,
        bool(getattr(sys, "frozen", False)),
        sys.version.split()[0],
        sys.executable,
    )
    return target_path


def open_log_file(log_path: str | Path | None = None, *, platform_name: str | None = None) -> dict[str, Any]:
    """Open the ScreenPeak log file in the OS default text viewer."""
    target = Path(log_path) if log_path is not None else get_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text("", encoding="utf-8")

        plat = (platform_name or sys.platform).lower()
        if plat.startswith("win"):
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif plat.startswith("darwin"):
            subprocess.Popen(["open", str(target)], close_fds=True)
        else:
            subprocess.Popen(["xdg-open", str(target)], close_fds=True)
        return {"ok": True, "path": str(target)}
    except Exception as exc:
        logger.exception("Failed to open log file %s", target)
        return {"ok": False, "error": f"Не удалось открыть лог: {exc}", "path": str(target)}
