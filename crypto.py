import base64
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _get_cipher() -> AESGCM:
    key_b64 = os.getenv("ENCRYPTION_KEY", "").strip()
    if not key_b64:
        raise ValueError("ENCRYPTION_KEY missing in .env")
    key_b64 += "=" * (-len(key_b64) % 4)
    return AESGCM(base64.urlsafe_b64decode(key_b64))


def encrypt_text(plain_text: str) -> str:
    nonce = os.urandom(12)
    ciphertext = _get_cipher().encrypt(nonce, plain_text.encode("utf-8"), None)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("utf-8")


def decrypt_text(token: str) -> str:
    raw = base64.urlsafe_b64decode(token.encode("utf-8"))
    nonce, ciphertext = raw[:12], raw[12:]
    return _get_cipher().decrypt(nonce, ciphertext, None).decode("utf-8")
