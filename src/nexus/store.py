from __future__ import annotations

import json
import re
import uuid
from typing import Any

from .db import Database, now_ms
from .errors import StateInvalidKey, StateQuotaExceeded

STATE_NAMESPACE_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
STATE_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
RULE_STATE_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def rowdict(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class ModuleStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert(self, loaded: Any) -> dict[str, Any]:
        manifest = loaded.manifest
        existing = await self.get(manifest.id)
        ts = now_ms()
        payload = (
            manifest.name,
            manifest.version,
            manifest.manifest_version,
            manifest.protocol,
            loaded.manifest_hash,
            json.dumps(loaded.raw, ensure_ascii=False),
            manifest.runtime.lifecycle,
            manifest.runtime.type,
            ts,
        )
        if existing is None:
            await self.db.execute(
                """
                INSERT INTO modules(
                    id, name, version, manifest_version, protocol, manifest_hash, manifest_json,
                    lifecycle, runtime_type, status, enabled, restart_required, restart_count,
                    created_at_ms, updated_at_ms
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'disabled', 0, 0, 0, ?, ?)
                """,
                (manifest.id, *payload, ts),
            )
        else:
            restart_required = 1 if existing["manifest_hash"] != loaded.manifest_hash else existing["restart_required"]
            await self.db.execute(
                """
                UPDATE modules SET
                    name=?, version=?, manifest_version=?, protocol=?, manifest_hash=?, manifest_json=?,
                    lifecycle=?, runtime_type=?, restart_required=?, updated_at_ms=?
                WHERE id=?
                """,
                (*payload[:-1], restart_required, ts, manifest.id),
            )
        return await self.get(manifest.id)  # type: ignore[return-value]

    async def get(self, module_id: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM modules WHERE id = ?", (module_id,)))

    async def list(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall("SELECT * FROM modules ORDER BY id")
        return [dict(row) for row in rows]

    async def set_enabled(self, module_id: str, enabled: bool, *, status: str | None = None) -> None:
        await self.db.execute(
            "UPDATE modules SET enabled=?, status=?, updated_at_ms=? WHERE id=?",
            (1 if enabled else 0, status or ("ready" if enabled else "disabled"), now_ms(), module_id),
        )

    async def set_status(self, module_id: str, status: str, error: str | None = None) -> None:
        await self.db.execute(
            "UPDATE modules SET status=?, last_error=?, updated_at_ms=? WHERE id=?",
            (status, error, now_ms(), module_id),
        )

    async def set_restart_required(self, module_id: str, value: bool) -> None:
        await self.db.execute("UPDATE modules SET restart_required=? WHERE id=?", (1 if value else 0, module_id))

    async def record_start(self, module_id: str) -> None:
        ts = now_ms()
        await self.db.execute(
            "UPDATE modules SET last_started_at_ms=?, last_health_at_ms=?, status='starting' WHERE id=?",
            (ts, ts, module_id),
        )

    async def record_health(self, module_id: str) -> None:
        await self.db.execute("UPDATE modules SET last_health_at_ms=? WHERE id=?", (now_ms(), module_id))

    async def increment_restart(self, module_id: str) -> None:
        await self.db.execute(
            "UPDATE modules SET restart_count=restart_count+1, updated_at_ms=? WHERE id=?", (now_ms(), module_id)
        )

    async def delete(self, module_id: str) -> None:
        await self.db.execute("DELETE FROM modules WHERE id=?", (module_id,))

    async def get_config(self, module_id: str) -> dict[str, Any]:
        row = await self.db.fetchone("SELECT config_json FROM module_configs WHERE module_id=?", (module_id,))
        if row is None:
            return {}
        try:
            return json.loads(row["config_json"])
        except json.JSONDecodeError:
            return {}

    async def set_config(self, module_id: str, config: dict[str, Any]) -> None:
        await self.db.execute(
            """
            INSERT INTO module_configs(module_id, config_json, updated_at_ms) VALUES(?, ?, ?)
            ON CONFLICT(module_id) DO UPDATE SET config_json=excluded.config_json, updated_at_ms=excluded.updated_at_ms
            """,
            (module_id, json.dumps(config, ensure_ascii=False), now_ms()),
        )


class CapabilityStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get_definition(self, name: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM capabilities WHERE name=?", (name,)))

    async def get_provider(self, name: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM capability_providers WHERE capability_name=?", (name,)))

    async def insert_definition(self, data: dict[str, Any]) -> None:
        await self.db.execute(
            """
            INSERT INTO capabilities(
                name, input_schema_json, output_schema_json, schema_hash, side_effects,
                idempotent, description, defined_by_module_id, status, created_at_ms
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'no_provider', ?)
            """,
            (
                data["name"],
                data["input_schema_json"],
                data["output_schema_json"],
                data["schema_hash"],
                data["side_effects"],
                1 if data["idempotent"] else 0,
                data.get("description", ""),
                data.get("defined_by_module_id"),
                now_ms(),
            ),
        )

    async def bind(self, capability: str, module_id: str, timeout_ms: int | None) -> None:
        await self.db.execute(
            """
            INSERT INTO capability_providers(capability_name, module_id, bound_at_ms, provider_timeout_ms)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(capability_name) DO UPDATE SET
                module_id=excluded.module_id, bound_at_ms=excluded.bound_at_ms,
                provider_timeout_ms=excluded.provider_timeout_ms
            """,
            (capability, module_id, now_ms(), timeout_ms),
        )
        await self.db.execute("UPDATE capabilities SET status='active' WHERE name=?", (capability,))

    async def unbind_module(self, module_id: str) -> list[str]:
        rows = await self.db.fetchall("SELECT capability_name FROM capability_providers WHERE module_id=?", (module_id,))
        names = [row["capability_name"] for row in rows]
        for name in names:
            await self.db.execute("DELETE FROM capability_providers WHERE capability_name=?", (name,))
            await self.db.execute("UPDATE capabilities SET status='no_provider' WHERE name=?", (name,))
        return names

    async def list_with_providers(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT c.*, p.module_id AS provider_module, p.provider_timeout_ms, m.status AS provider_status,
                   m.enabled AS provider_enabled
            FROM capabilities c
            LEFT JOIN capability_providers p ON p.capability_name = c.name
            LEFT JOIN modules m ON m.id = p.module_id
            ORDER BY c.name
            """
        )
        return [dict(row) for row in rows]

    async def delete_definition(self, name: str) -> None:
        await self.db.execute("DELETE FROM capabilities WHERE name=?", (name,))


class RequirementStore:
    """Module -> required capability edges (manifest `requires`)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def set_for_module(self, module_id: str, capability_names: list[str]) -> None:
        async with self.db.transaction():
            await self.db.execute("DELETE FROM module_requirements WHERE module_id=?", (module_id,))
            for name in sorted(set(capability_names)):
                await self.db.execute(
                    "INSERT INTO module_requirements(module_id, capability_name) VALUES(?, ?)",
                    (module_id, name),
                )

    async def list_for_module(self, module_id: str) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT capability_name FROM module_requirements WHERE module_id=? ORDER BY capability_name",
            (module_id,),
        )
        return [row["capability_name"] for row in rows]

    async def list_required_by(self, capability_name: str) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT r.module_id, m.name, m.enabled, m.status
            FROM module_requirements r
            JOIN modules m ON m.id = r.module_id
            WHERE r.capability_name=?
            ORDER BY r.module_id
            """,
            (capability_name,),
        )
        return [dict(row) for row in rows]

    async def delete_for_module(self, module_id: str) -> None:
        await self.db.execute("DELETE FROM module_requirements WHERE module_id=?", (module_id,))


class SelectionStore:
    """Publication preferences, kept separately from active provider bindings."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def set(self, module_id: str, capability_name: str) -> None:
        await self.db.execute(
            """
            INSERT INTO module_capability_selections(module_id, capability_name, selected_at_ms)
            VALUES(?, ?, ?)
            ON CONFLICT(module_id, capability_name) DO UPDATE SET selected_at_ms=excluded.selected_at_ms
            """,
            (module_id, capability_name, now_ms()),
        )

    async def remove(self, module_id: str, capability_name: str) -> None:
        await self.db.execute(
            "DELETE FROM module_capability_selections WHERE module_id=? AND capability_name=?",
            (module_id, capability_name),
        )

    async def list_for_module(self, module_id: str) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT capability_name FROM module_capability_selections WHERE module_id=? ORDER BY capability_name",
            (module_id,),
        )
        return [row["capability_name"] for row in rows]

    async def exists(self, module_id: str, capability_name: str) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 FROM module_capability_selections WHERE module_id=? AND capability_name=?",
            (module_id, capability_name),
        )
        return row is not None

    async def delete_for_capability(self, capability_name: str) -> None:
        await self.db.execute(
            "DELETE FROM module_capability_selections WHERE capability_name=?", (capability_name,)
        )


class RuleStore:
    def __init__(self, db: Database) -> None:
        self.db = db
    async def get_current(self, rule_id: str) -> dict[str, Any] | None:
        return rowdict(
            await self.db.fetchone("SELECT * FROM rules WHERE id=? AND is_current=1 AND deleted_at_ms IS NULL", (rule_id,))
        )

    async def get_version(self, rule_id: str, version: int) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM rules WHERE id=? AND version=?", (rule_id, version)))

    async def list_current(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM rules WHERE is_current=1 AND deleted_at_ms IS NULL ORDER BY id"
        )
        return [dict(row) for row in rows]

    async def create_version(
        self,
        *,
        rule_id: str,
        yaml_source: str,
        parsed: dict[str, Any],
        name: str,
        description: str,
        enabled: bool,
        trigger_type: str,
        timezone: str,
        tags: list[str],
        created_by: str,
    ) -> dict[str, Any]:
        async with self.db.transaction():
            row = await self.db.fetchone("SELECT MAX(version) AS v FROM rules WHERE id=?", (rule_id,))
            version = int(row["v"] or 0) + 1
            await self.db.execute("UPDATE rules SET is_current=0 WHERE id=?", (rule_id,))
            await self.db.execute(
                """
                INSERT INTO rules(
                    id, version, is_current, name, description, enabled, yaml_source, parsed_json,
                    trigger_type, timezone, tags_json, created_at_ms, created_by
                ) VALUES(?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    version,
                    name,
                    description,
                    (1 if enabled else 0),
                    yaml_source,
                    json.dumps(parsed, ensure_ascii=False),
                    trigger_type,
                    timezone,
                    json.dumps(tags, ensure_ascii=False),
                    now_ms(),
                    created_by,
                ),
            )
        return await self.get_current(rule_id)  # type: ignore[return-value]

    async def set_enabled(self, rule_id: str, enabled: bool) -> None:
        await self.db.execute("UPDATE rules SET enabled=? WHERE id=? AND is_current=1", (1 if enabled else 0, rule_id))

    async def soft_delete(self, rule_id: str) -> None:
        await self.db.execute(
            "UPDATE rules SET deleted_at_ms=?, enabled=0 WHERE id=? AND is_current=1", (now_ms(), rule_id)
        )

    async def list_runs(self, rule_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM jobs WHERE rule_id=? ORDER BY created_at_ms DESC LIMIT ?", (rule_id, limit)
        )
        return [dict(row) for row in rows]


class JobStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(
        self,
        *,
        kind: str,
        status: str = "queued",
        trace_id: str,
        trigger: dict[str, Any] | None = None,
        rule_id: str | None = None,
        rule_version: int | None = None,
        capability: str | None = None,
        input_data: dict[str, Any] | None = None,
        owner_token_id: str | None = None,
        retry_of: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        job_id = f"job_{uuid.uuid4().hex}"
        await self.db.execute(
            """
            INSERT INTO jobs(
                id, kind, rule_id, rule_version, capability_name, status, trace_id, trigger_json,
                input_json, owner_token_id, retry_of, error_code, error_message, created_at_ms
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                kind,
                rule_id,
                rule_version,
                capability,
                status,
                trace_id,
                json.dumps(trigger or {}, ensure_ascii=False),
                json.dumps(input_data, ensure_ascii=False) if input_data is not None else None,
                owner_token_id,
                retry_of,
                error_code,
                error_message,
                now_ms(),
            ),
        )
        return await self.get(job_id)  # type: ignore[return-value]

    async def get(self, job_id: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,)))

    async def list(self, *, status: str | None = None, rule_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if rule_id:
            clauses.append("rule_id=?")
            params.append(rule_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await self.db.fetchall(f"SELECT * FROM jobs{where} ORDER BY created_at_ms DESC LIMIT ?", (*params, limit))
        return [dict(row) for row in rows]

    async def set_running(self, job_id: str) -> None:
        await self.db.execute(
            "UPDATE jobs SET status='running', started_at_ms=? WHERE id=?", (now_ms(), job_id)
        )

    async def finish(
        self,
        job_id: str,
        status: str,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> None:
        await self.db.execute(
            """
            UPDATE jobs SET status=?, finished_at_ms=?, error_code=?, error_message=?, result_summary_json=?
            WHERE id=?
            """,
            (
                status,
                now_ms(),
                error_code,
                error_message,
                json.dumps(result_summary, ensure_ascii=False) if result_summary is not None else None,
                job_id,
            ),
        )

    async def request_cancel(self, job_id: str) -> None:
        await self.db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))

    async def is_cancel_requested(self, job_id: str) -> bool:
        row = await self.db.fetchone("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,))
        return bool(row and row["cancel_requested"])

    async def count_running(self, rule_id: str) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM jobs WHERE rule_id=? AND status IN ('queued','running')", (rule_id,)
        )
        return int(row["n"] if row else 0)

    async def add_step(self, job_id: str, index: int, step_id: str, action_type: str, capability: str | None) -> None:
        await self.db.execute(
            """
            INSERT INTO job_steps(job_id, step_index, step_id, action_type, capability_name, status)
            VALUES(?, ?, ?, ?, ?, 'pending')
            """,
            (job_id, index, step_id, action_type, capability),
        )

    async def update_step(
        self,
        job_id: str,
        index: int,
        *,
        status: str | None = None,
        attempt: int | None = None,
        input_json: str | None = None,
        output_json: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        started: bool = False,
        finished: bool = False,
    ) -> None:
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if attempt is not None:
            sets.append("attempt=?")
            params.append(attempt)
        if input_json is not None:
            sets.append("input_json=?")
            params.append(input_json)
        if output_json is not None:
            sets.append("output_json=?")
            params.append(output_json)
        if error_code is not None:
            sets.append("error_code=?")
            params.append(error_code)
        if error_message is not None:
            sets.append("error_message=?")
            params.append(error_message)
        if started:
            sets.append("started_at_ms=?")
            params.append(now_ms())
        if finished:
            sets.append("finished_at_ms=?")
            params.append(now_ms())
        if not sets:
            return
        params.extend([job_id, index])
        await self.db.execute(f"UPDATE job_steps SET {', '.join(sets)} WHERE job_id=? AND step_index=?", params)
        if finished:
            await self.db.execute(
                """
                UPDATE job_steps
                SET duration_ms = COALESCE(finished_at_ms, 0) - COALESCE(started_at_ms, 0)
                WHERE job_id=? AND step_index=?
                """,
                (job_id, index),
            )

    async def get_steps(self, job_id: str) -> list[dict[str, Any]]:
        rows = await self.db.fetchall("SELECT * FROM job_steps WHERE job_id=? ORDER BY step_index", (job_id,))
        return [dict(row) for row in rows]

    async def list_logs(self, job_id: str, limit: int = 500) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM logs WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit)
        )
        return [dict(row) for row in reversed(rows)]


class EventStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def insert(self, data: dict[str, Any]) -> dict[str, Any]:
        await self.db.execute(
            """
            INSERT INTO events(id, source, type, occurred_at_ms, received_at_ms, payload_json,
                               payload_summary, trace_id, ingress_token_id, size_bytes)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["id"],
                data["source"],
                data["type"],
                data["occurred_at_ms"],
                data["received_at_ms"],
                data["payload_json"],
                data.get("payload_summary", ""),
                data.get("trace_id"),
                data.get("ingress_token_id"),
                data.get("size_bytes", 0),
            ),
        )
        row = await self.db.fetchone("SELECT * FROM events WHERE id=?", (data["id"],))
        return dict(row)  # type: ignore[arg-type]

    async def get(self, event_id: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM events WHERE id=?", (event_id,)))

    async def list(self, *, source: str | None = None, type_: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source:
            clauses.append("source=?")
            params.append(source)
        if type_:
            clauses.append("type=?")
            params.append(type_)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await self.db.fetchall(f"SELECT * FROM events{where} ORDER BY seq DESC LIMIT ?", (*params, limit))
        return [dict(row) for row in rows]


class ModuleStateStore:
    def __init__(self, db: Database, *, max_value_bytes: int = 1_048_576, max_keys: int = 10_000) -> None:
        self.db = db
        self.max_value_bytes = max_value_bytes
        self.max_keys = max_keys

    def _validate(self, namespace: str, key: str) -> None:
        if not STATE_NAMESPACE_RE.match(namespace) or not STATE_KEY_RE.match(key):
            raise StateInvalidKey(f"invalid state namespace/key: {namespace!r}/{key!r}")

    async def set(
        self, module_id: str, namespace: str, key: str, value: Any, *, ttl_seconds: int | None = None
    ) -> int:
        self._validate(namespace, key)
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        size = len(payload.encode("utf-8"))
        if size > self.max_value_bytes:
            raise StateQuotaExceeded("state value exceeds max size")
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM module_state WHERE module_id=?", (module_id,)
        )
        count = int(row["n"] if row else 0)
        existing = await self.db.fetchone(
            "SELECT 1 FROM module_state WHERE module_id=? AND namespace=? AND key=?",
            (module_id, namespace, key),
        )
        if existing is None and count >= self.max_keys:
            raise StateQuotaExceeded("module state key quota exceeded")
        expires = now_ms() + ttl_seconds * 1000 if ttl_seconds else None
        await self.db.execute(
            """
            INSERT INTO module_state(module_id, namespace, key, value_json, value_bytes, version, updated_at_ms, expires_at_ms)
            VALUES(?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(module_id, namespace, key) DO UPDATE SET
                value_json=excluded.value_json, value_bytes=excluded.value_bytes,
                version=module_state.version+1, updated_at_ms=excluded.updated_at_ms,
                expires_at_ms=excluded.expires_at_ms
            """,
            (module_id, namespace, key, payload, size, now_ms(), expires),
        )
        version = await self.db.scalar(
            "SELECT version FROM module_state WHERE module_id=? AND namespace=? AND key=?",
            (module_id, namespace, key),
        )
        return int(version or 1)

    async def get(self, module_id: str, namespace: str, key: str) -> dict[str, Any]:
        self._validate(namespace, key)
        row = await self.db.fetchone(
            "SELECT * FROM module_state WHERE module_id=? AND namespace=? AND key=?",
            (module_id, namespace, key),
        )
        if row is None or (row["expires_at_ms"] is not None and row["expires_at_ms"] <= now_ms()):
            return {"found": False, "value": None, "version": 0, "updated_at_ms": None}
        return {
            "found": True,
            "value": json.loads(row["value_json"]),
            "version": row["version"],
            "updated_at_ms": row["updated_at_ms"],
        }

    async def delete(self, module_id: str, namespace: str, key: str) -> bool:
        self._validate(namespace, key)
        cursor = await self.db.execute(
            "DELETE FROM module_state WHERE module_id=? AND namespace=? AND key=?", (module_id, namespace, key)
        )
        return bool(cursor.rowcount)

    async def list(
        self, module_id: str | None = None, namespace: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if module_id:
            clauses.append("module_id=?")
            params.append(module_id)
        if namespace:
            clauses.append("namespace=?")
            params.append(namespace)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await self.db.fetchall(
            f"SELECT module_id, namespace, key, value_bytes, version, updated_at_ms, expires_at_ms "
            f"FROM module_state{where} ORDER BY module_id, namespace, key LIMIT ?",
            (*params, limit),
        )
        return [dict(row) for row in rows]

    async def cleanup_expired(self) -> int:
        cursor = await self.db.execute(
            "DELETE FROM module_state WHERE expires_at_ms IS NOT NULL AND expires_at_ms <= ?", (now_ms(),)
        )
        return int(cursor.rowcount or 0)


class RuleStateStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def _validate(self, key: str) -> None:
        if not RULE_STATE_KEY_RE.match(key):
            raise StateInvalidKey(f"invalid rule state key: {key!r}")

    async def set(self, rule_id: str, key: str, value: Any) -> int:
        self._validate(key)
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > 65_536:
            raise StateQuotaExceeded("rule state value exceeds 64 KiB")
        await self.db.execute(
            """
            INSERT INTO rule_state(rule_id, key, value_json, value_bytes, version, updated_at_ms)
            VALUES(?, ?, ?, ?, 1, ?)
            ON CONFLICT(rule_id, key) DO UPDATE SET
                value_json=excluded.value_json, value_bytes=excluded.value_bytes,
                version=rule_state.version+1, updated_at_ms=excluded.updated_at_ms
            """,
            (rule_id, key, payload, len(payload.encode("utf-8")), now_ms()),
        )
        version = await self.db.scalar("SELECT version FROM rule_state WHERE rule_id=? AND key=?", (rule_id, key))
        return int(version or 1)

    async def get(self, rule_id: str, key: str) -> dict[str, Any]:
        self._validate(key)
        row = await self.db.fetchone("SELECT * FROM rule_state WHERE rule_id=? AND key=?", (rule_id, key))
        if row is None:
            return {"found": False, "value": None, "version": 0, "updated_at_ms": None}
        return {
            "found": True,
            "value": json.loads(row["value_json"]),
            "version": row["version"],
            "updated_at_ms": row["updated_at_ms"],
        }

    async def delete(self, rule_id: str, key: str) -> None:
        self._validate(key)
        await self.db.execute("DELETE FROM rule_state WHERE rule_id=? AND key=?", (rule_id, key))


class TokenStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def create(
        self, *, name: str, token_prefix: str, token_hash: str, scopes: list[str]
    ) -> dict[str, Any]:
        token_id = f"tok_{uuid.uuid4().hex}"
        await self.db.execute(
            """
            INSERT INTO tokens(id, name, token_prefix, token_hash, scopes_json, created_at_ms)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (token_id, name, token_prefix, token_hash, json.dumps(scopes, ensure_ascii=False), now_ms()),
        )
        return await self.get(token_id)  # type: ignore[return-value]

    async def get(self, token_id: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM tokens WHERE id=?", (token_id,)))

    async def get_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        return rowdict(await self.db.fetchone("SELECT * FROM tokens WHERE token_hash=?", (token_hash,)))

    async def list(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall("SELECT * FROM tokens ORDER BY created_at_ms DESC")
        return [dict(row) for row in rows]

    async def touch(self, token_id: str) -> None:
        await self.db.execute("UPDATE tokens SET last_used_at_ms=? WHERE id=?", (now_ms(), token_id))

    async def revoke(self, token_id: str) -> None:
        await self.db.execute("UPDATE tokens SET revoked_at_ms=? WHERE id=?", (now_ms(), token_id))
