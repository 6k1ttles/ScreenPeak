"""Self-updater backed by GitHub Releases (macOS .dmg/.app and Windows .exe).

Designed for PyInstaller frozen builds with clean environment relaunch,
explicit certifi TLS verification, chunked atomic downloads, and full
traceback logging on failures.
"""

from __future__ import annotations

import asyncio
import logging
import os
import plistlib
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import webbrowser
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import aiohttp

from . import __app_name__, __bundle_id__, __github_owner__, __github_repo__, __version__

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
MAX_UPDATE_BYTES = 256 * 1024 * 1024  # 256 MiB safety cap
MIN_MACOS_DMG_BYTES = 100 * 1024  # 100 KiB sanity check
REQUEST_TIMEOUT_SEC = 15.0
DOWNLOAD_TIMEOUT_SEC = 300.0
RELAUNCH_QUIT_DELAY_SEC = 0.2

_SEMVER_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+)*)")


class UpdateError(RuntimeError):
    """Raised when checking, downloading, or applying an update fails."""


@dataclass(frozen=True)
class ReleaseAsset:
    """Matching downloadable GitHub Release binary for the target OS."""

    name: str
    download_url: str
    size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReleaseInfo:
    """Parsed metadata describing the latest published GitHub Release."""

    tag_name: str
    version: tuple[int, ...]
    name: str
    html_url: str
    asset: ReleaseAsset | None = None
    body: str = ""

    @property
    def display_version(self) -> str:
        raw = self.tag_name.strip()
        if raw.lower().startswith("v"):
            return raw
        return f"v{raw}" if raw else ".".join(str(x) for x in self.version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag_name": self.tag_name,
            "version": list(self.version),
            "display_version": self.display_version,
            "name": self.name,
            "html_url": self.html_url,
            "asset": self.asset.to_dict() if self.asset is not None else None,
        }


@dataclass(frozen=True)
class UpdateCheckResult:
    """Structured outcome returned to UI and startup tray check."""

    ok: bool
    current_version: str
    update_available: bool = False
    release: ReleaseInfo | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "current_version": self.current_version,
            "update_available": self.update_available,
            "release": self.release.to_dict() if self.release is not None else None,
            "error": self.error,
        }


def parse_version(raw: str | None) -> tuple[int, ...]:
    """Parse a semver-like tag string into a comparable numeric tuple.

    Examples:
        "v0.2.1" -> (0, 2, 1)
        "1.10" -> (1, 10)
        "v2.0.0-beta.1" -> (2, 0, 0)
    """
    if not raw:
        return ()
    match = _SEMVER_RE.match(str(raw))
    if not match:
        return ()
    parts = [int(segment) for segment in match.group(1).split(".")]
    # Normalize trailing zeros only when comparing? Keep parsed ints, compare via _pad_compare.
    return tuple(parts)


def is_newer_version(candidate: tuple[int, ...], current: tuple[int, ...]) -> bool:
    """Compare two numeric version tuples (treating missing trailing segments as 0)."""
    if not candidate:
        return False
    width = max(len(candidate), len(current))
    cand_padded = candidate + (0,) * (width - len(candidate))
    curr_padded = current + (0,) * (width - len(current))
    return cand_padded > curr_padded


def select_asset(
    assets: list[dict[str, Any]] | None,
    *,
    platform_name: str | None = None,
) -> ReleaseAsset | None:
    """Pick the matching HTTPS release asset (.dmg on macOS, .exe on Windows)."""
    if not assets:
        return None
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("darwin"):
        suffix = ".dmg"
    elif plat.startswith("win"):
        suffix = ".exe"
    else:
        return None

    for raw in assets:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("browser_download_url") or "").strip()
        if not name.lower().endswith(suffix):
            continue
        if not url.startswith("https://"):
            continue
        try:
            size = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        return ReleaseAsset(name=name, download_url=url, size=size)

    return None


def _github_ssl_context(*, platform_name: str | None = None) -> ssl.SSLContext:
    """Build an explicit TLS SSLContext using certifi (critical in PyInstaller .app)."""
    plat = (platform_name or sys.platform).lower()
    try:
        import certifi  # type: ignore[import-not-found]

        ca_file = certifi.where()
        if ca_file and Path(ca_file).is_file():
            return ssl.create_default_context(cafile=ca_file)
    except Exception:
        logger.debug("certifi CA bundle unavailable, trying system fallback", exc_info=True)

    if plat.startswith("darwin"):
        mac_ca = Path("/etc/ssl/cert.pem")
        if mac_ca.is_file():
            return ssl.create_default_context(cafile=str(mac_ca))

    return ssl.create_default_context()


