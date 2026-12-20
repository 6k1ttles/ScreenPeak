"""Persistent peer history, temporary trust, and temporary block store."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import default_config_dir

logger = logging.getLogger(__name__)


def default_peers_path(platform_name: str | None = None) -> Path:
    """Return the default path to ``devices.json``."""
    return default_config_dir(platform_name) / "devices.json"


def _format_hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


@dataclass
class PeerRecord:
    """Stored metadata and access policy for a remote device."""

    device_id: str
    device_name: str = ""
    last_ip: str = ""
    platform: str = ""
    session_count: int = 0
    last_seen: float = 0.0
    trusted_until: float = 0.0
    blocked_until: float = 0.0

    def status(self, now: float | None = None) -> tuple[str, str]:
        cur = time.time() if now is None else now
        if self.blocked_until > cur:
            return "blocked", f"Заблокирован до {_format_hhmm(self.blocked_until)}"
        if self.trusted_until > cur:
            return "trusted", f"Доверен до {_format_hhmm(self.trusted_until)}"
        return "normal", "Обычный"

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        cur = time.time() if now is None else now
        st_code, st_label = self.status(cur)
        data = asdict(self)
        data["status"] = st_code
        data["status_label"] = st_label
        data["trusted_remaining_sec"] = max(0, int(round(self.trusted_until - cur))) if self.trusted_until > cur else 0
        data["blocked_remaining_sec"] = max(0, int(round(self.blocked_until - cur))) if self.blocked_until > cur else 0
        return data


class PeerStore:
    """Thread-safe JSON-backed store for device history, trust, and blocks."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else default_peers_path()
        self._lock = threading.Lock()
        self._records: dict[str, PeerRecord] = {}
        self.load()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        with self._lock:
            self._records.clear()
            if not self._path.exists():
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                items = raw.get("devices", []) if isinstance(raw, dict) else []
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    did = str(entry.get("device_id") or "").strip()
                    if not did:
                        continue
                    self._records[did] = PeerRecord(
                        device_id=did,
                        device_name=str(entry.get("device_name") or ""),
                        last_ip=str(entry.get("last_ip") or ""),
                        platform=str(entry.get("platform") or ""),
                        session_count=max(0, int(entry.get("session_count") or 0)),
                        last_seen=float(entry.get("last_seen") or 0.0),
                        trusted_until=float(entry.get("trusted_until") or 0.0),
                        blocked_until=float(entry.get("blocked_until") or 0.0),
                    )
            except Exception:
                logger.exception("Failed to load devices store from %s", self._path)

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"devices": [asdict(rec) for rec in self._records.values()]},
            indent=2,
            ensure_ascii=False,
        ) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".devices-", suffix=".tmp", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name == "posix":
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self._path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _upsert_locked(
        self,
        device_id: str,
        *,
        device_name: str = "",
        ip: str = "",
        platform: str = "",
        now: float | None = None,
    ) -> PeerRecord:
        cur = time.time() if now is None else now
        did = str(device_id).strip()
        rec = self._records.get(did)
        if rec is None:
            rec = PeerRecord(device_id=did, device_name=device_name or did, last_ip=ip, platform=platform, last_seen=cur)
            self._records[did] = rec
        else:
            if device_name:
                rec.device_name = device_name
            if ip:
                rec.last_ip = ip
            if platform:
                rec.platform = platform
            rec.last_seen = cur
        return rec

    def record_seen(
        self,
        device_id: str,
        *,
        device_name: str = "",
        ip: str = "",
        platform: str = "",
        now: float | None = None,
    ) -> PeerRecord:
        with self._lock:
            rec = self._upsert_locked(device_id, device_name=device_name, ip=ip, platform=platform, now=now)
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def increment_session(
        self,
        device_id: str,
        *,
        device_name: str = "",
        ip: str = "",
        platform: str = "",
        now: float | None = None,
    ) -> PeerRecord:
        with self._lock:
            rec = self._upsert_locked(device_id, device_name=device_name, ip=ip, platform=platform, now=now)
            rec.session_count += 1
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def set_trust(
        self,
        device_id: str,
        minutes: float,
        *,
        device_name: str = "",
        ip: str = "",
        platform: str = "",
        now: float | None = None,
    ) -> PeerRecord:
        cur = time.time() if now is None else now
        with self._lock:
            rec = self._upsert_locked(device_id, device_name=device_name, ip=ip, platform=platform, now=cur)
            dur = max(0.0, float(minutes)) * 60.0
            rec.trusted_until = (cur + dur) if dur > 0 else 0.0
            if dur > 0:
                rec.blocked_until = 0.0
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def clear_trust(self, device_id: str) -> PeerRecord | None:
        with self._lock:
            rec = self._records.get(str(device_id).strip())
            if rec is None:
                return None
            rec.trusted_until = 0.0
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def set_block(
        self,
        device_id: str,
        minutes: float,
        *,
        device_name: str = "",
        ip: str = "",
        platform: str = "",
        now: float | None = None,
    ) -> PeerRecord:
        cur = time.time() if now is None else now
        dur = max(1.0, float(minutes)) * 60.0
        with self._lock:
            rec = self._upsert_locked(device_id, device_name=device_name, ip=ip, platform=platform, now=cur)
            rec.blocked_until = cur + dur
            rec.trusted_until = 0.0
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def unblock(self, device_id: str) -> PeerRecord | None:
        with self._lock:
            rec = self._records.get(str(device_id).strip())
            if rec is None:
                return None
            rec.blocked_until = 0.0
            self._save_locked()
            return PeerRecord(**asdict(rec))

    def get(self, device_id: str) -> PeerRecord | None:
        with self._lock:
            rec = self._records.get(str(device_id).strip())
            return PeerRecord(**asdict(rec)) if rec is not None else None

    def is_trusted(self, device_id: str, *, now: float | None = None) -> bool:
        cur = time.time() if now is None else now
        with self._lock:
            rec = self._records.get(str(device_id).strip())
            return bool(rec is not None and rec.trusted_until > cur and rec.blocked_until <= cur)

    def is_blocked(self, device_id: str, *, now: float | None = None) -> bool:
        cur = time.time() if now is None else now
        with self._lock:
            rec = self._records.get(str(device_id).strip())
            return bool(rec is not None and rec.blocked_until > cur)

    def list_devices(self, *, now: float | None = None) -> list[dict[str, Any]]:
        cur = time.time() if now is None else now
        with self._lock:
            ordered = sorted(
                self._records.values(),
                key=lambda r: (r.last_seen, r.session_count, r.device_name.lower()),
                reverse=True,
            )
            return [rec.to_dict(cur) for rec in ordered]
