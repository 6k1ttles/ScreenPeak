"""Cross-platform single-instance lock and existing-window activation."""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import default_config_dir

logger = logging.getLogger(__name__)


class SingleInstanceGuard:
    """Ensures one active ScreenPeak process per user config directory.

    If a second instance starts while the first is running, it calls the
    loopback-only ``/activate`` endpoint to reveal the existing window and
    exits cleanly. During macOS "Quit & Reopen", briefly waits for an exiting
    instance to release the lock instead of falsely aborting launch.
    """

    def __init__(self, config_dir: str | Path | None = None) -> None:
        self._dir = Path(config_dir) if config_dir is not None else default_config_dir()
        self._lock_path = self._dir / "screenpeek.lock"
        self._meta_path = self._dir / "instance.json"
        self._fh: Any = None
        self._token = secrets.token_urlsafe(16)
        self._acquired = False

    @property
    def token(self) -> str:
        return self._token

    @property
    def acquired(self) -> bool:
        return self._acquired

    def _try_lock_file(self) -> bool:
        self._dir.mkdir(parents=True, exist_ok=True)
        fh = self._lock_path.open("a+", encoding="utf-8")
        try:
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                # Lock 1 byte non-blocking.
                if self._lock_path.stat().st_size == 0:
                    fh.write("1")
                    fh.flush()
                    fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh = fh
            self._acquired = True
            return True
        except OSError:
            fh.close()
            return False

    def _read_meta(self) -> dict[str, Any]:
        try:
            if self._meta_path.is_file():
                data = json.loads(self._meta_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _write_meta(self, *, port: int, state: str = "running") -> None:
        payload = {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "port": int(port),
            "token": self._token,
            "state": state,
            "ts": time.time(),
        }
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._meta_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self._meta_path)
        except Exception:
            logger.debug("Could not write instance metadata", exc_info=True)

    def mark_port(self, port: int) -> None:
        if self._acquired:
            self._write_meta(port=port, state="running")

    def mark_shutting_down(self) -> None:
        if self._acquired:
            meta = self._read_meta()
            self._write_meta(port=int(meta.get("port") or 0), state="stopping")

    def try_activate_existing(self, timeout: float = 1.5) -> bool:
        """Ask the already-running instance to show its main window."""
        meta = self._read_meta()
        port = int(meta.get("port") or 0)
        token = str(meta.get("token") or "")
        if port <= 0 or not token or meta.get("state") == "stopping":
            return False
        url = f"http://127.0.0.1:{port}/activate"
        req = urllib.request.Request(
            url,
            data=b"{}",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-ScreenPeak-Instance": token,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def acquire_or_activate(self, *, wait_if_stopping_sec: float = 4.0) -> bool:
        """Acquire single-instance lock.

        Returns True if this process should continue launching, or False if an
        active instance was found and asked to show its window.
        """
        if self._try_lock_file():
            self._write_meta(port=0, state="starting")
            return True

        deadline = time.monotonic() + wait_if_stopping_sec
        while time.monotonic() < deadline:
            meta = self._read_meta()
            if meta.get("state") != "stopping":
                if self.try_activate_existing():
                    logger.info(
                        "Existing ScreenPeak instance (pid=%s, port=%s) activated; exiting duplicate launch",
                        meta.get("pid"),
                        meta.get("port"),
                    )
                    return False
            time.sleep(0.2)
            if self._try_lock_file():
                self._write_meta(port=0, state="starting")
                return True

        # Last-chance activation attempt before deciding.
        if self.try_activate_existing():
            return False
        # Stale lock or uncommunicative stopping process: fail open so user isn't stuck.
        logger.warning("Could not acquire single-instance lock after %.1fs; proceeding cautiously", wait_if_stopping_sec)
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            meta = self._read_meta()
            if int(meta.get("pid") or -1) == os.getpid() and self._meta_path.exists():
                self._meta_path.unlink()
        except OSError:
            pass
        fh = self._fh
        self._fh = None
        if fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
