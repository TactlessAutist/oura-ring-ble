from __future__ import annotations

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def normalize_auth_key(value: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("0x"):
            text = text[2:]
        text = text.replace("-", "").replace(" ", "")
        result = bytes.fromhex(text)
    else:
        result = bytes(value)
    if len(result) != 16:
        raise ValueError(f"auth key must be 16 bytes, got {len(result)}")
    return result


def encrypt_auth_nonce(
    auth_key: bytes | bytearray | memoryview | str,
    nonce: bytes | bytearray | memoryview,
) -> bytes:
    key = normalize_auth_key(auth_key)
    nonce_bytes = bytes(nonce)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(nonce_bytes) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()
