"""Configuration management for ScreenPeek (config.json)."""

from __future__ import annotations

import base64
import json
import os
import platform
import secrets
import socket
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PORT = 47821
DEFAULT_FPS = 30
DEFAULT_JPEG_QUALITY = 80
DEFAULT_SCALE = 1.0
DEFAULT_KEEPALIVE_INTERVAL = 1.0
DEFAULT_VIEWER_WIDTH = 640
DEFAULT_VIEWER_HEIGHT = 360
DEFAULT_CORNER_RADIUS = 14


def default_hotkey(platform_name: str | None = None) -> str:
    """Return the default global toggle hotkey in human-readable form."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("darwin"):
        return "Cmd+Option+P"
    return "Ctrl+Alt+P"


def default_config_dir(platform_name: str | None = None) -> Path:
    """Return the platform-standard configuration directory for ScreenPeek."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "ScreenPeek"
    if plat.startswith("darwin"):
        return Path.home() / "Library" / "Application Support" / "ScreenPeek"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "screenpeek"
    return Path.home() / ".config" / "screenpeek"


def default_config_path(platform_name: str | None = None) -> Path:
    """Return the default path to config.json."""
    return default_config_dir(platform_name) / "config.json"


def generate_shared_secret(num_bytes: int = 32) -> str:
    """Generate a URL-safe base64 shared secret suitable for AES-256-GCM + auth."""
    if num_bytes < 16:
        raise ValueError("shared secret must be at least 16 bytes")
    return base64.urlsafe_b64encode(secrets.token_bytes(num_bytes)).decode("ascii")


def _default_device_name() -> str:
    try:
        name = socket.gethostname().strip()
        if name:
            return name
    except OSError:
        pass
    return f"{platform.system() or 'Device'}-Peek"


def normalize_hotkey_for_pynput(spec: str) -> str:
    """Convert human-friendly hotkey strings into pynput GlobalHotKeys syntax.

    Examples:
        "Ctrl+Alt+P" -> "<ctrl>+<alt>+p"
        "Cmd+Option+P" -> "<cmd>+<alt>+p"
        "<ctrl>+<shift>+o" -> "<ctrl>+<shift>+o"
    """
    if not spec or not spec.strip():
        raise ValueError("Hotkey cannot be empty")

    alias_map = {
        "ctrl": "<ctrl>",
        "control": "<ctrl>",
        "alt": "<alt>",
        "option": "<alt>",
        "opt": "<alt>",
        "cmd": "<cmd>",
        "command": "<cmd>",
        "super": "<cmd>",
        "win": "<cmd>",
        "meta": "<cmd>",
        "shift": "<shift>",
        "esc": "<esc>",
        "escape": "<esc>",
        "space": "<space>",
        "tab": "<tab>",
        "enter": "<enter>",
        "return": "<enter>",
    }

    parts = [token.strip() for token in spec.split("+") if token.strip()]
    if not parts:
        raise ValueError("Hotkey cannot be empty")

    normalized: list[str] = []
    for raw in parts:
        lower = raw.lower()
        if lower.startswith("<") and lower.endswith(">"):
            inner = lower[1:-1]
            normalized.append(alias_map.get(inner, f"<{inner}>"))
        elif lower in alias_map:
            normalized.append(alias_map[lower])
        elif lower.startswith("f") and lower[1:].isdigit() and 1 <= int(lower[1:]) <= 24:
            normalized.append(f"<{lower}>")
        elif len(lower) == 1:
            normalized.append(lower)
        else:
            raise ValueError(f"Unsupported hotkey token: {raw!r}")

    return "+".join(normalized)


def format_hotkey_display(spec: str, platform_name: str | None = None) -> str:
    """Format a hotkey string nicely for UI display."""
    plat = (platform_name or sys.platform).lower()
    is_mac = plat.startswith("darwin")
    try:
        canonical = normalize_hotkey_for_pynput(spec)
    except ValueError:
        return spec

    display_map = {
        "<ctrl>": "Ctrl",
        "<alt>": "Option" if is_mac else "Alt",
        "<cmd>": "Cmd" if is_mac else "Win",
        "<shift>": "Shift",
        "<space>": "Space",
        "<esc>": "Esc",
        "<tab>": "Tab",
        "<enter>": "Enter",
    }
    out: list[str] = []
    for token in canonical.split("+"):
        if token in display_map:
            out.append(display_map[token])
        elif token.startswith("<") and token.endswith(">"):
            out.append(token[1:-1].upper())
        else:
            out.append(token.upper())
    return "+".join(out)


def _clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))


