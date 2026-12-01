from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

from .config import Settings
from .db import Database, now_ms
from .errors import (
    CallTimeout,
    Cancelled,
    CapabilityConflict,
    CapabilityNotFound,
    CycleDetected,
    DepthExceeded,
    InvalidInput,
    InvalidOutput,
    NexusError,
    NoProvider,
    ProviderError,
    ProviderUnavailable,
    SchemaMismatch,
    UndeclaredDependency,
)
from .manifest import LoadedManifest
from .store import CapabilityStore, ModuleStore, RequirementStore


@dataclass(frozen=True)
class Caller:
    type: str  # module | client | rule | admin | system
    id: str
    trace_id: str | None = None


@dataclass
class CallContext:
    trace_id: str
    depth: int = 0
    chain: tuple[tuple[str, str], ...] = field(default_factory=tuple)


class CapabilityRegistry:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        modules: ModuleStore,
        capabilities: CapabilityStore,
    ) -> None:
        self.settings = settings
        self.db = db
        self.modules = modules
        self.capabilities = capabilities
        self.requirements: RequirementStore | None = None
        self.runtime: Any = None
        self._validators: dict[tuple[str, str], Draft202012Validator] = {}

    def _validator(self, name: str, kind: str, schema: dict[str, Any]) -> Draft202012Validator:
        key = (name, kind)
        if key not in self._validators:
            self._validators[key] = Draft202012Validator(schema)
        return self._validators[key]

    def validate_input(self, name: str, schema: dict[str, Any], value: Any) -> None:
        try:
            self._validator(name, "input", schema).validate(value)
        except JsonSchemaValidationError as exc:
            raise InvalidInput(f"input does not match schema: {exc.message}", details={"path": list(exc.path)}) from exc

    def validate_output(self, name: str, schema: dict[str, Any], value: Any) -> None:
        try:
            self._validator(name, "output", schema).validate(value)
        except JsonSchemaValidationError as exc:
            raise InvalidOutput(f"provider output does not match schema: {exc.message}", details={"path": list(exc.path)}) from exc

    async def unbind_module(self, module_id: str) -> list[str]:
        names = await self.capabilities.unbind_module(module_id)
        for name in names:
            self._validators.pop((name, "input"), None)
            self._validators.pop((name, "output"), None)
        return names

    async def publish_capability(self, loaded: LoadedManifest, capability_name: str) -> dict[str, Any]:
        """Publish one declared capability from an enabled module.

        Creates the capability definition if needed, binds this module as the
        sole provider, and returns the capability view. Publishing the same
        capability from the same module is idempotent.
        """
        module_id = loaded.manifest.id
        module = await self.modules.get(module_id)
        if module is None:
            raise CapabilityNotFound(f"module not found: {module_id}")
        if not module["enabled"]:
            raise ProviderUnavailable(f"module is not enabled: {module_id}")
        cap = next((item for item in loaded.capabilities if item.decl.name == capability_name), None)
        if cap is None:
            raise CapabilityNotFound(
                f"module {module_id} does not declare capability {capability_name}",
                details={"module_id": module_id, "capability": capability_name},
            )
        async with self.db.transaction():
            existing = await self.capabilities.get_definition(capability_name)
            if existing is None:
                await self.capabilities.insert_definition(
                    {
                        "name": cap.decl.name,
                        "input_schema_json": json.dumps(cap.input_schema, ensure_ascii=False, sort_keys=True),
                        "output_schema_json": json.dumps(cap.output_schema, ensure_ascii=False, sort_keys=True),
                        "schema_hash": cap.schema_hash,
                        "side_effects": cap.decl.side_effects,
                        "idempotent": cap.decl.idempotent,
                        "description": cap.decl.description,
                        "defined_by_module_id": module_id,
                    }
                )
            elif existing["schema_hash"] != cap.schema_hash:
                raise SchemaMismatch(
                    f"capability {capability_name!r} already registered with a different schema; "
                    "register a new capability name",
                    details={"capability": capability_name},
                )
            provider = await self.capabilities.get_provider(capability_name)
            if provider is not None and provider["module_id"] != module_id:
                raise CapabilityConflict(
                    f"capability {capability_name!r} already has a provider: {provider['module_id']}",
                    details={"capability": capability_name, "provider": provider["module_id"]},
                )
            await self.capabilities.bind(capability_name, module_id, cap.decl.timeout_ms)
        return await self.get_capability(capability_name, include_provider=True)

    async def unpublish_capability(self, module_id: str, capability_name: str) -> bool:
        provider = await self.capabilities.get_provider(capability_name)
        if provider is None:
            return False
        if provider["module_id"] != module_id:
            raise CapabilityConflict(
                f"capability {capability_name!r} is provided by {provider['module_id']}",
                details={"capability": capability_name, "provider": provider["module_id"]},
            )
        async with self.db.transaction():
            await self.db.execute(
                "DELETE FROM capability_providers WHERE capability_name=?", (capability_name,)
            )
            await self.db.execute("UPDATE capabilities SET status='no_provider' WHERE name=?", (capability_name,))
        self._validators.pop((capability_name, "input"), None)
        self._validators.pop((capability_name, "output"), None)
        return True

    def _parse_schema(self, text: str) -> dict[str, Any]:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {}

    def _status(self, row: dict[str, Any]) -> str:
        if row.get("deprecated_at_ms"):
            return "deprecated"
        if not row.get("provider_module"):
            return "no_provider"
        provider_status = row.get("provider_status")
        if not row.get("provider_enabled") or provider_status in {"disabled", "failed", "conflict", "missing"}:
            return "degraded"
        return "active"

    async def list_capabilities(self, *, include_provider: bool = False) -> list[dict[str, Any]]:
        rows = await self.capabilities.list_with_providers()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = {
                "name": row["name"],
                "side_effects": row["side_effects"],
                "idempotent": bool(row["idempotent"]),
                "description": row["description"],
                "status": self._status(row),
                "deprecated_at_ms": row["deprecated_at_ms"],
                "input_schema": self._parse_schema(row["input_schema_json"]),
                "output_schema": self._parse_schema(row["output_schema_json"]),
            }
            if include_provider:
                item["provider_module"] = row.get("provider_module")
                item["provider_timeout_ms"] = row.get("provider_timeout_ms")
            result.append(item)
        return result

    async def get_capability(self, name: str, *, include_provider: bool = True) -> dict[str, Any]:
        definition = await self.capabilities.get_definition(name)
        if definition is None:
            raise CapabilityNotFound(f"capability not found: {name}", details={"capability": name})
        provider = await self.capabilities.get_provider(name)
        module = await self.modules.get(provider["module_id"]) if provider else None
        row = dict(definition)
        row["provider_module"] = provider["module_id"] if provider else None
        row["provider_timeout_ms"] = provider["provider_timeout_ms"] if provider else None
        row["provider_status"] = module["status"] if module else None
        row["provider_enabled"] = module["enabled"] if module else 0
        item = {
            "name": row["name"],
            "side_effects": row["side_effects"],
            "idempotent": bool(row["idempotent"]),
            "description": row["description"],
            "status": self._status(row),
            "deprecated_at_ms": row["deprecated_at_ms"],
            "input_schema": self._parse_schema(row["input_schema_json"]),
            "output_schema": self._parse_schema(row["output_schema_json"]),
        }
        if include_provider:
            item["provider_module"] = row["provider_module"]
            item["provider_timeout_ms"] = row["provider_timeout_ms"]
        return item

    async def status(self, name: str) -> dict[str, Any]:
        item = await self.get_capability(name, include_provider=False)
        return {"name": name, "defined": True, "status": item["status"], "has_provider": item["status"] != "no_provider"}

    async def invoke(
        self,
        capability: str,
        input_data: Any,
        *,
        caller: Caller,
        context: CallContext | None = None,
        timeout_ms: int | None = None,
    ) -> Any:
        started = time.monotonic()
        provider_module: str | None = None
        status = "error"
        error_code: str | None = None
        trace_id = (context.trace_id if context else caller.trace_id) or f"tr_{uuid.uuid4().hex}"
        try:
            definition = await self.capabilities.get_definition(capability)
            if definition is None:
                raise CapabilityNotFound(f"capability not found: {capability}", details={"capability": capability})
            provider = await self.capabilities.get_provider(capability)
            if provider is not None and caller.type == "module" and caller.id == provider["module_id"]:
                raise CycleDetected(
                    "a module cannot call a capability provided by itself while handling an invoke",
                    details={"capability": capability, "module": provider["module_id"]},
                )
            if caller.type == "module" and self.requirements is not None:
                required = set(await self.requirements.list_for_module(caller.id))
                if capability not in required:
                    raise UndeclaredDependency(
                        f"module {caller.id} has not declared a hard requirement for {capability}",
                        details={"module_id": caller.id, "capability": capability},
                    )
            if provider is None:
                raise NoProvider(f"capability has no provider: {capability}", details={"capability": capability})
            provider_module = provider["module_id"]
            module = await self.modules.get(provider_module)
            if module is None or not module["enabled"] or module["status"] in {"disabled", "failed", "conflict", "missing"}:
                raise ProviderUnavailable(
                    f"provider is not available: {provider_module}",
                    details={"capability": capability, "provider": provider_module},
                )
            ctx = context or CallContext(trace_id=trace_id)
            if ctx.depth >= 5:
                raise DepthExceeded("maximum capability call depth (5) exceeded")
            if (capability, provider_module) in ctx.chain:
                raise CycleDetected("capability call cycle detected", details={"capability": capability})

            input_schema = self._parse_schema(definition["input_schema_json"])
            output_schema = self._parse_schema(definition["output_schema_json"])
            self.validate_input(capability, input_schema, input_data)

            effective_timeout = timeout_ms
            if provider["provider_timeout_ms"]:
                effective_timeout = min(effective_timeout or provider["provider_timeout_ms"], provider["provider_timeout_ms"])
            if effective_timeout is None:
                effective_timeout = self.settings.limits.call_timeout_ms

            if self.runtime is None:
                raise ProviderUnavailable("module runtime is not configured")
            next_ctx = CallContext(
                trace_id=trace_id,
                depth=ctx.depth + 1,
                chain=ctx.chain + ((capability, provider_module),),
            )
            try:
                output = await self.runtime.invoke(
                    provider_module,
                    capability,
                    input_data,
                    timeout_ms=effective_timeout,
                    context=next_ctx,
                )
            except CallTimeout:
                raise
            except Cancelled:
                raise
            except NexusError:
                raise
            except Exception as exc:
                raise ProviderError(f"provider call failed: {exc}") from exc

            self.validate_output(capability, output_schema, output)
            status = "ok"
            return output
        except NexusError as exc:
            error_code = exc.code
            if exc.code == "timeout":
                status = "timeout"
            elif exc.code == "cancelled":
                status = "cancelled"
            raise
        finally:
            duration = int((time.monotonic() - started) * 1000)
            try:
                await self.db.execute(
                    """
                    INSERT INTO capability_calls(
                        call_id, trace_id, capability, provider_module, caller_type, caller_id,
                        status, error_code, duration_ms, started_at_ms
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"call_{uuid.uuid4().hex}",
                        trace_id,
                        capability,
                        provider_module,
                        caller.type,
                        caller.id,
                        status,
                        error_code,
                        duration,
                        now_ms(),
                    ),
                )
            except Exception:
                pass