def _clean_env_for_relaunch(
    env: dict[str, str] | None = None,
    *,
    meipass: str | None = None,
) -> dict[str, str]:
    """Strip PyInstaller _MEI/_PYI vars and _MEIPASS PATH entries before relaunching.

    Prevents ``Failed to load Python DLL ... _MEI*\\python*.dll`` on onefile relaunch.
    """
    source = os.environ if env is None else env
    cleaned = {
        k: v
        for k, v in source.items()
        if not k.startswith("_MEI") and not k.startswith("_PYI")
    }

    target_mei = meipass if meipass is not None else getattr(sys, "_MEIPASS", None)
    if target_mei:
        norm_mei = os.path.normcase(os.path.normpath(str(target_mei))).rstrip("\\/")
        path_key = next((k for k in cleaned if k.upper() == "PATH"), "PATH")
        raw_path = cleaned.get(path_key, "")
        if raw_path:
            kept: list[str] = []
            for entry in raw_path.split(os.pathsep):
                if not entry:
                    continue
                norm_entry = os.path.normcase(os.path.normpath(entry)).rstrip("\\/")
                if norm_entry == norm_mei or norm_entry.startswith(norm_mei + os.sep):
                    continue
                kept.append(entry)
            cleaned[path_key] = os.pathsep.join(kept)

    cleaned["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return cleaned


def _github_headers(app_name: str = __app_name__, current_version: str = __version__) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "identity",
        "User-Agent": f"{app_name}/{current_version}",
    }


def _releases_api_url(owner: str, repo: str) -> str:
    return f"https://api.github.com/repos/{owner}/{repo}/releases/latest"


async def check_latest_release(
    current_version: str = __version__,
    *,
    owner: str = __github_owner__,
    repo: str = __github_repo__,
    app_name: str = __app_name__,
    platform_name: str | None = None,
    session: aiohttp.ClientSession | None = None,
) -> UpdateCheckResult:
    """Query GitHub Releases API and return whether a newer stable release exists."""
    url = _releases_api_url(owner, repo)
    headers = _github_headers(app_name, current_version)
    ssl_ctx = _github_ssl_context(platform_name=platform_name)
    own_session = session is None

    try:
        if own_session:
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SEC)
            session = aiohttp.ClientSession(timeout=timeout, trust_env=True)
        assert session is not None

        async with session.get(url, headers=headers, ssl=ssl_ctx) as resp:
            if resp.status == 404:
                return UpdateCheckResult(
                    ok=True,
                    current_version=current_version,
                    update_available=False,
                    release=None,
                )
            if resp.status >= 400:
                body_preview = (await resp.text())[:300]
                raise UpdateError(f"GitHub API HTTP {resp.status}: {body_preview}")
            data = await resp.json(content_type=None)

        if not isinstance(data, dict):
            raise UpdateError("Unexpected GitHub API response format (expected JSON object)")

        if data.get("draft") or data.get("prerelease"):
            logger.info("Skipping draft/prerelease tag %r", data.get("tag_name"))
            return UpdateCheckResult(
                ok=True,
                current_version=current_version,
                update_available=False,
                release=None,
            )

        tag_name = str(data.get("tag_name") or "").strip()
        parsed_remote = parse_version(tag_name)
        parsed_current = parse_version(current_version)
        if not parsed_remote:
            raise UpdateError(f"Could not parse release tag version: {tag_name!r}")

        asset = select_asset(data.get("assets"), platform_name=platform_name)
        release = ReleaseInfo(
            tag_name=tag_name,
            version=parsed_remote,
            name=str(data.get("name") or tag_name),
            html_url=str(data.get("html_url") or f"https://github.com/{owner}/{repo}/releases/latest"),
            asset=asset,
            body=str(data.get("body") or ""),
        )
        newer = is_newer_version(parsed_remote, parsed_current)
        return UpdateCheckResult(
            ok=True,
            current_version=current_version,
            update_available=newer,
            release=release,
        )
    except Exception as exc:
        logger.exception("Failed to check for updates from %s", url)
        return UpdateCheckResult(
            ok=False,
            current_version=current_version,
            update_available=False,
            release=None,
            error=f"Ошибка проверки обновлений: {exc}",
        )
    finally:
        if own_session and session is not None:
            await session.close()


