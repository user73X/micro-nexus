from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import Settings
from .db import Database
from .errors import AuthError, ConfigError, Forbidden
from .secretbox import SecretBox
from .store import ModuleStore, TokenStore

SESSION_COOKIE = "nx_session"
CSRF_COOKIE = "nx_csrf"


@dataclass
class Principal:
    kind: str  # admin | token
    id: str
    scopes: list[str] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        return self.kind == "admin"


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def scope_allows(scopes: list[str], required: str) -> bool:
    if "*" in scopes or required in scopes:
        return True
    if required.startswith("capability:call:"):
        return "capability:call:*" in scopes
    if required.startswith("event:ingress:"):
        return "event:ingress:*" in scopes
    if required.startswith("rules:run:"):
        return "rules:run:*" in scopes
    return False


class AuthService:
    def __init__(self, settings: Settings, db: Database, secret_box: SecretBox, token_store: TokenStore) -> None:
        self.settings = settings
        self.db = db
        self.secret_box = secret_box
        self.token_store = token_store
        self.modules = ModuleStore(db)
        self.hasher = PasswordHasher()
        self.serializer = URLSafeTimedSerializer(
            secret_key=self._session_secret(),
            salt="nexus-session-v1",
            signer_kwargs={"digest_method": hashlib.sha256},
        )

    def _session_secret(self) -> bytes:
        # Derive a dedicated session key from the Fernet key material.
        return hmac.new(self.secret_box.raw_key, b"nexus-session-v1", hashlib.sha256).digest()

    async def ensure_admin(self) -> None:
        existing = await self.db.get_setting("auth.admin_password_hash")
        if existing:
            return
        password = self.settings.admin_password
        if not password:
            raise ConfigError(
                "NEXUS_ADMIN_PASSWORD is required on first startup; no default administrator password is generated"
            )
        if len(password) < 12:
            raise ConfigError("NEXUS_ADMIN_PASSWORD must be at least 12 characters")
        await self.db.set_setting("auth.admin_password_hash", self.hasher.hash(password), sensitive=True)
        await self.db.set_setting("auth.session_epoch", 0)
        await self.db.set_setting("auth.admin_username", self.settings.admin_username)

    async def verify_password(self, password: str) -> bool:
        stored = await self.db.get_setting("auth.admin_password_hash")
        if not stored:
            return False
        try:
            return self.hasher.verify(stored, password)
        except VerifyMismatchError:
            return False

    async def change_password(self, old_password: str, new_password: str) -> None:
        if not await self.verify_password(old_password):
            raise AuthError("current password is incorrect")
        if len(new_password) < 12:
            raise Forbidden("new password must be at least 12 characters")
        await self.db.set_setting("auth.admin_password_hash", self.hasher.hash(new_password), sensitive=True)
        epoch = int(await self.db.get_setting("auth.session_epoch", 0)) + 1
        await self.db.set_setting("auth.session_epoch", epoch)

    async def session_epoch(self) -> int:
        return int(await self.db.get_setting("auth.session_epoch", 0))

    async def create_session(self) -> tuple[str, str]:
        epoch = await self.session_epoch()
        csrf = secrets.token_urlsafe(32)
        payload = {"sub": self.settings.admin_username, "csrf": csrf, "iat": int(time.time()), "epoch": epoch}
        return self.serializer.dumps(payload), csrf

    async def decode_session(self, token: str) -> dict[str, Any] | None:
        try:
            payload = self.serializer.loads(token, max_age=self.settings.session_absolute_days * 86_400)
        except (BadSignature, SignatureExpired):
            return None
        if not isinstance(payload, dict) or not payload.get("sub"):
            return None
        if int(payload.get("epoch", -1)) != await self.session_epoch():
            return None
        return payload

    async def create_token(self, name: str, scopes: list[str]) -> tuple[str, dict[str, Any]]:
        raw = "nx_" + secrets.token_urlsafe(32)
        prefix = raw[:12]
        record = await self.token_store.create(
            name=name, token_prefix=prefix, token_hash=hash_token(raw), scopes=scopes
        )
        return raw, record

    async def verify_token(self, raw: str) -> Principal | None:
        if not raw.startswith("nx_"):
            return None
        record = await self.token_store.get_by_hash(hash_token(raw))
        if record is None or record.get("revoked_at_ms"):
            return None
        await self.token_store.touch(record["id"])
        import json

        try:
            scopes = json.loads(record["scopes_json"])
        except Exception:
            scopes = []
        return Principal(kind="token", id=record["id"], scopes=[str(s) for s in scopes])
