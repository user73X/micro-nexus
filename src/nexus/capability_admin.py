from __future__ import annotations

import json
from typing import Any

from .db import Database
from .errors import CapabilityHasProvider, CapabilityInUse, CapabilityNotFound
from .events import EventService
from .registry import CapabilityRegistry
from .store import CapabilityStore, ModuleStore, RequirementStore, SelectionStore


class CapabilityAdmin:
    """Capability dependency inspection and hard deletion.

    Deletion is intentionally stricter than unpublishing:
    - a provider binding always blocks deletion;
    - an enabled module with a hard `requires` edge blocks deletion;
    - an enabled rule referencing the capability blocks deletion;
    - disabled modules/rules and token scopes are warnings only.
    """

    def __init__(
        self,
        db: Database,
        registry: CapabilityRegistry,
        capabilities: CapabilityStore,
        modules: ModuleStore,
        requirements: RequirementStore,
        selections: SelectionStore,
        events: EventService,
    ) -> None:
        self.db = db
        self.registry = registry
        self.capabilities = capabilities
        self.modules = modules
        self.requirements = requirements
        self.selections = selections
        self.events = events

    async def dependents(self, capability_name: str) -> dict[str, Any]:
        definition = await self.capabilities.get_definition(capability_name)
        if definition is None:
            raise CapabilityNotFound(f"capability not found: {capability_name}", details={"capability": capability_name})
        provider = await self.capabilities.get_provider(capability_name)
        required_by = await self.requirements.list_required_by(capability_name)
        enabled_required = [
            item for item in required_by if item["enabled"] and item["status"] != "missing"
        ]
        disabled_required = [item for item in required_by if not item["enabled"] or item["status"] == "missing"]
        rules = await self._referencing_rules(capability_name)
        enabled_rules = [item for item in rules if item["enabled"]]
        disabled_rules = [item for item in rules if not item["enabled"]]
        tokens = await self._token_scopes(capability_name)
        blockers: list[dict[str, Any]] = []
        if provider is not None:
            blockers.append({"kind": "provider", "module_id": provider["module_id"]})
        for item in enabled_required:
            blockers.append({"kind": "module_requires", "module_id": item["module_id"]})
        for item in enabled_rules:
            blockers.append({"kind": "enabled_rule", "rule_id": item["id"]})
        return {
            "capability": capability_name,
            "provider_module": provider["module_id"] if provider else None,
            "required_by": required_by,
            "enabled_required_by": enabled_required,
            "disabled_required_by": disabled_required,
            "rules": rules,
            "enabled_rules": enabled_rules,
            "disabled_rules": disabled_rules,
            "tokens": tokens,
            "can_delete": not blockers,
            "blockers": blockers,
        }

    async def delete(self, capability_name: str, *, actor: str = "admin") -> dict[str, Any]:
        definition = await self.capabilities.get_definition(capability_name)
        if definition is None:
            raise CapabilityNotFound(f"capability not found: {capability_name}", details={"capability": capability_name})
        provider = await self.capabilities.get_provider(capability_name)
        if provider is not None:
            raise CapabilityHasProvider(
                f"capability still has a provider: {provider['module_id']}",
                details={"capability": capability_name, "provider_module": provider["module_id"]},
            )
        dependents = await self.dependents(capability_name)
        if not dependents["can_delete"]:
            raise CapabilityInUse(
                f"capability is still in use: {capability_name}",
                details={"capability": capability_name, "blockers": dependents["blockers"]},
            )
        async with self.db.transaction():
            # Re-check inside the transaction to avoid a publish/require race.
            if await self.capabilities.get_provider(capability_name) is not None:
                raise CapabilityHasProvider(
                    f"capability still has a provider: {capability_name}",
                    details={"capability": capability_name},
                )
            enabled_required = await self.db.fetchall(
                """
                SELECT r.module_id FROM module_requirements r
                JOIN modules m ON m.id = r.module_id
                WHERE r.capability_name=? AND m.enabled=1 AND m.status != 'missing'
                """,
                (capability_name,),
            )
            if enabled_required:
                raise CapabilityInUse(
                    "capability is still required by enabled modules",
                    details={
                        "capability": capability_name,
                        "modules": [row["module_id"] for row in enabled_required],
                    },
                )
            enabled_rules = [item for item in await self._referencing_rules(capability_name) if item["enabled"]]
            if enabled_rules:
                raise CapabilityInUse(
                    "capability is still used by enabled rules",
                    details={"capability": capability_name, "rules": [item["id"] for item in enabled_rules]},
                )
            await self.selections.delete_for_capability(capability_name)
            await self.capabilities.delete_definition(capability_name)
            await self.db.audit(
                "admin",
                actor,
                "capability.delete",
                capability_name,
                details={
                    "warnings": {
                        "disabled_modules": dependents["disabled_required_by"],
                        "disabled_rules": dependents["disabled_rules"],
                        "tokens": dependents["tokens"],
                    }
                },
            )
        await self.events.emit(
            source="system",
            type_="capability.deleted",
            payload={"capability": capability_name, "previous_provider": dependents["provider_module"]},
        )
        return {"deleted": True, "capability": capability_name, "warnings": {
            "disabled_modules": dependents["disabled_required_by"],
            "disabled_rules": dependents["disabled_rules"],
            "tokens": dependents["tokens"],
        }}

    async def _referencing_rules(self, capability_name: str) -> list[dict[str, Any]]:
        from .rules import CallAction, RuleModel

        rows = await self.db.fetchall(
            "SELECT id, name, enabled, parsed_json FROM rules WHERE is_current=1 AND deleted_at_ms IS NULL"
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                model = RuleModel.model_validate(json.loads(row["parsed_json"]))
            except Exception:
                continue
            refs = [action.capability for action in model.actions if isinstance(action, CallAction)]
            if capability_name in refs:
                result.append(
                    {"id": row["id"], "name": row["name"], "enabled": bool(row["enabled"])}
                )
        return result

    async def _token_scopes(self, capability_name: str) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT id, name, scopes_json FROM tokens WHERE revoked_at_ms IS NULL"
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                scopes = json.loads(row["scopes_json"])
            except Exception:
                continue
            if (
                f"capability:call:{capability_name}" in scopes
                or "capability:call:*" in scopes
            ):
                result.append({"id": row["id"], "name": row["name"]})
        return result
