from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .config import Settings
from .db import Database
from .errors import Conflict, ExpressionError, ManifestInvalid, RuleInvalid
from .expr import ExpressionEvaluator
from .manifest import CAPABILITY_NAME_RE, strict_load_yaml
from .registry import CapabilityRegistry
from .store import RuleStateStore, RuleStore

RULE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
INTERVAL_RE = re.compile(r"^(\d+)(s|m|h|d)$")
STATE_NAMESPACE_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
STATE_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

ALLOWED_EXPR_ROOTS = {"trigger", "event", "rule", "job", "steps"}


def parse_duration(value: str) -> int:
    match = INTERVAL_RE.match(value.strip())
    if not match:
        raise RuleInvalid(f"invalid interval: {value!r} (expected e.g. 30s, 5m, 1h)")
    amount = int(match.group(1))
    unit = match.group(2)
    seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds < 1 or seconds > 365 * 86400:
        raise RuleInvalid("interval must be between 1s and 365d")
    return seconds


class RetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=1, ge=1, le=5)
    backoff_ms: int = Field(default=1000, ge=0, le=300_000)
    backoff_factor: float = Field(default=2.0, ge=1.0, le=10.0)
    max_backoff_ms: int = Field(default=30_000, ge=0, le=300_000)


class CronTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["cron"]
    cron: str

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        if not croniter.is_valid(value):
            raise ValueError(f"invalid cron expression: {value!r}")
        return value


class IntervalTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["interval"]
    every: str

    @field_validator("every")
    @classmethod
    def _valid_interval(cls, value: str) -> str:
        parse_duration(value)
        return value


class EventTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["event"]
    event_type: str
    source: str | None = None

    @field_validator("event_type")
    @classmethod
    def _valid_type(cls, value: str) -> str:
        if not EVENT_TYPE_RE.match(value):
            raise ValueError(f"invalid event_type: {value!r}")
        return value


class ManualTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["manual"]


Trigger = Annotated[CronTrigger | IntervalTrigger | EventTrigger | ManualTrigger, Field(discriminator="type")]


class ActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str
    when: str | None = None
    as_: str | None = Field(default=None, alias="as")
    timeout_ms: int | None = Field(default=None, ge=1000, le=300_000)
    retry: RetryConfig | None = None
    on_error: Literal["fail", "continue"] = "fail"

    @field_validator("as_")
    @classmethod
    def _valid_as(cls, value: str | None) -> str | None:
        if value is not None and not re.match(r"^[a-z][a-z0-9_]*$", value):
            raise ValueError("action 'as' must match ^[a-z][a-z0-9_]*$")
        return value


class CallAction(ActionBase):
    type: Literal["call"]
    capability: str
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")
    idempotency_key: str | None = None

    @field_validator("capability")
    @classmethod
    def _valid_capability(cls, value: str) -> str:
        if not CAPABILITY_NAME_RE.match(value):
            raise ValueError(f"invalid capability name: {value!r}")
        return value


class StateGetAction(ActionBase):
    type: Literal["state.get"]
    namespace: str = "default"
    key: str

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, value: str) -> str:
        if not STATE_NAMESPACE_RE.match(value):
            raise ValueError(f"invalid namespace: {value!r}")
        return value

    @field_validator("key")
    @classmethod
    def _valid_key(cls, value: str) -> str:
        if not STATE_KEY_RE.match(value) or value.startswith("__"):
            raise ValueError(f"invalid state key: {value!r}")
        return value


class StateSetAction(ActionBase):
    type: Literal["state.set"]
    namespace: str = "default"
    key: str
    value: Any = None

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, value: str) -> str:
        if not STATE_NAMESPACE_RE.match(value):
            raise ValueError(f"invalid namespace: {value!r}")
        return value

    @field_validator("key")
    @classmethod
    def _valid_key(cls, value: str) -> str:
        if not STATE_KEY_RE.match(value) or value.startswith("__"):
            raise ValueError(f"invalid state key: {value!r}")
        return value


