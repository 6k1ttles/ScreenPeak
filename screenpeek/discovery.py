"""mDNS peer discovery via zeroconf (_screenpeek._tcp.local.)."""

from __future__ import annotations

import logging
import platform
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from . import __service_type__, __version__

logger = logging.getLogger(__name__)

try:
    from zeroconf import (  # type: ignore[import-not-found]
        IPVersion,
        ServiceBrowser,
        ServiceInfo,
        ServiceListener,
        Zeroconf,
    )

    _ZEROCONF_AVAILABLE = True
except ImportError:  # pragma: no cover
    _ZEROCONF_AVAILABLE = False
    IPVersion = None  # type: ignore[assignment]
    ServiceBrowser = None  # type: ignore[assignment]
    ServiceInfo = None  # type: ignore[assignment]
    ServiceListener = object  # type: ignore[assignment,misc]
    Zeroconf = None  # type: ignore[assignment]


@dataclass(frozen=True)
class PeerInfo:
    """Discovered remote ScreenPeek peer on the local network."""

    device_id: str
    device_name: str
    host: str
    port: int
    platform: str = ""
    version: str = ""
    fingerprint: str = ""
    encrypted: bool = True
    addresses: tuple[str, ...] = field(default_factory=tuple)
    last_seen: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["addresses"] = list(self.addresses)
        return data


def _is_virtual_or_link_local(ip: str) -> bool:
    """Identify loopback, link-local, and TUN/VPN/benchmark virtual IPv4 subnets."""
    if ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("0."):
        return True
    # 198.18.0.0/15 is commonly used by fake-IP / TUN VPN adapters (Clash/Mihomo/Surge).
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return True
    return False


def _ip_priority(ip: str, local_ips: list[str] | None = None) -> tuple[int, int]:
    """Rank candidate IPv4 addresses (lower is better)."""
    if _is_virtual_or_link_local(ip):
        return (4, 0)
    # Prefer addresses sharing a /24 subnet with this host's local LAN IP.
    if local_ips:
        parts = ip.split(".")
        if len(parts) == 4:
            prefix24 = ".".join(parts[:3]) + "."
            for lip in local_ips:
                if not _is_virtual_or_link_local(lip) and lip.startswith(prefix24):
                    return (0, 0)
    if ip.startswith("192.168."):
        return (1, 0)
    if ip.startswith("10."):
        return (2, 0)
    # 172.16.0.0/12 often includes Hyper-V / WSL2 / Docker virtual bridges (e.g. 172.21.16.1).
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return (3, 0)
    return (2, 1)


def select_best_ipv4(addresses: list[str] | tuple[str, ...], *, local_ips: list[str] | None = None) -> str:
    """Choose the best LAN IPv4 address from mDNS candidates."""
    if not addresses:
        return ""
    if local_ips is None:
        local_ips = get_local_lan_ips()
    return min(addresses, key=lambda ip: _ip_priority(ip, local_ips))


def get_local_lan_ips() -> list[str]:
    """Return prioritized non-loopback local IPv4 addresses (filtering virtual/VPN adapters)."""
    raw_ips: list[str] = []

    # Primary routing interface trick (no packet is actually sent over UDP connect).
    primary_ip = ""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            cand = sock.getsockname()[0]
            if cand and not _is_virtual_or_link_local(cand):
                primary_ip = cand
                raw_ips.append(cand)
        finally:
            sock.close()
    except OSError:
        pass

    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET):
            ip = res[4][0]
            if ip and not _is_virtual_or_link_local(ip) and ip not in raw_ips:
                raw_ips.append(ip)
    except OSError:
        pass

    if not raw_ips:
        return ["127.0.0.1"]

    # Prefer the OS primary routing interface; drop 172.16-31 bridges if a real LAN IP exists.
    real_lan = [ip for ip in raw_ips if _ip_priority(ip)[0] <= 2]
    chosen = real_lan if real_lan else raw_ips
    chosen.sort(key=lambda ip: (0 if ip == primary_ip else 1, _ip_priority(ip)))
    return chosen


def _sanitize_service_label(name: str, device_id: str) -> str:
    allowed = [ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in name.strip()]
    slug = "".join(allowed).strip("-_")[:32] or "device"
    return f"{slug}-{device_id[:6]}"


class _PeerServiceListener(ServiceListener):  # type: ignore[misc]
    def __init__(self, manager: "ScreenPeekDiscovery") -> None:
        self._manager = manager

    def add_service(self, zc: Any, type_: str, name: str) -> None:
        self._manager._on_service_updated(zc, type_, name)

    def update_service(self, zc: Any, type_: str, name: str) -> None:
        self._manager._on_service_updated(zc, type_, name)

    def remove_service(self, zc: Any, type_: str, name: str) -> None:
        del zc, type_
        self._manager._on_service_removed(name)


