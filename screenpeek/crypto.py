"""Bearer authentication and AES-256-GCM frame encryption for ScreenPeek."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
import threading
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

NONCE_SIZE = 12
TAG_SIZE = 16
KEY_SIZE = 32
_AUTH_INFO = b"screenpeek-v1-bearer-auth"
_FRAME_KEY_INFO = b"screenpeek-v1-aes256gcm-frame"
_HKDF_SALT = b"ScreenPeek-LAN-MVP-v1"


class CryptoError(Exception):
    """Raised when encryption, decryption, or authentication fails."""


def _secret_to_bytes(shared_secret: str | bytes) -> bytes:
    if isinstance(shared_secret, bytes):
        raw = shared_secret
    elif isinstance(shared_secret, str):
        raw = shared_secret.strip().encode("utf-8")
    else:
        raise CryptoError("shared_secret must be str or bytes")
    if len(raw) < 16:
        raise CryptoError("shared_secret must be at least 16 bytes")
    return raw


def derive_keys(shared_secret: str | bytes) -> tuple[str, bytes]:
    """Derive distinct Bearer auth token and AES-256-GCM frame key via HKDF-SHA256."""
    ikm = _secret_to_bytes(shared_secret)
    auth_raw = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_SIZE,
        salt=_HKDF_SALT,
        info=_AUTH_INFO,
    ).derive(ikm)
    frame_key = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_SIZE,
        salt=_HKDF_SALT,
        info=_FRAME_KEY_INFO,
    ).derive(ikm)
    auth_token = base64.urlsafe_b64encode(auth_raw).decode("ascii").rstrip("=")
    return auth_token, frame_key


def secret_fingerprint(shared_secret: str | bytes) -> str:
    """Return a short non-reversible fingerprint so users can verify key pairing."""
    token, _ = derive_keys(shared_secret)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return digest[:8].upper()


@dataclass(frozen=True)
class BearerAuthenticator:
    """Constant-time HTTP Bearer token verifier derived from the shared secret."""

    token: str

    @classmethod
    def from_secret(cls, shared_secret: str | bytes) -> "BearerAuthenticator":
        token, _ = derive_keys(shared_secret)
        return cls(token=token)

    def authorization_header(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def extract_bearer_token(self, header_value: str | None) -> str | None:
        if not header_value:
            return None
        parts = header_value.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        return parts[1].strip() or None

    def verify_token(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.token.encode("utf-8"))

    def verify_header(self, header_value: str | None) -> bool:
        return self.verify_token(self.extract_bearer_token(header_value))


class FrameCipher:
    """AES-256-GCM cipher with per-instance random prefix + monotonic counter nonces.

    Wire payload layout: ``nonce (12 bytes) || ciphertext || tag (16 bytes)``.
    Using a random 4-byte session prefix combined with an 8-byte monotonic counter
    guarantees unique nonces per session without needing synchronized clocks.
    """

    def __init__(self, frame_key: bytes, *, nonce_prefix: bytes | None = None) -> None:
        if len(frame_key) != KEY_SIZE:
            raise CryptoError(f"AES-256-GCM key must be {KEY_SIZE} bytes")
        if nonce_prefix is None:
            nonce_prefix = os.urandom(4)
        if len(nonce_prefix) != 4:
            raise CryptoError("nonce_prefix must be exactly 4 bytes")
        self._aead = AESGCM(frame_key)
        self._prefix = nonce_prefix
        self._counter = 0
        self._lock = threading.Lock()

    @classmethod
    def from_secret(cls, shared_secret: str | bytes) -> "FrameCipher":
        _, frame_key = derive_keys(shared_secret)
        return cls(frame_key)

    def _next_nonce(self) -> bytes:
        with self._lock:
            self._counter += 1
            if self._counter > 0xFFFFFFFFFFFFFFFF:
                self._prefix = os.urandom(4)
                self._counter = 1
            seq = self._counter
        return self._prefix + struct.pack("!Q", seq)

    def seal(self, plaintext: bytes, *, aad: bytes = b"") -> bytes:
        """Encrypt plaintext and return ``nonce(12) + ciphertext + tag(16)``."""
        nonce = self._next_nonce()
        ct = self._aead.encrypt(nonce, plaintext, aad or None)
        return nonce + ct

    def open(self, sealed: bytes, *, aad: bytes = b"") -> bytes:
        """Decrypt ``nonce(12) + ciphertext + tag(16)`` verifying AAD integrity."""
        if len(sealed) < NONCE_SIZE + TAG_SIZE:
            raise CryptoError("Encrypted frame is too short")
        nonce = sealed[:NONCE_SIZE]
        ct = sealed[NONCE_SIZE:]
        try:
            return self._aead.decrypt(nonce, ct, aad or None)
        except InvalidTag as exc:
            raise CryptoError("Frame authentication failed (wrong secret or tampered data)") from exc


class SecurityContext:
    """Convenience bundle holding Bearer auth, fingerprint, and frame cipher factory."""

    def __init__(self, shared_secret: str | bytes) -> None:
        self.auth_token, self.frame_key = derive_keys(shared_secret)
        self.authenticator = BearerAuthenticator(token=self.auth_token)
        self.fingerprint = hashlib.sha256(self.auth_token.encode("ascii")).hexdigest()[:8].upper()

    def create_cipher(self) -> FrameCipher:
        """Create a fresh FrameCipher with an independent random nonce prefix."""
        return FrameCipher(self.frame_key)