def check_latest_release_sync(
    current_version: str = __version__,
    *,
    owner: str = __github_owner__,
    repo: str = __github_repo__,
    app_name: str = __app_name__,
    platform_name: str | None = None,
) -> UpdateCheckResult:
    """Synchronous convenience wrapper around :func:`check_latest_release`."""
    return asyncio.run(
        check_latest_release(
            current_version=current_version,
            owner=owner,
            repo=repo,
            app_name=app_name,
            platform_name=platform_name,
        )
    )


async def _download_file_atomic(
    url: str,
    dest_path: Path,
    *,
    app_name: str = __app_name__,
    current_version: str = __version__,
    max_bytes: int = MAX_UPDATE_BYTES,
    platform_name: str | None = None,
) -> Path:
    """Download ``url`` in 64 KiB chunks into ``<dest>.part`` then atomically replace."""
    if not url.startswith("https://"):
        raise UpdateError(f"Refusing insecure update URL: {url!r}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    ssl_ctx = _github_ssl_context(platform_name=platform_name)
    headers = {
        "Accept": "application/octet-stream",
        "Accept-Encoding": "identity",
        "User-Agent": f"{app_name}/{current_version}",
    }

    timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SEC)
    total = 0
    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url, headers=headers, ssl=ssl_ctx, allow_redirects=True) as resp:
                if resp.status >= 400:
                    raise UpdateError(f"Download failed with HTTP {resp.status}")
                if resp.content_length and resp.content_length > max_bytes:
                    raise UpdateError(
                        f"Update file exceeds maximum allowed size ({resp.content_length} > {max_bytes})"
                    )
                with part_path.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise UpdateError(f"Update download exceeded limit of {max_bytes} bytes")
                        fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())

        os.replace(part_path, dest_path)
        logger.info("Downloaded update to %s (%d bytes)", dest_path, total)
        return dest_path
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass


def _build_windows_update_cmd(new_exe: Path, old_exe: Path, pid: int) -> str:
    """Build the self-deleting Windows .cmd script that waits for PID exit, swaps EXE, relaunches."""
    new_s = str(new_exe)
    old_s = str(old_exe)
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'set "_MEIPASS="\r\n'
        'set "_MEIPASS2="\r\n'
        'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\n'
        f"set \"TARGET_PID={int(pid)}\"\r\n"
        f'set "NEW_EXE={new_s}"\r\n'
        f'set "OLD_EXE={old_s}"\r\n'
        "set /a WAIT_COUNT=0\r\n"
        ":wait_loop\r\n"
        'tasklist /FI "PID eq %TARGET_PID%" /FO CSV /NH | findstr /C:"\\"%TARGET_PID%\\"" >nul\r\n'
        "if errorlevel 1 goto move_phase\r\n"
        "set /a WAIT_COUNT+=1\r\n"
        "if %WAIT_COUNT% GEQ 30 goto move_phase\r\n"
        "ping 127.0.0.1 -n 2 >nul\r\n"
        "goto wait_loop\r\n"
        ":move_phase\r\n"
        "set /a TRY_COUNT=0\r\n"
        ":move_loop\r\n"
        'move /y "%NEW_EXE%" "%OLD_EXE%" >nul 2>&1\r\n'
        "if not errorlevel 1 goto launch_app\r\n"
        "set /a TRY_COUNT+=1\r\n"
        "if %TRY_COUNT% GEQ 20 goto launch_fallback\r\n"
        "ping 127.0.0.1 -n 2 >nul\r\n"
        "goto move_loop\r\n"
        ":launch_app\r\n"
        'start "" "%OLD_EXE%"\r\n'
        "goto cleanup\r\n"
        ":launch_fallback\r\n"
        'if exist "%NEW_EXE%" start "" "%NEW_EXE%"\r\n'
        ":cleanup\r\n"
        '(goto) 2>nul & del "%~f0"\r\n'
    )


def _find_macos_app_bundle(executable_path: str | Path) -> Path | None:
    """Locate the enclosing .app bundle path from sys.executable."""
    resolved = Path(executable_path).resolve()
    for candidate in (resolved, *resolved.parents):
        if candidate.suffix.lower() == ".app" and candidate.is_dir():
            return candidate
    return None


def _parse_hdiutil_mount_point(plist_bytes: bytes) -> Path | None:
    """Extract the mount-point path from ``hdiutil attach -plist`` output."""
    try:
        data = plistlib.loads(plist_bytes)
    except Exception:
        return None
    entities = data.get("system-entities") or []
    for entity in entities:
        if isinstance(entity, dict) and entity.get("mount-point"):
            return Path(str(entity["mount-point"]))
    return None


