from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_child_processes: int = Field(default=4, ge=1, le=64)
    startup_timeout_ms: int = Field(default=10_000, ge=1_000, le=120_000)
    call_timeout_ms: int = Field(default=30_000, ge=1_000, le=300_000)
    idle_timeout_ms: int = Field(default=60_000, ge=1_000, le=3_600_000)
    log_lines_per_minute: int = Field(default=1_000, ge=10, le=1_000_000)
    max_capability_result_bytes: int = Field(default=1_048_576, ge=1_024)
    max_event_bytes: int = Field(default=262_144, ge=1_024)
    max_state_value_bytes: int = Field(default=1_048_576, ge=1_024)


class Retention(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events_days: int = Field(default=30, ge=1, le=3650)
    jobs_days: int = Field(default=30, ge=1, le=3650)
    capability_calls_days: int = Field(default=14, ge=1, le=3650)
    logs_days: int = Field(default=7, ge=1, le=3650)
    audit_days: int = Field(default=180, ge=1, le=3650)


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    hour: int = Field(default=3, ge=0, le=23)
    keep: int = Field(default=7, ge=1, le=90)


class Settings(BaseModel):
    """Runtime settings.

    Precedence: defaults < YAML config file < NEXUS_* environment variables.
    """

    model_config = ConfigDict(extra="forbid")

    data_dir: Path = Path("data")
    modules_dir: Path = Path("modules")
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    log_db_level: str = "INFO"
    admin_username: str = "admin"
    admin_password: str | None = None
    session_ttl_hours: int = Field(default=12, ge=1, le=168)
    session_absolute_days: int = Field(default=7, ge=1, le=90)
    cookie_secure: bool = False
    db_path: Path | None = None
    secret_key_path: Path | None = None
    limits: Limits = Field(default_factory=Limits)
    retention: Retention = Field(default_factory=Retention)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    metrics_enabled: bool = False
    config_path: Path | None = None

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo

        ZoneInfo(value)
        return value

    @property
    def database_path(self) -> Path:
        return self.db_path or (self.data_dir / "nexus.db")

    @property
    def key_path(self) -> Path:
        return self.secret_key_path or (self.data_dir / "secret.key")

    @property
    def modules_root(self) -> Path:
        return self.data_dir / "modules"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.modules_dir, self.modules_root, self.tmp_dir, self.backups_dir):
            path.mkdir(parents=True, exist_ok=True)


_ENV_FIELDS: dict[str, tuple[str, Any]] = {
    "NEXUS_DATA_DIR": ("data_dir", Path),
    "NEXUS_MODULES_DIR": ("modules_dir", Path),
    "NEXUS_HOST": ("host", str),
    "NEXUS_PORT": ("port", int),
    "NEXUS_TIMEZONE": ("timezone", str),
    "NEXUS_LOG_LEVEL": ("log_level", str),
    "NEXUS_LOG_DB_LEVEL": ("log_db_level", str),
    "NEXUS_ADMIN_USERNAME": ("admin_username", str),
    "NEXUS_ADMIN_PASSWORD": ("admin_password", str),
    "NEXUS_SESSION_TTL_HOURS": ("session_ttl_hours", int),
    "NEXUS_SESSION_ABSOLUTE_DAYS": ("session_absolute_days", int),
    "NEXUS_COOKIE_SECURE": ("cookie_secure", lambda v: str(v).lower() in {"1", "true", "yes", "on"}),
    "NEXUS_DB_PATH": ("db_path", Path),
    "NEXUS_SECRET_KEY_PATH": ("secret_key_path", Path),
    "NEXUS_METRICS_ENABLED": ("metrics_enabled", lambda v: str(v).lower() in {"1", "true", "yes", "on"}),
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_settings(config_path: str | Path | None = None) -> Settings:
    import os

    env = os.environ
    actual_path = Path(config_path or env.get("NEXUS_CONFIG") or "config.yaml")
    raw: dict[str, Any] = {}
    if actual_path.exists():
        with actual_path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"config file must contain a mapping: {actual_path}")
        raw = loaded
        raw["config_path"] = actual_path

    for env_key, (field_name, caster) in _ENV_FIELDS.items():
        if env_key in env and env[env_key] != "":
            raw[field_name] = caster(env[env_key])

    return Settings.model_validate(raw)
