"""Unit tests for screenpeek.crypto."""

from __future__ import annotations

import unittest

from screenpeek.crypto import (
    KEY_SIZE,
    NONCE_SIZE,
    TAG_SIZE,
    BearerAuthenticator,
    CryptoError,
    FrameCipher,
    SecurityContext,
    derive_keys,
    secret_fingerprint,
)


class TestCrypto(unittest.TestCase):
    SECRET_A = "screenpeek-shared-secret-alpha-0123456789"
    SECRET_B = "screenpeek-shared-secret-bravo-9876543210"

    def test_derive_keys_separation_and_determinism(self) -> None:
        tok1, key1 = derive_keys(self.SECRET_A)
        tok2, key2 = derive_keys(self.SECRET_A)
        tok3, key3 = derive_keys(self.SECRET_B)

        self.assertEqual(tok1, tok2)
        self.assertEqual(key1, key2)
        self.assertEqual(len(key1), KEY_SIZE)
        self.assertNotEqual(tok1, tok3)
        self.assertNotEqual(key1, key3)
        self.assertNotEqual(tok1, self.SECRET_A)

    def test_short_secret_rejected(self) -> None:
        with self.assertRaises(CryptoError):
            derive_keys("short")

    def test_bearer_authenticator(self) -> None:
        auth = BearerAuthenticator.from_secret(self.SECRET_A)
        header = auth.authorization_header()["Authorization"]
        self.assertTrue(auth.verify_header(header))
        self.assertTrue(auth.verify_header(header.replace("Bearer ", "bearer ")))
        self.assertFalse(auth.verify_header(None))
        self.assertFalse(auth.verify_header(""))
        self.assertFalse(auth.verify_header("Basic abc123"))
        self.assertFalse(auth.verify_header("Bearer wrong-token"))
        self.assertFalse(BearerAuthenticator.from_secret(self.SECRET_B).verify_header(header))

    def test_frame_cipher_roundtrip_and_unique_nonces(self) -> None:
        tx = FrameCipher.from_secret(self.SECRET_A)
        rx = FrameCipher.from_secret(self.SECRET_A)
        plaintext = b"\xff\xd8\xff\xe0fake-jpeg-frame-bytes"
        aad = b"header-metadata-24-bytes"

        c1 = tx.seal(plaintext, aad=aad)
        c2 = tx.seal(plaintext, aad=aad)

        self.assertEqual(len(c1), NONCE_SIZE + len(plaintext) + TAG_SIZE)
        self.assertNotEqual(c1[:NONCE_SIZE], c2[:NONCE_SIZE])
        self.assertEqual(rx.open(c1, aad=aad), plaintext)
        self.assertEqual(rx.open(c2, aad=aad), plaintext)

    def test_frame_cipher_detects_tampering_and_wrong_key(self) -> None:
        tx = FrameCipher.from_secret(self.SECRET_A)
        rx_wrong = FrameCipher.from_secret(self.SECRET_B)
        rx_ok = FrameCipher.from_secret(self.SECRET_A)
        aad = b"012345678901234567890123"
        sealed = tx.seal(b"secret-pixels", aad=aad)

        with self.assertRaises(CryptoError):
            rx_wrong.open(sealed, aad=aad)

        # Flip one bit in ciphertext.
        corrupted = bytearray(sealed)
        corrupted[-1] ^= 0x01
        with self.assertRaises(CryptoError):
            rx_ok.open(bytes(corrupted), aad=aad)

        # Modified AAD must fail GCM tag verification.
        with self.assertRaises(CryptoError):
            rx_ok.open(sealed, aad=b"X12345678901234567890123")

        # Truncated payload must fail cleanly.
        with self.assertRaises(CryptoError):
            rx_ok.open(b"short", aad=aad)

    def test_fingerprint_consistency(self) -> None:
        ctx = SecurityContext(self.SECRET_A)
        self.assertEqual(ctx.fingerprint, secret_fingerprint(self.SECRET_A))
        self.assertEqual(len(ctx.fingerprint), 8)
        self.assertNotEqual(ctx.fingerprint, secret_fingerprint(self.SECRET_B))


if __name__ == "__main__":
    unittest.main()
