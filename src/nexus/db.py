from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from .config import Settings


def now_ms() -> int:
    return int(time.time() * 1000)


class Database:
    """Small async SQLite wrapper.

    A single connection is used for the whole hub.  All access is serialized by
    an asyncio lock; the write transaction context manager keeps the lock for
    its duration so callers cannot interleave statements.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._in_transaction = False

    @property
    def connection(self) -> aiosqlite.Connection:
        if self.conn is None:
            raise RuntimeError("database is not connected")
        return self.conn

    async def connect(self) -> None:
        self.settings.ensure_dirs()
        self.conn = await aiosqlite.connect(self.settings.database_path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA foreign_keys = ON")
        await self.conn.execute("PRAGMA journal_mode = WAL")
        await self.conn.execute("PRAGMA synchronous = NORMAL")
        await self.conn.execute("PRAGMA busy_timeout = 5000")
        await self.conn.commit()
        await self._migrate()

    async def close(self) -> None:
        if self.conn is not None:
            try:
                await self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                await self.conn.commit()
            finally:
                await self.conn.close()
                self.conn = None

    async def _migrate(self) -> None:
        migrations_dir = Path(__file__).parent / "migrations"
        files = sorted(migrations_dir.glob("*.sql"))
        current = int((await self.fetchone("PRAGMA user_version"))[0])
        for path in files:
            version = int(path.stem.split("_", 1)[0])
            if version <= current:
                continue
            script = path.read_text(encoding="utf-8")
            await self.connection.executescript(script)
            await self.connection.commit()
            current = version

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        if self._in_transaction:
            yield
            return
        await self._lock.acquire()
        self._in_transaction = True
        try:
            await self.connection.execute("BEGIN IMMEDIATE")
            yield
            await self.connection.commit()
        except BaseException:
            await self.connection.rollback()
            raise
        finally:
            self._in_transaction = False
            self._lock.release()

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Cursor:
        if self._in_transaction:
            return await self.connection.execute(sql, tuple(params))
        async with self._lock:
            cursor = await self.connection.execute(sql, tuple(params))
            await self.connection.commit()
            return cursor

    async def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> aiosqlite.Cursor:
        if self._in_transaction:
            return await self.connection.executemany(sql, [tuple(row) for row in rows])
        async with self._lock:
            cursor = await self.connection.executemany(sql, [tuple(row) for row in rows])
            await self.connection.commit()
            return cursor

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        if self._in_transaction:
            cursor = await self.connection.execute(sql, tuple(params))
            return list(await cursor.fetchall())
        async with self._lock:
            cursor = await self.connection.execute(sql, tuple(params))
            return list(await cursor.fetchall())

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        if self._in_transaction:
            cursor = await self.connection.execute(sql, tuple(params))
            return await cursor.fetchone()
        async with self._lock:
            cursor = await self.connection.execute(sql, tuple(params))
            return await cursor.fetchone()

    async def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        row = await self.fetchone(sql, params)
        return row[0] if row is not None else None

    async def get_setting(self, key: str, default: Any = None) -> Any:
        row = await self.fetchone("SELECT value_json FROM settings WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except (TypeError, json.JSONDecodeError):
            return default

    async def set_setting(self, key: str, value: Any, *, sensitive: bool = False) -> None:
        await self.execute(
            """
            INSERT INTO settings(key, value_json, sensitive) VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, sensitive = excluded.sensitive
            """,
            (key, json.dumps(value, ensure_ascii=False), 1 if sensitive else 0),
        )

    async def delete_setting(self, key: str) -> None:
        await self.execute("DELETE FROM settings WHERE key = ?", (key,))

    async def write_log(
        self,
        level: str,
        logger: str,
        message: str,
        *,
        module_id: str | None = None,
        job_id: str | None = None,
        trace_id: str | None = None,
        event_id: str | None = None,
        capability: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO logs(ts_ms, level, logger, module_id, job_id, trace_id, event_id, capability, msg, extra_json)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ms(),
                level.upper(),
                logger,
                module_id,
                job_id,
                trace_id,
                event_id,
                capability,
                message,
                json.dumps(extra, ensure_ascii=False) if extra else None,
            ),
        )

    async def audit(
        self,
        actor_type: str,
        actor_id: str,
        action: str,
        target: str,
        *,
        result: str = "ok",
        ip: str | None = None,
        details: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> None:
        import uuid

        await self.execute(
            """
            INSERT INTO audit_log(id, ts_ms, actor_type, actor_id, action, target, result, ip, details_json, trace_id)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"aud_{uuid.uuid4().hex}",
                now_ms(),
                actor_type,
                actor_id,
                action,
                target,
                result,
                ip,
                json.dumps(details, ensure_ascii=False) if details else None,
                trace_id,
            ),
        )
