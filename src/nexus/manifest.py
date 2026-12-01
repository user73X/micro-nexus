from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .errors import ManifestInvalid

MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
CAPABILITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
RESERVED_MODULE_IDS = {"kernel", "core", "hub", "nexus", "system", "admin"}


class _StrictLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: _StrictLoader, node: yaml.Node, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ManifestInvalid(f"duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


class RestartConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=5, ge=1, le=20)
    window_ms: int = Field(default=300_000, ge=1_000)
    backoff_ms: list[int] = Field(default_factory=lambda: [1000, 2000, 4000, 8000, 16000])

    @field_validator("backoff_ms")
    @classmethod
    def _validate_backoff(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("backoff_ms must not be empty")
        if any(v <= 0 or v > 60_000 for v in value):
            raise ValueError("backoff values must be in 1..60000")
        if any(b < a for a, b in zip(value, value[1:])):
            raise ValueError("backoff_ms must be non-decreasing")
        return value


class HealthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_ms: int = Field(default=30_000, ge=1_000, le=300_000)
    failures: int = Field(default=3, ge=1, le=10)


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["python", "exec"]
    entry: str | None = None
    venv: str | None = None
    command: list[str] | None = None
    cwd: str = "."
    env: dict[str, str] = Field(default_factory=dict)
    lifecycle: Literal["on_demand", "resident"] = "on_demand"
    idle_timeout_ms: int | None = Field(default=None, ge=1_000, le=3_600_000)
    startup_timeout_ms: int = Field(default=10_000, ge=1_000, le=60_000)
    call_timeout_ms: int = Field(default=30_000, ge=1_000, le=300_000)
    concurrency: int = Field(default=1, ge=1, le=1)
    restart: RestartConfig | None = None
    health: HealthConfig | None = None

    @model_validator(mode="after")
    def _validate_runtime(self) -> RuntimeConfig:
        if self.type == "python":
            if not self.entry:
                raise ValueError("runtime.entry is required for python modules")
            if self.command is not None:
                raise ValueError("runtime.command is not allowed for python modules")
            self.venv = self.venv or ".venv"
        else:
            if self.entry is not None:
                raise ValueError("runtime.entry is not allowed for exec modules")
            if self.venv is not None:
                raise ValueError("runtime.venv is not allowed for exec modules")
            if not self.command:
                raise ValueError("runtime.command is required for exec modules")
            if any(not isinstance(part, str) or not part for part in self.command):
                raise ValueError("runtime.command entries must be non-empty strings")
        if any(k.startswith("NEXUS_") for k in self.env):
            raise ValueError("runtime.env keys must not start with NEXUS_")
        if self.lifecycle == "on_demand":
            if self.restart is not None:
                raise ValueError("runtime.restart is only valid for resident modules")
            if self.health is not None:
                raise ValueError("runtime.health is only valid for resident modules")
            if self.idle_timeout_ms is None:
                self.idle_timeout_ms = 60_000
        else:
            if self.idle_timeout_ms is not None:
                raise ValueError("runtime.idle_timeout_ms is only valid for on_demand modules")
        return self


class CapabilityDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    input_schema: str
    output_schema: str
    timeout_ms: int | None = Field(default=None, ge=1_000, le=300_000)
    idempotent: bool
    side_effects: Literal["read", "write", "control"]
    description: str = Field(default="", max_length=500)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not CAPABILITY_NAME_RE.match(value):
            raise ValueError(f"invalid capability name: {value!r}")
        return value


class ConfigDecl(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, protected_namespaces=())

    schema_path: str = Field(alias="schema")


class SecretDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    required: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not SECRET_NAME_RE.match(value):
            raise ValueError(f"invalid secret name: {value!r}")
        return value


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_version: Literal[1]
    id: str
    name: str = Field(min_length=1, max_length=100)
    version: str
    description: str = Field(default="", max_length=500)
    protocol: Literal[1]
    runtime: RuntimeConfig
    provides: list[CapabilityDecl] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    consumes: list[str] = Field(default_factory=list)
    config: ConfigDecl | None = None
    secrets: list[SecretDecl] = Field(default_factory=list)
    permissions: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not MODULE_ID_RE.match(value):
            raise ValueError(f"invalid module id: {value!r}")
        if value in RESERVED_MODULE_IDS:
            raise ValueError(f"reserved module id: {value!r}")
        return value

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        if not SEMVER_RE.match(value):
            raise ValueError(f"invalid semver: {value!r}")
        return value

    @field_validator("requires")
    @classmethod
    def _validate_requires(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for name in value:
            if not CAPABILITY_NAME_RE.match(name):
                raise ValueError(f"invalid required capability name: {name!r}")
            if name in seen:
                raise ValueError(f"duplicate required capability: {name!r}")
            seen.add(name)
        return value

    @field_validator("consumes")
    @classmethod
    def _validate_consumes(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for name in value:
            if not CAPABILITY_NAME_RE.match(name):
                raise ValueError(f"invalid consumed capability name: {name!r}")
            if name in seen:
                raise ValueError(f"duplicate consumed capability: {name!r}")
            seen.add(name)
        return value

    @model_validator(mode="after")
    def _validate_manifest(self) -> Manifest:
        names = [cap.name for cap in self.provides]
        if len(names) != len(set(names)):
            raise ValueError("duplicate capability in provides")
        if self.runtime.lifecycle == "on_demand" and not self.provides:
            raise ValueError("on_demand modules must provide at least one capability")
        secret_names = [s.name for s in self.secrets]
        if len(secret_names) != len(set(secret_names)):
            raise ValueError("duplicate secret name")
        return self


@dataclass
class LoadedCapability:
    decl: CapabilityDecl
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    schema_hash: str


@dataclass
class LoadedManifest:
    manifest: Manifest
    path: Path
    module_dir: Path
    raw: dict[str, Any]
    manifest_hash: str
    capabilities: list[LoadedCapability] = field(default_factory=list)
    config_schema: dict[str, Any] | None = None


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_schema_hash(
    input_schema: dict[str, Any],
    output_schema: dict[str, Any],
    side_effects: str,
    idempotent: bool,
) -> str:
    payload = {
        "input": input_schema,
        "output": output_schema,
        "side_effects": side_effects,
        "idempotent": bool(idempotent),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _resolve_inside(base: Path, relative: str) -> Path:
    base_resolved = base.resolve()
    candidate = (base / relative).resolve()
    if candidate != base_resolved and base_resolved not in candidate.parents:
        raise ManifestInvalid(f"path escapes module directory: {relative!r}")
    return candidate


def _validate_schema(schema: Any, *, where: str) -> dict[str, Any]:
    if not isinstance(schema, dict):
        raise ManifestInvalid(f"{where}: JSON Schema must be an object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ManifestInvalid(f"{where}: invalid JSON Schema: {exc.message}") from exc
    _check_self_contained(schema, where)
    return schema


def _check_self_contained(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str) and not item.startswith("#"):
                raise ManifestInvalid(f"{where}: external $ref is not allowed in v1: {item!r}")
            _check_self_contained(item, where)
    elif isinstance(value, list):
        for item in value:
            _check_self_contained(item, where)


def _load_json_schema(path: Path, where: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManifestInvalid(f"{where}: schema file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestInvalid(f"{where}: invalid JSON: {exc}") from exc
    return _validate_schema(data, where=where)


def load_manifest(path: str | Path) -> LoadedManifest:
    manifest_path = Path(path)
    if manifest_path.is_dir():
        manifest_path = manifest_path / "module.yaml"
    manifest_path = manifest_path.resolve()
    if manifest_path.name not in {"module.yaml", "module.yml"}:
        raise ManifestInvalid("manifest file must be module.yaml or module.yml")
    if not manifest_path.exists():
        raise ManifestInvalid(f"manifest not found: {manifest_path}")

    try:
        raw = yaml.load(manifest_path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ManifestInvalid(f"invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestInvalid("manifest must be a mapping")

    try:
        manifest = Manifest.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise ManifestInvalid(f"manifest validation failed: {details}", details={"errors": exc.errors()}) from exc

    module_dir = manifest_path.parent
    cwd_path = _resolve_inside(module_dir, manifest.runtime.cwd)
    if not cwd_path.is_dir():
        raise ManifestInvalid(f"runtime.cwd is not a directory: {manifest.runtime.cwd!r}")

    loaded = LoadedManifest(
        manifest=manifest,
        path=manifest_path,
        module_dir=module_dir,
        raw=raw,
        manifest_hash=hashlib.sha256(canonical_json(raw).encode("utf-8")).hexdigest(),
    )

    if manifest.runtime.type == "python":
        venv_path = _resolve_inside(module_dir, manifest.runtime.venv or ".venv")
        if not venv_path.is_dir():
            raise ManifestInvalid(f"runtime.venv not found: {manifest.runtime.venv!r}")

    for decl in manifest.provides:
        input_path = _resolve_inside(module_dir, decl.input_schema)
        output_path = _resolve_inside(module_dir, decl.output_schema)
        input_schema = _load_json_schema(input_path, f"{decl.name}.input_schema")
        output_schema = _load_json_schema(output_path, f"{decl.name}.output_schema")
        loaded.capabilities.append(
            LoadedCapability(
                decl=decl,
                input_schema=input_schema,
                output_schema=output_schema,
                schema_hash=compute_schema_hash(input_schema, output_schema, decl.side_effects, decl.idempotent),
            )
        )

    if manifest.config is not None:
        config_path = _resolve_inside(module_dir, manifest.config.schema_path)
        loaded.config_schema = _load_json_schema(config_path, "config.schema")

    return loaded


def strict_load_yaml(text: str) -> dict[str, Any]:
    try:
        value = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ManifestInvalid(f"invalid YAML: {exc}") from exc
    if not isinstance(value, dict):
        raise ManifestInvalid("YAML document must be a mapping")
    return value


def scan_module_root(root: str | Path) -> list[Path]:
    root_path = Path(root)
    if not root_path.exists():
        return []
    found: list[Path] = []
    for child in sorted(root_path.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / "module.yaml").exists() or (child / "module.yml").exists():
            found.append(child)
    return found
