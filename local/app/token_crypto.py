from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import settings

PREFIX = "fernet:v1:"


def _fernet() -> Fernet:
    configured = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if configured:
        key = configured.encode("ascii")
    else:
        key_path = settings.data_dir / ".token_key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            key = key_path.read_bytes().strip()
        except FileNotFoundError:
            key = Fernet.generate_key()
            try:
                with key_path.open("xb") as target:
                    target.write(key)
            except FileExistsError:
                key = key_path.read_bytes().strip()
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
    try:
        return Fernet(key)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key") from exc


def encrypt_token(value: str) -> str:
    return PREFIX + _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_token(value: str) -> str:
    if not value.startswith(PREFIX):
        return value  # legacy plaintext; callers should persist encrypt_token(value).
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise RuntimeError("Stored Google token cannot be decrypted; restore .token_key or TOKEN_ENCRYPTION_KEY") from exc