class ScreenPeekDiscovery:
    """Publishes this device and browses LAN peers via ``_screenpeek._tcp.local.``."""

    def __init__(
        self,
        *,
        device_id: str,
        device_name: str,
        port: int,
        fingerprint: str,
        advertise_server: bool = True,
        encrypted: bool = True,
        on_peers_changed: Callable[[list[PeerInfo]], None] | None = None,
    ) -> None:
        self._device_id = device_id
        self._device_name = device_name
        self._port = int(port)
        self._fingerprint = fingerprint
        self._advertise_server = advertise_server
        self._encrypted = encrypted
        self._on_peers_changed = on_peers_changed

        self._lock = threading.Lock()
        self._zeroconf: Any = None
        self._browser: Any = None
        self._service_info: Any = None
        self._peers_by_service: dict[str, PeerInfo] = {}
        self._started = False

    @property
    def available(self) -> bool:
        return _ZEROCONF_AVAILABLE

    def start(self) -> bool:
        """Start mDNS browsing and optional local service registration."""
        if not _ZEROCONF_AVAILABLE:
            logger.warning("zeroconf is not installed; mDNS peer discovery disabled")
            return False

        with self._lock:
            if self._started:
                return True
            try:
                zc = Zeroconf(ip_version=IPVersion.V4Only)
                self._zeroconf = zc
                if self._advertise_server:
                    self._register_locked(zc)
                listener = _PeerServiceListener(self)
                self._browser = ServiceBrowser(zc, __service_type__, listener)
                self._started = True
                logger.info("mDNS discovery active for %s", __service_type__)
                return True
            except Exception as exc:
                logger.warning("Failed to start mDNS discovery: %s", exc)
                self._cleanup_locked()
                return False

    def _register_locked(self, zc: Any) -> None:
        ips = get_local_lan_ips()
        label = _sanitize_service_label(self._device_name, self._device_id)
        service_name = f"{label}.{__service_type__}"
        props = {
            b"id": self._device_id.encode("utf-8"),
            b"name": self._device_name.encode("utf-8"),
            b"plat": platform.system().lower().encode("utf-8"),
            b"ver": __version__.encode("utf-8"),
            b"fp": self._fingerprint.encode("utf-8"),
            b"enc": b"1" if self._encrypted else b"0",
        }
        packed_addrs = [socket.inet_aton(ip) for ip in ips if "." in ip]
        info = ServiceInfo(
            type_=__service_type__,
            name=service_name,
            addresses=packed_addrs,
            port=self._port,
            properties=props,
            server=f"{label}.local.",
        )
        zc.register_service(info, allow_name_change=True)
        self._service_info = info
        logger.info("Advertised %s on %s:%d", service_name, ips[0], self._port)

    def update_metadata(
        self,
        *,
        device_name: str | None = None,
        port: int | None = None,
        fingerprint: str | None = None,
        encrypted: bool | None = None,
    ) -> None:
        """Re-register mDNS TXT record when user edits name/port/secret."""
        with self._lock:
            if device_name is not None:
                self._device_name = device_name
            if port is not None:
                self._port = int(port)
            if fingerprint is not None:
                self._fingerprint = fingerprint
            if encrypted is not None:
                self._encrypted = encrypted
            if not self._started or self._zeroconf is None or not self._advertise_server:
                return
            try:
                if self._service_info is not None:
                    self._zeroconf.unregister_service(self._service_info)
                    self._service_info = None
                self._register_locked(self._zeroconf)
            except Exception as exc:
                logger.warning("Failed to update mDNS registration: %s", exc)

    def _on_service_updated(self, zc: Any, type_: str, name: str) -> None:
        try:
            info = zc.get_service_info(type_, name, timeout=2000)
        except Exception as exc:
            logger.debug("get_service_info error for %s: %s", name, exc)
            return
        if info is None:
            return

        raw_props = info.properties or {}

        def _prop(key: bytes, default: str = "") -> str:
            val = raw_props.get(key)
            if val is None:
                return default
            if isinstance(val, bytes):
                return val.decode("utf-8", errors="replace")
            return str(val)

        peer_id = _prop(b"id")
        if peer_id and peer_id == self._device_id:
            return  # Ignore self in peer list.

        addresses = tuple(info.parsed_addresses(IPVersion.V4Only))
        if not addresses:
            return

        best_host = select_best_ipv4(addresses)
        if len(addresses) > 1:
            logger.debug("mDNS peer %s advertised %s -> selected %s", name, addresses, best_host)

        peer = PeerInfo(
            device_id=peer_id or name,
            device_name=_prop(b"name", name.split(".")[0]),
            host=best_host,
            port=int(info.port),
            platform=_prop(b"plat"),
            version=_prop(b"ver"),
            fingerprint=_prop(b"fp"),
            encrypted=_prop(b"enc", "1") == "1",
            addresses=addresses,
            last_seen=time.time(),
        )
        with self._lock:
            self._peers_by_service[name] = peer
            snapshot = self._sorted_peers_locked()
        self._emit(snapshot)

    def _on_service_removed(self, name: str) -> None:
        changed = False
        with self._lock:
            if name in self._peers_by_service:
                del self._peers_by_service[name]
                changed = True
            snapshot = self._sorted_peers_locked()
        if changed:
            self._emit(snapshot)

    def _sorted_peers_locked(self) -> list[PeerInfo]:
        return sorted(self._peers_by_service.values(), key=lambda p: (p.device_name.lower(), p.host))

    def _emit(self, peers: list[PeerInfo]) -> None:
        if self._on_peers_changed is not None:
            try:
                self._on_peers_changed(peers)
            except Exception:
                logger.exception("on_peers_changed callback failed")

    def list_peers(self) -> list[PeerInfo]:
        with self._lock:
            return self._sorted_peers_locked()

    def _cleanup_locked(self) -> None:
        if self._browser is not None:
            try:
                self._browser.cancel()
            except Exception:
                pass
            self._browser = None
        if self._zeroconf is not None:
            if self._service_info is not None:
                try:
                    self._zeroconf.unregister_service(self._service_info)
                except Exception:
                    pass
                self._service_info = None
            try:
                self._zeroconf.close()
            except Exception:
                pass
            self._zeroconf = None
        self._started = False

    def stop(self) -> None:
        """Unregister service and stop mDNS browsing with short timeout."""
        def _do_stop() -> None:
            with self._lock:
                self._cleanup_locked()
                self._peers_by_service.clear()

        t = threading.Thread(target=_do_stop, name="screenpeek-mdns-stop", daemon=True)
        t.start()
        t.join(timeout=1.0)
