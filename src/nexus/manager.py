from __future__ import annotations

import json
import logging
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

from .config import Settings
from .db import Database
from .errors import ConfigInvalid, Conflict, ManifestInvalid, ModuleMissing, NotFound, ProviderUnavailable
from .events import EventService
from .manifest import LoadedManifest, load_manifest, scan_module_root
from .registry import CapabilityRegistry
from .runtime import ModuleRuntime
from .store import ModuleStore, RequirementStore, SelectionStore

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
        requirements: RequirementStore,
        selections: SelectionStore,
    ) -> None:
        self.settings = settings
        self.db = db
        self.modules = modules
        self.registry = registry
        self.runtime = runtime
        self.events = events
        self.requirements = requirements
        self.selections = selections
        self.loaded: dict[str, LoadedManifest] = {}

    async def scan(self, *, prune_missing: bool = False) -> dict[str, Any]:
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
            await self.requirements.set_for_module(module_id, loaded.manifest.requires)
            self.loaded[module_id] = loaded
            self.runtime.register(loaded)

        missing = [module_id for module_id in existing if module_id not in found]
        pruned: list[str] = []
        for module_id in missing:
            row = existing[module_id]
            if prune_missing and not errors:
                await self._purge_module(module_id, row, reason="missing at startup")
                pruned.append(module_id)
                continue
            await self._mark_missing(module_id, row)

        return {
            "discovered": discovered,
            "found": sorted(found),
            "missing": missing,
            "pruned": pruned,
            "errors": errors,
        }

    async def _mark_missing(self, module_id: str, row: dict[str, Any]) -> None:
        await self.registry.unbind_module(module_id)
        await self.runtime.stop(module_id)
        await self.requirements.set_for_module(module_id, [])
        self.loaded.pop(module_id, None)
        self.runtime.unregister(module_id)
        if row["status"] != "missing":
            await self.modules.set_status(module_id, "missing", "module directory or manifest not found")
        if row["enabled"]:
            await self.modules.set_enabled(module_id, False, status="missing")

    async def _purge_module(self, module_id: str, row: dict[str, Any], *, reason: str) -> None:
        """Remove a missing module and its private persistence.

        Capability definitions are intentionally kept as no_provider contracts;
        they can be deleted explicitly through the capability lifecycle.
        """
        await self.registry.unbind_module(module_id)
        await self.runtime.stop(module_id)
        await self.requirements.set_for_module(module_id, [])
        await self.db.execute("DELETE FROM module_state WHERE module_id=?", (module_id,))
        await self.modules.delete(module_id)
        self.loaded.pop(module_id, None)
        self.runtime.unregister(module_id)
        await self.db.write_log(
            "WARNING",
            "nexus.manager",
            f"removed missing module {module_id} ({reason}); config/secrets/state were deleted",
        )
        await self.db.audit(
            "system",
            "nexus.manager",
            "module.prune",
            module_id,
            details={"reason": reason, "previous_status": row["status"]},
        )

    async def forget(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        if row["status"] != "missing":
            raise Conflict(f"only missing modules can be removed: {module_id}")
        await self._purge_module(module_id, row, reason="removed by admin")
        return {"removed": True, "module_id": module_id}

    async def initialize(self) -> None:
        await self.scan(prune_missing=True)
        for row in await self.modules.list():
            if not row["enabled"]:
                continue
            module_id = row["id"]
            loaded = self.loaded.get(module_id)
            if loaded is None:
                await self.registry.unbind_module(module_id)
                await self.modules.set_enabled(module_id, False, status="missing")
                continue
            if loaded.manifest.runtime.lifecycle == "resident":
                try:
                    await self.runtime.ensure_started(module_id)
                except Exception as exc:
                    logger.exception("failed to restore enabled module %s", module_id)
                    await self.registry.unbind_module(module_id)
                    await self.modules.set_enabled(module_id, False, status="failed")
                    await self.modules.set_status(module_id, "failed", str(exc))
                    continue
            else:
                await self.modules.set_status(module_id, "ready", None)
            await self._refresh_status(module_id)

    async def _load(self, module_id: str) -> LoadedManifest:
        cached = self.loaded.get(module_id)
        if cached is not None:
            if cached.module_dir.exists() and (cached.module_dir / "module.yaml").exists():
                return cached
            self.loaded.pop(module_id, None)
            self.runtime.unregister(module_id)
        for path in scan_module_root(self.settings.modules_dir):
            try:
                loaded = load_manifest(path)
            except Exception:
                continue
            if loaded.manifest.id == module_id:
                self.loaded[module_id] = loaded
                self.runtime.register(loaded)
                await self.requirements.set_for_module(module_id, loaded.manifest.requires)
                return loaded
        raise NotFound(f"module not found: {module_id}")

    def _raw_manifest(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            raw = json.loads(row.get("manifest_json") or "{}")
            return raw if isinstance(raw, dict) else {}
        except json.JSONDecodeError:
            return {}

    async def _requirements_view(self, module_id: str) -> list[dict[str, Any]]:
        names = await self.requirements.list_for_module(module_id)
        result: list[dict[str, Any]] = []
        for name in names:
            try:
                capability = await self.registry.get_capability(name, include_provider=True)
                status = capability["status"]
                provider = capability.get("provider_module")
                satisfied = status not in {"no_provider"}
            except Exception as exc:
                status = "not_registered"
                provider = None
                satisfied = False
                if getattr(exc, "code", None) not in {"capability_not_found"}:
                    logger.debug("requirement status failed for %s: %s", name, exc)
            result.append(
                {
                    "name": name,
                    "status": status,
                    "provider_module": provider,
                    "satisfied": satisfied,
                }
            )
        return result

    async def _declared_view(self, module_id: str, row: dict[str, Any]) -> list[dict[str, Any]]:
        raw = self._raw_manifest(row)
        provides = raw.get("provides") or []
        result: list[dict[str, Any]] = []
        for item in provides:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str):
                continue
            try:
                definition = await self.registry.get_capability(name, include_provider=True)
                definition_exists = True
                provider = definition.get("provider_module")
                if provider == module_id:
                    status = "published"
                elif provider:
                    status = "other_provider"
                else:
                    status = "unpublished"
            except Exception:
                definition_exists = False
                provider = None
                status = "not_registered"
            result.append(
                {
                    "name": name,
                    "description": item.get("description", ""),
                    "side_effects": item.get("side_effects", ""),
                    "idempotent": bool(item.get("idempotent", False)),
                    "definition_exists": definition_exists,
                    "provider_module": provider,
                    "published": provider == module_id,
                    "selected": await self.selections.exists(module_id, name),
                    "status": status,
                }
            )
        return sorted(result, key=lambda item: item["name"])

    async def _view(self, row: dict[str, Any]) -> dict[str, Any]:
        module_id = row["id"]
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        item["restart_required"] = bool(item["restart_required"])
        item["runtime"] = await self.runtime.module_status(module_id)
        declared = await self._declared_view(module_id, row)
        requirements = await self._requirements_view(module_id)
        published = [cap["name"] for cap in declared if cap["published"]]
        missing = [req["name"] for req in requirements if not req["satisfied"]]
        item["declared_capabilities"] = declared
        item["published_capabilities"] = published
        item["capabilities"] = published
        item["requirements"] = requirements
        item["missing_requirements"] = missing
        item["requirements_satisfied"] = not missing
        return item

    async def list_modules(self) -> list[dict[str, Any]]:
        return [await self._view(row) for row in await self.modules.list()]

    async def get_module(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        return await self._view(row)

    async def _refresh_status(self, module_id: str) -> None:
        row = await self.modules.get(module_id)
        if row is None or not row["enabled"] or row["status"] in {"failed", "starting", "missing", "disabled"}:
            return
        missing = [req["name"] for req in await self._requirements_view(module_id) if not req["satisfied"]]
        if missing:
            await self.modules.set_status(
                module_id, "degraded", "missing required capabilities: " + ", ".join(missing)
            )
        elif row["status"] in {"ready", "degraded", "stopped"}:
            await self.modules.set_status(module_id, "ready", None)

    async def _refresh_dependents(self, capability_name: str | None = None) -> None:
        if capability_name is not None:
            rows = await self.requirements.list_required_by(capability_name)
            module_ids = [row["module_id"] for row in rows if row["enabled"]]
        else:
            module_ids = [row["id"] for row in await self.modules.list() if row["enabled"]]
        for module_id in set(module_ids):
            await self._refresh_status(module_id)

    @staticmethod
    def _reject_missing(row: dict[str, Any], module_id: str) -> None:
        if row["status"] == "missing":
            raise ModuleMissing(
                f"module directory is missing: {module_id}; restart the hub to prune it or remove it explicitly",
                details={"module_id": module_id},
            )

    async def enable(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        self._reject_missing(row, module_id)
        if row["enabled"]:
            return await self.get_module(module_id)
        loaded = await self._load(module_id)
        await self.requirements.set_for_module(module_id, loaded.manifest.requires)
        lifecycle = loaded.manifest.runtime.lifecycle
        await self.modules.set_enabled(module_id, True, status="starting" if lifecycle == "resident" else "ready")
        await self.modules.set_restart_required(module_id, False)
        await self.events.system_event("module.enabled", {"module_id": module_id, "lifecycle": lifecycle})
        if lifecycle == "resident":
            try:
                await self.runtime.ensure_started(module_id)
            except Exception as exc:
                await self.registry.unbind_module(module_id)
                await self.modules.set_enabled(module_id, False, status="failed")
                await self.modules.set_status(module_id, "failed", str(exc))
                raise ProviderUnavailable(f"resident module failed to start: {exc}") from exc
        await self._refresh_status(module_id)
        return await self.get_module(module_id)

    async def disable(self, module_id: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        if row["status"] == "missing":
            return await self.get_module(module_id)
        names = await self.registry.unbind_module(module_id)
        await self.runtime.stop(module_id)
        await self.modules.set_enabled(module_id, False, status="disabled")
        for capability_name in names:
            await self.events.system_event(
                "capability.unbound",
                {"module_id": module_id, "capability": capability_name, "reason": "disabled"},
            )
        await self.events.system_event("module.disabled", {"module_id": module_id})
        for capability_name in names:
            await self._refresh_dependents(capability_name)
        return await self.get_module(module_id)

    async def publish(self, module_id: str, capability_name: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        self._reject_missing(row, module_id)
        if not row["enabled"]:
            raise Conflict(f"module is not enabled: {module_id}")
        loaded = await self._load(module_id)
        capability = await self.registry.publish_capability(loaded, capability_name)
        await self.selections.set(module_id, capability_name)
        await self.events.system_event(
            "capability.published", {"module_id": module_id, "capability": capability_name}
        )
        await self._refresh_status(module_id)
        await self._refresh_dependents(capability_name)
        await self.db.audit("admin", "admin", "capability.publish", capability_name, details={"module_id": module_id})
        return capability

    async def unpublish(self, module_id: str, capability_name: str) -> dict[str, Any]:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        removed = await self.registry.unpublish_capability(module_id, capability_name)
        await self.selections.remove(module_id, capability_name)
        await self.events.system_event(
            "capability.unpublished",
            {"module_id": module_id, "capability": capability_name},
        )
        await self._refresh_dependents(capability_name)
        await self.db.audit("admin", "admin", "capability.unpublish", capability_name, details={"module_id": module_id})
        return {"unpublished": bool(removed), "module_id": module_id, "capability": capability_name}

    async def set_config(self, module_id: str, config: dict[str, Any]) -> None:
        row = await self.modules.get(module_id)
        if row is None:
            raise NotFound(f"module not found: {module_id}")
        self._reject_missing(row, module_id)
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
        self._reject_missing(row, module_id)
        if not row["enabled"]:
            return await self.enable(module_id)
        loaded = await self._load(module_id)
        await self.runtime.stop(module_id)
        if loaded.manifest.runtime.lifecycle == "resident":
            try:
                await self.runtime.ensure_started(module_id)
            except Exception as exc:
                await self.modules.set_status(module_id, "failed", str(exc))
                raise ProviderUnavailable(f"resident module failed to restart: {exc}") from exc
        await self._refresh_status(module_id)
        return await self.get_module(module_id)