def _clamp_float(value: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed:  # NaN guard
        return default
    return max(min_val, min(max_val, parsed))


@dataclass
class ScreenPeekConfig:
    """Runtime and persisted configuration for a ScreenPeek node."""

    device_name: str = field(default_factory=_default_device_name)
    device_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    shared_secret: str = field(default_factory=generate_shared_secret)
    port: int = DEFAULT_PORT
    bind_host: str = "0.0.0.0"
    hotkey: str = field(default_factory=default_hotkey)
    target_fps: int = DEFAULT_FPS
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    scale: float = DEFAULT_SCALE
    selected_monitor: int = 0
    keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL
    show_cursor: bool = True
    enable_server: bool = True
    enable_discovery: bool = True
    enable_encryption: bool = True
    preferred_peer: str = ""
    last_target: str = ""
    viewer_width: int = DEFAULT_VIEWER_WIDTH
    viewer_height: int = DEFAULT_VIEWER_HEIGHT
    viewer_x: int | None = None
    viewer_y: int | None = None
    viewer_opacity: float = 1.0
    window_corner_radius: int = DEFAULT_CORNER_RADIUS
    hud_pinned: bool = True

    def __post_init__(self) -> None:
        self.normalize()

    def normalize(self) -> None:
        """Clamp and sanitize all fields to safe operating ranges."""
        self.device_name = str(self.device_name or _default_device_name()).strip()[:64]
        self.device_id = str(self.device_id or uuid.uuid4().hex[:12]).strip()[:32]
        self.shared_secret = str(self.shared_secret or "").strip()
        if len(self.shared_secret) < 16:
            raise ValueError("shared_secret must be at least 16 characters long")

        self.port = _clamp_int(self.port, DEFAULT_PORT, 1024, 65535)
        self.bind_host = str(self.bind_host or "0.0.0.0").strip()
        self.hotkey = str(self.hotkey or default_hotkey()).strip()
        # Validate hotkey syntax early (raises ValueError on bad tokens)
        normalize_hotkey_for_pynput(self.hotkey)

        self.target_fps = _clamp_int(self.target_fps, DEFAULT_FPS, 1, 60)
        self.jpeg_quality = _clamp_int(self.jpeg_quality, DEFAULT_JPEG_QUALITY, 20, 95)
        self.scale = round(_clamp_float(self.scale, DEFAULT_SCALE, 0.25, 1.0), 2)
        self.selected_monitor = _clamp_int(self.selected_monitor, 0, 0, 31)
        self.keepalive_interval = round(
            _clamp_float(self.keepalive_interval, DEFAULT_KEEPALIVE_INTERVAL, 0.25, 10.0), 2
        )
        self.show_cursor = bool(self.show_cursor)
        self.enable_server = bool(self.enable_server)
        self.enable_discovery = bool(self.enable_discovery)
        self.enable_encryption = bool(self.enable_encryption)
        self.preferred_peer = str(self.preferred_peer or "").strip()
        self.last_target = str(self.last_target or "").strip()
        self.viewer_width = _clamp_int(self.viewer_width, DEFAULT_VIEWER_WIDTH, 240, 3840)
        self.viewer_height = _clamp_int(self.viewer_height, DEFAULT_VIEWER_HEIGHT, 160, 2160)
        if self.viewer_x is not None:
            try:
                self.viewer_x = int(self.viewer_x)
            except (TypeError, ValueError):
                self.viewer_x = None
        if self.viewer_y is not None:
            try:
                self.viewer_y = int(self.viewer_y)
            except (TypeError, ValueError):
                self.viewer_y = None
        self.viewer_opacity = round(_clamp_float(self.viewer_opacity, 1.0, 0.3, 1.0), 2)
        self.window_corner_radius = _clamp_int(
            self.window_corner_radius, DEFAULT_CORNER_RADIUS, 0, 32
        )
        self.hud_pinned = bool(self.hud_pinned)

    def to_dict(self, *, redact_secret: bool = False) -> dict[str, Any]:
        """Serialize configuration to a JSON-compatible dictionary."""
        data = asdict(self)
        if redact_secret:
            data["shared_secret"] = "***"
        return data

    def apply_patch(self, patch: dict[str, Any]) -> None:
        """Apply partial updates from settings UI and re-validate."""
        allowed_fields = set(asdict(self).keys())
        previous = asdict(self)
        for key, value in patch.items():
            if key in allowed_fields:
                setattr(self, key, value)
        try:
            self.normalize()
        except Exception:
            for key, value in previous.items():
                setattr(self, key, value)
            raise

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScreenPeekConfig":
        """Create a config instance ignoring unknown future keys."""
        known = set(cls.__dataclass_fields__.keys())  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        if not filtered.get("shared_secret"):
            filtered["shared_secret"] = generate_shared_secret()
        return cls(**filtered)


def load_config(path: str | Path | None = None, *, create_if_missing: bool = True) -> ScreenPeekConfig:
    """Load config.json from disk, creating a default file with a random secret if absent."""
    cfg_path = Path(path) if path is not None else default_config_path()
    if not cfg_path.exists():
        cfg = ScreenPeekConfig()
        if create_if_missing:
            save_config(cfg, cfg_path)
        return cfg

    raw_text = cfg_path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Config file {cfg_path} must contain a JSON object")

    needs_save = False
    if not data.get("shared_secret"):
        data["shared_secret"] = generate_shared_secret()
        needs_save = True
    if not data.get("device_id"):
        data["device_id"] = uuid.uuid4().hex[:12]
        needs_save = True

    cfg = ScreenPeekConfig.from_dict(data)
    if needs_save:
        save_config(cfg, cfg_path)
    return cfg


def save_config(cfg: ScreenPeekConfig, path: str | Path | None = None) -> Path:
    """Persist configuration atomically with restrictive permissions on POSIX."""
    cfg.normalize()
    cfg_path = Path(path) if path is not None else default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".screenpeek-", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cfg_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return cfg_path
