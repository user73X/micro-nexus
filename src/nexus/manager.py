from __future__ import annotations

import logging
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

from .config import Settings
from .db import Database
from .errors import ConfigInvalid, ManifestInvalid, NotFound, ProviderUnavailable
from .events import EventService
from .manifest import LoadedManifest, load_manifest, scan_module_root
from .registry import CapabilityRegistry
from .runtime import ModuleRuntime
from .store import ModuleStore

logger = logging.getLogger("nexus.manager")


class ModuleManager:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        modules: ModuleStore,
        registry: CapabilityRegistry,
        runtime: ModuleRuntime,
        events: EventService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.modules = modules
        self.registry = registry
        self.runtime = runtime
        self.events = events
        self.loaded: dict[str, LoadedManifest] = {}

    async def scan(self) -> dict[str, Any]:
        found: dict[str, LoadedManifest] = {}
        errors: list[dict[str, str]] = []
        for path in scan_module_root(self.settings.modules_dir):
            try:
                loaded = load_manifest(path)
            except ManifestInvalid as exc:
                errors.append({"path": str(path), "error": exc.message})
                await self.db.write_log("ERROR", "nexus.manager", f"manifest invalid at {path}: {exc.message}")
                continue
            except Exception as exc:
                errors.append({"path": str(path), "error": str(exc)})
                continue
            if loaded.manifest.id in found:
                errors.append(
                    {
                        "path": str(path),
                        "error": f"duplicate module id {loaded.manifest.id} (also at {found[loaded.manifest.id].path})",
                    }
                )
                continue
            found[loaded.manifest.id] = loaded

        existing = {row["id"]: row for row in await self.modules.list()}
        discovered: list[str] = []
        for module_id, loaded in found.items():
            row = existing.get(module_id)
            if row is None:
                await self.modules.upsert(loaded)
                discovered.append(module_id)
            else:
                manifest_changed = row["manifest_hash"] != loaded.manifest_hash
                await self.modules.upsert(loaded)
                if manifest_changed and row["enabled"]:
                    await self.modules.set_restart_required(module_id, True)
                    await self.disable(module_id)
                    await self.modules.set_restart_required(module_id, True)
                    await self.db.write_log(
                        "WARNING",
                        "nexus.manager",
                        f"manifest changed for enabled module {module_id}; module was disabled and must be enabled again",
                    )
            self.loaded[module_id] = loaded
            self.runtime.register(loaded)

        for module_id, row in existing.items():
            if module_id not in found:
                if row["status"] != "missing":
                    await self.modules.set_status(module_id, "missing", "module directory or manifest not found")
                if row["enabled"]:
                    await self.modules.set_enabled(module_id, False, status="missing")

        return {
            "discovered": discovered,
            "found": sorted(found),
            "errors": errors,
        }

    async def initialize(self) -> None:
        await self.scan()
        for row in await self.modules.list():
            if not row["enabled"]:
                continue
            module_id = row["id"]
            loaded = self.loaded.get(module_id)
            if loaded is None:
                await self.modules.set_enabled(module_id, False, status="missing")
                continue
            try:
                await self.registry.register_module(loaded)
                if loaded.manifest.runtime.lifecycle == "resident":
                    await self.runtime.ensure_started(module_id)
                else:
                    await self.modules.set_enabled(module_id, True, status="ready")
            except Exception as exc:
                logger.exception("failed to restore enabled module %s", module_id)
                await self.modules.set_status(module_id, "failed", str(exc))

    async def _load(self, module_id: str) -> LoadedManifest:
        if module_id in self.loaded:
            return self.loaded[module_id]
        for path in scan_module_root(self.settings.modules_dir):
            try:
                loaded = load_manifest(path)
            except Exception:
                continue
            if loaded.manifest.id == module_id:
                self.loaded[module_id] = loaded
                self.runtime.register(loaded)
                return loaded
        raise NotFound(f"module not found: {module_id}")

    async def list_modules(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in await self.modules.list():
            item = dict(row)
            item["enabled"] = bool(item["enabled"])
            item["restart_required"] = bool(item["restart_required"])
            runtime_status = await self.runtime.module_status(row["id"])
            item["runtime"] = runtime_status
            caps = []
            for cap in await self.registry.list_capabilities(include_provider=True):
                if cap.get("provider_module") == row["id"]:
                    caps.append(cap["name"])
            item["capabilities"] = caps
            result.append(item)
        return result

    async def get_module(self, module_id: str) -> dict[str, Any]:
        for item in await self.list_modules():
            if item["id"] == module_id:
                return item
        raise NotFound(f"module not found: {module_id}")

    async def enable(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        if row["enabled"]:
            return await self.get_module(module_id)
        loaded = await self._load(module_id)
        await self.registry.register_module(loaded)
        await self.modules.set_enabled(module_id, True, status="starting" if loaded.manifest.runtime.lifecycle == "resident" else "ready")
        await self.modules.set_restart_required(module_id, False)
        await self.events.system_event(
            "module.enabled",
            {"module_id": module_id, "lifecycle": loaded.manifest.runtime.lifecycle},
        )
        for cap in loaded.capabilities:
            await self.events.system_event(
                "capability.bound",
                {"capability": cap.decl.name, "module_id": module_id},
            )
        if loaded.manifest.runtime.lifecycle == "resident":
            try:
                await self.runtime.ensure_started(module_id)
            except Exception as exc:
                await self.registry.unbind_module(module_id)
                await self.modules.set_enabled(module_id, False, status="failed")
                await self.modules.set_status(module_id, "failed", str(exc))
                raise ProviderUnavailable(f"resident module failed to start: {exc}") from exc
        return await self.get_module(module_id)

    async def disable(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        await self.registry.unbind_module(module_id)
        await self.runtime.stop(module_id)
        await self.modules.set_enabled(module_id, False, status="disabled")
        await self.events.system_event(
            "capability.unbound",
            {"module_id": module_id, "reason": "disabled"},
        )
        await self.events.system_event("module.disabled", {"module_id": module_id})
        return await self.get_module(module_id)

    async def set_config(self, module_id: str, config: dict[str, Any]) -> None:
        loaded = await self._load(module_id)
        if loaded.config_schema is not None:
            try:
                Draft202012Validator(loaded.config_schema).validate(config)
            except JsonSchemaValidationError as exc:
                raise ConfigInvalid(f"config does not match schema: {exc.message}") from exc
        await self.modules.set_config(module_id, config)
        row = await self.modules.get(module_id)
        if row and row["enabled"]:
            await self.modules.set_restart_required(module_id, True)
        await self.db.audit("admin", "admin", "module.config", module_id, details={"keys": sorted(config)})

    async def get_config(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        return await self.modules.get_config(module_id)

    async def restart(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        if not row["enabled"]:
            return await self.enable(module_id)
        await self.disable(module_id)
        return await self.enable(module_id)
