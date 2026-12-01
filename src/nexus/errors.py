from __future__ import annotations

from typing import Any


class NexusError(Exception):
    """Base error carrying a stable machine-readable code."""

    code = "nexus_error"
    http_status = 400
    retryable = False

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details = details or {}
        if http_status is not None:
            self.http_status = http_status

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }


class ConfigError(NexusError):
    code = "config_error"
    http_status = 500


class ManifestInvalid(NexusError):
    code = "manifest_invalid"
    http_status = 422


class ModuleIdConflict(NexusError):
    code = "module_id_conflict"
    http_status = 409


class RuntimeInvalid(NexusError):
    code = "runtime_invalid"
    http_status = 422


class CapabilityNotFound(NexusError):
    code = "capability_not_found"
    http_status = 404


class NoProvider(NexusError):
    code = "no_provider"
    http_status = 503


class ProviderUnavailable(NexusError):
    code = "provider_unavailable"
    http_status = 503
    retryable = True


class CapabilityConflict(NexusError):
    code = "capability_conflict"
    http_status = 409


class ModuleMissing(NexusError):
    code = "module_missing"
    http_status = 409


class CapabilityHasProvider(NexusError):
    code = "capability_has_provider"
    http_status = 409


class CapabilityInUse(NexusError):
    code = "capability_in_use"
    http_status = 409


class UndeclaredDependency(NexusError):
    code = "undeclared_dependency"
    http_status = 403


class SchemaMismatch(NexusError):
    code = "schema_mismatch"
    http_status = 409


class InvalidInput(NexusError):
    code = "invalid_input"
    http_status = 422


class InvalidOutput(NexusError):
    code = "invalid_output"
    http_status = 502


class CallTimeout(NexusError):
    code = "timeout"
    http_status = 504
    retryable = True


class Cancelled(NexusError):
    code = "cancelled"
    http_status = 409


class ProviderError(NexusError):
    code = "provider_error"
    http_status = 502
    retryable = True


class DepthExceeded(NexusError):
    code = "depth_exceeded"
    http_status = 400


class CycleDetected(NexusError):
    code = "cycle_detected"
    http_status = 400


class ProtocolMismatch(NexusError):
    code = "protocol_mismatch"
    http_status = 422


class CapabilityMismatch(NexusError):
    code = "capability_mismatch"
    http_status = 422


class ConfigInvalid(NexusError):
    code = "config_invalid"
    http_status = 422


class SecretMissing(NexusError):
    code = "secret_missing"
    http_status = 422


class StartupFailed(NexusError):
    code = "startup_failed"
    http_status = 500


class AuthError(NexusError):
    code = "unauthorized"
    http_status = 401


class Forbidden(NexusError):
    code = "forbidden"
    http_status = 403


class NotFound(NexusError):
    code = "not_found"
    http_status = 404


class Conflict(NexusError):
    code = "conflict"
    http_status = 409


class StateInvalidKey(NexusError):
    code = "state_invalid_key"
    http_status = 422


class StateQuotaExceeded(NexusError):
    code = "state_quota_exceeded"
    http_status = 413


class StorageFull(NexusError):
    code = "storage_full"
    http_status = 507


class ExpressionError(NexusError):
    code = "expression_error"
    http_status = 422


class RuleInvalid(NexusError):
    code = "rule_invalid"
    http_status = 422


class PayloadTooLarge(NexusError):
    code = "payload_too_large"
    http_status = 413


class RateLimited(NexusError):
    code = "rate_limited"
    http_status = 429
    retryable = True