class EmitAction(ActionBase):
    type: Literal["emit"]
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_type")
    @classmethod
    def _valid_type(cls, value: str) -> str:
        if not EVENT_TYPE_RE.match(value):
            raise ValueError(f"invalid event_type: {value!r}")
        return value


class LogAction(ActionBase):
    type: Literal["log"]
    level: Literal["debug", "info", "warning", "error"] = "info"
    message: str


Action = Annotated[
    CallAction | StateGetAction | StateSetAction | EmitAction | LogAction,
    Field(discriminator="type"),
]


class RuleModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    enabled: bool = True
    timezone: str = "Asia/Shanghai"
    trigger: Trigger
    when: str | None = None
    concurrency: Literal["skip", "queue"] = "skip"
    catch_up: Literal["skip", "once", "all"] = "skip"
    tags: list[str] = Field(default_factory=list)
    actions: list[Action] = Field(min_length=1, max_length=20)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not RULE_ID_RE.match(value):
            raise ValueError(f"invalid rule id: {value!r}")
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("tags")
    @classmethod
    def _valid_tags(cls, value: list[str]) -> list[str]:
        if len(value) > 20 or any(len(tag) > 64 for tag in value):
            raise ValueError("too many or too long tags")
        return value

    @model_validator(mode="after")
    def _validate_rule(self) -> RuleModel:
        aliases = [action.as_ for action in self.actions if action.as_]
        if len(aliases) != len(set(aliases)):
            raise ValueError("duplicate action 'as' id")
        if self.trigger.type in {"event"}:
            allowed = ALLOWED_EXPR_ROOTS
        else:
            allowed = ALLOWED_EXPR_ROOTS
        evaluator = ExpressionEvaluator(self.timezone)
        expressions = [("when", self.when)] + [
            (f"actions[{i}].when", action.when) for i, action in enumerate(self.actions)
        ]
        for where, expression in expressions:
            if not expression:
                continue
            try:
                evaluator.validate(expression, allowed_roots=allowed)
            except ExpressionError as exc:
                raise ValueError(f"{where}: {exc.message}") from exc
        return self


def parse_rule(yaml_text: str, *, default_timezone: str = "Asia/Shanghai") -> RuleModel:
    try:
        raw = strict_load_yaml(yaml_text)
    except ManifestInvalid as exc:
        raise RuleInvalid(f"invalid rule YAML: {exc.message}") from exc
    if "timezone" not in raw:
        raw["timezone"] = default_timezone
    try:
        return RuleModel.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise RuleInvalid(f"rule validation failed: {details}", details={"errors": exc.errors()}) from exc


