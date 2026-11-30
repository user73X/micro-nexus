from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from .config import Settings
from .db import Database, now_ms
from .errors import PayloadTooLarge, RuleInvalid
from .store import EventStore

EVENT_SOURCE_RE = re.compile(r"^[A-Za-z0-9_:.-]{1,128}$")
EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


def _parse_time(value: Any) -> int:
    if value is None:
        return now_ms()
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    return now_ms()


class EventService:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.store = EventStore(db)
        self.on_event: EventHandler | None = None
        self._subscribers: set[asyncio.Queue] = set()

    def set_handler(self, handler: EventHandler) -> None:
        self.on_event = handler

    async def emit(
        self,
        *,
        source: str,
        type_: str,
        payload: Any,
        occurred_at: Any = None,
        trace_id: str | None = None,
        schema: str | None = None,
        ingress_token_id: str | None = None,
    ) -> dict[str, Any]:
        if not EVENT_SOURCE_RE.match(source):
            raise RuleInvalid(f"invalid event source: {source!r}")
        if not EVENT_TYPE_RE.match(type_):
            raise RuleInvalid(f"invalid event type: {type_!r}")
        if payload is None:
            payload = {}
        if not isinstance(payload, (dict, list)):
            raise RuleInvalid("event payload must be a JSON object or array")
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        size = len(payload_json.encode("utf-8"))
        if size > self.settings.limits.max_event_bytes:
            raise PayloadTooLarge(
                f"event payload exceeds {self.settings.limits.max_event_bytes} bytes",
                details={"size": size},
            )
        record = await self.store.insert(
            {
                "id": f"evt_{uuid.uuid4().hex}",
                "source": source,
                "type": type_,
                "occurred_at_ms": _parse_time(occurred_at),
                "received_at_ms": now_ms(),
                "payload_json": payload_json,
                "payload_summary": payload_json[:1024],
                "trace_id": trace_id,
                "ingress_token_id": ingress_token_id,
                "size_bytes": size,
            }
        )
        record["payload"] = payload
        if schema:
            record["schema"] = schema
        self._publish(record)
        if self.on_event is not None:
            try:
                await self.on_event(record)
            except Exception:
                import logging

                logging.getLogger("nexus.events").exception("event handler failed")
        return record

    async def system_event(self, type_: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.emit(source="system", type_=type_, payload=payload)

    def _publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    async def list(self, *, source: str | None = None, type_: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.store.list(source=source, type_=type_, limit=limit)
        for row in rows:
            try:
                row["payload"] = json.loads(row.pop("payload_json"))
            except Exception:
                row["payload"] = None
        return rows

    async def get(self, event_id: str) -> dict[str, Any] | None:
        row = await self.store.get(event_id)
        if row is not None:
            try:
                row["payload"] = json.loads(row.pop("payload_json"))
            except Exception:
                row["payload"] = None
        return row