def _schedule_quit(on_quit: Callable[[], None] | None, delay: float = RELAUNCH_QUIT_DELAY_SEC) -> None:
    if on_quit is None:
        return

    def _run() -> None:
        try:
            on_quit()
        except Exception:
            logger.exception("Error invoking on_quit after update launch")

    timer = threading.Timer(delay, _run)
    timer.daemon = True
    timer.start()


def _apply_windows_update(
    new_exe: Path,
    *,
    current_exe: Path | None = None,
    pid: int | None = None,
    on_quit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    with new_exe.open("rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":
        try:
            new_exe.unlink()
        except OSError:
            pass
        raise UpdateError(f"Downloaded Windows executable has invalid signature: {magic!r}")

    target_exe = Path(current_exe or sys.executable).resolve()
    target_pid = os.getpid() if pid is None else int(pid)
    cmd_script = _build_windows_update_cmd(new_exe, target_exe, target_pid)

    fd, cmd_name = tempfile.mkstemp(prefix="screenpeek-update-", suffix=".cmd")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        fh.write(cmd_script)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["cmd.exe", "/c", cmd_name],
        creationflags=creationflags,
        close_fds=True,
        env=_clean_env_for_relaunch(),
    )
    logger.info("Scheduled Windows in-place update from %s -> %s", new_exe, target_exe)
    _schedule_quit(on_quit)
    return {"ok": True, "mode": "restart", "path": str(new_exe)}


def _open_path_macos(path: Path) -> None:
    subprocess.Popen(["open", str(path)], close_fds=True, env=_clean_env_for_relaunch())


def _macos_updater_log_path() -> Path:
    return Path.home() / "Library" / "Logs" / "ScreenPeak-updater.log"


def _build_macos_update_script(wait_pids: list[int]) -> str:
    """Build detached macOS shell script that waits for PIDs, replaces .app, relaunches.

    Does NOT unconditionally reset TCC ScreenCapture permissions so updates
    preserve already-granted access whenever macOS allows it; users can still
    trigger an explicit reset via the "Сбросить и открыть" banner button.
    """
    pid_list = " ".join(str(int(p)) for p in wait_pids if int(p) > 0)
    return (
        'old_app="$1"; new_app="$2"; mount="$3"; bundle_id="$4"; log_file="$5"; '
        'mkdir -p "$(dirname "$log_file")" >/dev/null 2>&1 || true; '
        'exec >>"$log_file" 2>&1; '
        'echo "=== $(date "+%Y-%m-%d %H:%M:%S") ScreenPeak updater started ==="; '
        f'for pid in {pid_list}; do '
        '  i=0; '
        '  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 50 ]; do '
        '    sleep 0.2; i=$((i + 1)); '
        '  done; '
        '  echo "Wait finished for pid=$pid after $i ticks"; '
        'done; '
        'if rm -rf "$old_app" && ditto "$new_app" "$old_app"; then '
        '  echo "Replaced bundle successfully: $old_app"; '
        'else '
        '  echo "ERROR: Failed to replace bundle $old_app from $new_app"; '
        '  hdiutil detach "$mount" -quiet || true; '
        '  exit 1; '
        'fi; '
        'hdiutil detach "$mount" -quiet || true; '
        'open -n "$old_app"; '
        'echo "Launched updated bundle: $old_app"'
    )


def _apply_macos_update(
    dmg_path: Path,
    *,
    executable_path: str | Path | None = None,
    bundle_id: str = __bundle_id__,
    wait_pids: list[int] | None = None,
    log_path: Path | None = None,
    on_quit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    size = dmg_path.stat().st_size
    if size < MIN_MACOS_DMG_BYTES:
        raise UpdateError(f"Downloaded DMG is unexpectedly small ({size} bytes)")

    old_app = _find_macos_app_bundle(executable_path or sys.executable)
    if (
        old_app is None
        or "/AppTranslocation/" in str(old_app)
        or not os.access(old_app.parent, os.W_OK)
    ):
        logger.info("Opening DMG manually (app=%s, writable=%s)", old_app, bool(old_app and os.access(old_app.parent, os.W_OK)))
        _open_path_macos(dmg_path)
        return {
            "ok": True,
            "mode": "manual_dmg",
            "path": str(dmg_path),
            "message": "Образ открыт — перетащите ScreenPeak.app в «Программы» (Applications).",
        }

    mount_point: Path | None = None
    try:
        proc = subprocess.run(
            ["hdiutil", "attach", "-nobrowse", "-readonly", "-plist", str(dmg_path)],
            check=False,
            capture_output=True,
            timeout=30,
        )
        if proc.returncode != 0:
            raise UpdateError(f"hdiutil attach failed: {proc.stderr.decode('utf-8', errors='replace').strip()}")
        mount_point = _parse_hdiutil_mount_point(proc.stdout)
        if mount_point is None or not mount_point.is_dir():
            raise UpdateError("Could not determine mount point from hdiutil plist output")

        preferred = mount_point / old_app.name
        if preferred.is_dir():
            new_app = preferred
        else:
            candidates = sorted(p for p in mount_point.iterdir() if p.suffix.lower() == ".app" and p.is_dir())
            if not candidates:
                raise UpdateError(f"No .app bundle found inside mounted DMG {mount_point}")
            new_app = candidates[0]

        pids = list(wait_pids) if wait_pids is not None else [os.getpid()]
        updater_log = log_path or _macos_updater_log_path()
        script = _build_macos_update_script(pids)
        subprocess.Popen(
            [
                "sh",
                "-c",
                script,
                "screenpeek-updater",
                str(old_app),
                str(new_app),
                str(mount_point),
                bundle_id,
                str(updater_log),
            ],
            start_new_session=True,
            close_fds=True,
            env=_clean_env_for_relaunch(),
        )
        logger.info("Scheduled macOS app swap %s -> %s (mount %s, pids=%s, log=%s)", new_app, old_app, mount_point, pids, updater_log)
        _schedule_quit(on_quit)
        return {"ok": True, "mode": "restart", "path": str(dmg_path), "log": str(updater_log)}
    except Exception:
        logger.exception("Automatic macOS DMG install failed; falling back to opening DMG manually")
        if mount_point is not None:
            try:
                subprocess.run(["hdiutil", "detach", str(mount_point), "-quiet"], check=False, timeout=10)
            except Exception:
                pass
        _open_path_macos(dmg_path)
        return {
            "ok": True,
            "mode": "manual_dmg",
            "path": str(dmg_path),
            "message": "Не удалось заменить автоматически — образ открыт для ручной установки.",
        }


async def download_and_apply_update(
    release: ReleaseInfo,
    *,
    app_name: str = __app_name__,
    current_version: str = __version__,
    bundle_id: str = __bundle_id__,
    is_frozen: bool | None = None,
    platform_name: str | None = None,
    wait_pids: list[int] | None = None,
    on_quit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Download the matching release asset and apply it (or open release page when unfrozen)."""
    frozen = bool(getattr(sys, "frozen", False)) if is_frozen is None else bool(is_frozen)
    plat = (platform_name or sys.platform).lower()

    if not frozen or release.asset is None:
        logger.info("Opening release page in browser (frozen=%s, asset=%s)", frozen, release.asset)
        webbrowser.open(release.html_url)
        return {
            "ok": True,
            "mode": "browser",
            "url": release.html_url,
            "message": "Страница релиза открыта в браузере.",
        }

    try:
        asset = release.asset
        if plat.startswith("win"):
            dest_dir = Path(tempfile.gettempdir())
            dest_path = dest_dir / f"{app_name}-{release.tag_name}-{asset.name}"
            downloaded = await _download_file_atomic(
                asset.download_url,
                dest_path,
                app_name=app_name,
                current_version=current_version,
                platform_name=plat,
            )
            return _apply_windows_update(downloaded, on_quit=on_quit)

        if plat.startswith("darwin"):
            dest_dir = Path.home() / "Downloads"
            dest_path = dest_dir / asset.name
            downloaded = await _download_file_atomic(
                asset.download_url,
                dest_path,
                app_name=app_name,
                current_version=current_version,
                platform_name=plat,
            )
            return _apply_macos_update(downloaded, bundle_id=bundle_id, wait_pids=wait_pids, on_quit=on_quit)

        webbrowser.open(release.html_url)
        return {"ok": True, "mode": "browser", "url": release.html_url}
    except Exception as exc:
        logger.exception("Failed to download or apply update %s", release.tag_name)
        return {"ok": False, "error": f"Ошибка обновления: {exc}"}


def download_and_apply_update_sync(
    release: ReleaseInfo,
    *,
    app_name: str = __app_name__,
    current_version: str = __version__,
    bundle_id: str = __bundle_id__,
    is_frozen: bool | None = None,
    platform_name: str | None = None,
    wait_pids: list[int] | None = None,
    on_quit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Synchronous convenience wrapper around :func:`download_and_apply_update`."""
    return asyncio.run(
        download_and_apply_update(
            release,
            app_name=app_name,
            current_version=current_version,
            bundle_id=bundle_id,
            is_frozen=is_frozen,
            platform_name=platform_name,
            wait_pids=wait_pids,
            on_quit=on_quit,
        )
    )
