from __future__ import annotations

import base64
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


class SecretBox:
    """Fernet wrapper for module secrets at rest."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.key_path: Path = settings.key_path
        self._key = self._load_or_create_key()
        self.fernet = Fernet(self._key)

    @property
    def raw_key(self) -> bytes:
        return base64.urlsafe_b64decode(self._key)

    def _load_or_create_key(self) -> bytes:
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        if self.key_path.exists():
            key = self.key_path.read_bytes().strip()
            if not key:
                raise RuntimeError(f"empty secret key file: {self.key_path}")
            return key
        key = Fernet.generate_key()
        self.key_path.write_bytes(key)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return key

    def encrypt(self, value: str) -> str:
        return self.fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self.fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError("unable to decrypt secret; key may have been rotated") from exc