class RuleService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        store: RuleStore,
        registry: CapabilityRegistry,
        rule_state: RuleStateStore,
    ) -> None:
        self.settings = settings
        self.db = db
        self.store = store
        self.registry = registry
        self.rule_state = rule_state

    async def _warnings(self, model: RuleModel) -> list[dict[str, str]]:
        warnings: list[dict[str, str]] = []
        capabilities = {item["name"]: item for item in await self.registry.list_capabilities(include_provider=True)}
        for action in model.actions:
            if isinstance(action, CallAction):
                item = capabilities.get(action.capability)
                if item is None:
                    warnings.append({"code": "capability_not_registered", "capability": action.capability})
                elif item["status"] in {"no_provider", "degraded"}:
                    warnings.append({"code": "capability_no_provider", "capability": action.capability})
        if model.trigger.type == "event" and model.when is None:
            pass
        return warnings

    async def validate(self, yaml_text: str) -> dict[str, Any]:
        model = parse_rule(yaml_text, default_timezone=self.settings.timezone)
        warnings = await self._warnings(model)
        return {"rule": model.model_dump(by_alias=True), "warnings": warnings}

    async def create(self, yaml_text: str, *, actor: str = "admin") -> dict[str, Any]:
        model = parse_rule(yaml_text, default_timezone=self.settings.timezone)
        if await self.store.get_current(model.id) is not None:
            raise Conflict(f"rule already exists: {model.id}")
        parsed = model.model_dump(by_alias=True)
        record = await self.store.create_version(
            rule_id=model.id,
            yaml_source=yaml_text,
            parsed=parsed,
            name=model.name,
            description=model.description,
            enabled=model.enabled,
            trigger_type=model.trigger.type,
            timezone=model.timezone,
            tags=model.tags,
            created_by=actor,
        )
        await self.db.audit("admin", actor, "rule.create", model.id)
        return record

    async def update(self, rule_id: str, yaml_text: str, *, actor: str = "admin") -> dict[str, Any]:
        current = await self.store.get_current(rule_id)
        if current is None:
            raise RuleInvalid(f"rule not found: {rule_id}")
        model = parse_rule(yaml_text, default_timezone=self.settings.timezone)
        if model.id != rule_id:
            raise RuleInvalid(f"rule id in YAML ({model.id}) does not match URL ({rule_id})")
        parsed = model.model_dump(by_alias=True)
        record = await self.store.create_version(
            rule_id=rule_id,
            yaml_source=yaml_text,
            parsed=parsed,
            name=model.name,
            description=model.description,
            enabled=model.enabled,
            trigger_type=model.trigger.type,
            timezone=model.timezone,
            tags=model.tags,
            created_by=actor,
        )
        for key in ("__scheduler.next_due_at", "__scheduler.last_scheduled_for"):
            await self.rule_state.delete(rule_id, key)
        await self.db.audit("admin", actor, "rule.update", rule_id)
        return record

    async def get(self, rule_id: str) -> dict[str, Any]:
        record = await self.store.get_current(rule_id)
        if record is None:
            raise RuleInvalid(f"rule not found: {rule_id}")
        return self._decorate(record)

    async def list(self) -> list[dict[str, Any]]:
        return [self._decorate(record) for record in await self.store.list_current()]

    def _decorate(self, record: dict[str, Any]) -> dict[str, Any]:
        import json

        item = dict(record)
        try:
            item["parsed"] = json.loads(item.pop("parsed_json"))
        except Exception:
            item["parsed"] = {}
        item["enabled"] = bool(item["enabled"])
        return item

    async def set_enabled(self, rule_id: str, enabled: bool, *, actor: str = "admin") -> list[dict[str, str]]:
        record = await self.store.get_current(rule_id)
        if record is None:
            raise RuleInvalid(f"rule not found: {rule_id}")
        warnings: list[dict[str, str]] = []
        if enabled:
            try:
                model = RuleModel.model_validate(json.loads(record["parsed_json"]))
            except Exception as exc:
                raise RuleInvalid(f"rule data is invalid: {exc}") from exc
            missing: list[str] = []
            for action in model.actions:
                if not isinstance(action, CallAction):
                    continue
                try:
                    capability = await self.registry.get_capability(action.capability, include_provider=False)
                except Exception:
                    missing.append(action.capability)
                    continue
                if capability["status"] in {"no_provider", "degraded", "deprecated"}:
                    warnings.append(
                        {"code": "capability_unavailable", "capability": action.capability, "status": capability["status"]}
                    )
            if missing:
                raise RuleInvalid(
                    "rule references capabilities that are not registered: " + ", ".join(sorted(missing)),
                    details={"missing_capabilities": sorted(missing)},
                )
        await self.store.set_enabled(rule_id, enabled)
        if enabled:
            for key in ("__scheduler.next_due_at", "__scheduler.last_scheduled_for"):
                await self.rule_state.delete(rule_id, key)
        await self.db.audit("admin", actor, "rule.enable" if enabled else "rule.disable", rule_id)
        return warnings

    async def delete(self, rule_id: str, *, actor: str = "admin") -> None:
        record = await self.store.get_current(rule_id)
        if record is None:
            raise RuleInvalid(f"rule not found: {rule_id}")
        await self.store.soft_delete(rule_id)
        await self.db.audit("admin", actor, "rule.delete", rule_id)

    async def runs(self, rule_id: str, limit: int = 50) -> list[dict[str, Any]]:
        return await self.store.list_runs(rule_id, limit)
