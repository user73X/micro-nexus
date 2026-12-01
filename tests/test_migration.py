from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from nexus.config import Settings
from nexus.db import Database

ROOT = Path(__file__).resolve().parents[1]


def test_v2_migration_backfills_publication_selection(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", modules_dir=tmp_path / "modules")
    settings.ensure_dirs()
    db_path = settings.database_path
    schema = (ROOT / "src" / "nexus" / "migrations" / "0001_init.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(db_path)
    conn.executescript(schema)
    conn.execute(
        """
        INSERT INTO modules(
            id, name, version, manifest_version, protocol, manifest_hash, manifest_json,
            lifecycle, runtime_type, status, enabled, restart_required, restart_count,
            created_at_ms, updated_at_ms
        ) VALUES('legacy', 'Legacy', '1.0.0', 1, 1, 'x', '{}', 'on_demand', 'exec',
                 'ready', 1, 0, 0, 1, 1)
        """
    )
    conn.execute(
        """
        INSERT INTO capabilities(
            name, input_schema_json, output_schema_json, schema_hash, side_effects,
            idempotent, description, defined_by_module_id, status, created_at_ms
        ) VALUES('legacy.cap', '{}', '{}', 'x', 'read', 1, '', 'legacy', 'active', 1)
        """
    )
    conn.execute(
        "INSERT INTO capability_providers(capability_name, module_id, bound_at_ms, provider_timeout_ms) "
        "VALUES('legacy.cap', 'legacy', 123, 1000)"
    )
    conn.commit()
    conn.close()

    async def migrate() -> None:
        db = Database(settings)
        await db.connect()
        try:
            version = await db.scalar("PRAGMA user_version")
            selected = await db.fetchone(
                "SELECT * FROM module_capability_selections WHERE module_id='legacy' AND capability_name='legacy.cap'"
            )
            provider = await db.fetchone(
                "SELECT * FROM capability_providers WHERE capability_name='legacy.cap'"
            )
            assert version == 2
            assert selected is not None
            assert provider is not None
        finally:
            await db.close()

    asyncio.run(migrate())
