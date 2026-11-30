PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS modules (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    version             TEXT NOT NULL,
    manifest_version    INTEGER NOT NULL,
    protocol            INTEGER NOT NULL,
    manifest_hash       TEXT NOT NULL,
    manifest_json       TEXT NOT NULL,
    lifecycle           TEXT NOT NULL,
    runtime_type        TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'disabled',
    enabled             INTEGER NOT NULL DEFAULT 0,
    restart_required    INTEGER NOT NULL DEFAULT 0,
    restart_count       INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    last_started_at_ms  INTEGER,
    last_health_at_ms   INTEGER,
    created_at_ms       INTEGER NOT NULL,
    updated_at_ms       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_modules_enabled_status ON modules(enabled, status);
CREATE INDEX IF NOT EXISTS idx_modules_updated ON modules(updated_at_ms);

CREATE TABLE IF NOT EXISTS module_configs (
    module_id       TEXT PRIMARY KEY REFERENCES modules(id) ON DELETE CASCADE,
    config_json     TEXT NOT NULL DEFAULT '{}',
    updated_at_ms   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS module_secrets (
    module_id       TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    ciphertext      TEXT NOT NULL,
    updated_at_ms   INTEGER NOT NULL,
    PRIMARY KEY (module_id, name)
);

CREATE TABLE IF NOT EXISTS capabilities (
    name                    TEXT PRIMARY KEY,
    input_schema_json       TEXT NOT NULL,
    output_schema_json      TEXT NOT NULL,
    schema_hash             TEXT NOT NULL,
    side_effects            TEXT NOT NULL,
    idempotent              INTEGER NOT NULL,
    description             TEXT NOT NULL DEFAULT '',
    defined_by_module_id    TEXT,
    status                  TEXT NOT NULL DEFAULT 'no_provider',
    created_at_ms           INTEGER NOT NULL,
    deprecated_at_ms        INTEGER
);

CREATE INDEX IF NOT EXISTS idx_capabilities_status ON capabilities(status);
CREATE INDEX IF NOT EXISTS idx_capabilities_hash ON capabilities(schema_hash);

CREATE TABLE IF NOT EXISTS capability_providers (
    capability_name     TEXT PRIMARY KEY REFERENCES capabilities(name) ON DELETE CASCADE,
    module_id           TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    bound_at_ms         INTEGER NOT NULL,
    provider_timeout_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_providers_module ON capability_providers(module_id);

CREATE TABLE IF NOT EXISTS rules (
    id              TEXT NOT NULL,
    version         INTEGER NOT NULL,
    is_current      INTEGER NOT NULL DEFAULT 0,
    name            TEXT NOT NULL,
    description     TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    yaml_source     TEXT NOT NULL,
    parsed_json     TEXT NOT NULL,
    trigger_type    TEXT NOT NULL,
    timezone        TEXT NOT NULL,
    tags_json       TEXT NOT NULL DEFAULT '[]',
    created_at_ms   INTEGER NOT NULL,
    created_by      TEXT NOT NULL DEFAULT 'admin',
    deleted_at_ms   INTEGER,
    PRIMARY KEY (id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_rules_current ON rules(id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS idx_rules_enabled_trigger ON rules(enabled, trigger_type);
CREATE INDEX IF NOT EXISTS idx_rules_deleted ON rules(deleted_at_ms);

CREATE TABLE IF NOT EXISTS jobs (
    id                  TEXT PRIMARY KEY,
    kind                TEXT NOT NULL,
    rule_id             TEXT,
    rule_version        INTEGER,
    capability_name     TEXT,
    status              TEXT NOT NULL,
    attempt             INTEGER NOT NULL DEFAULT 1,
    retry_of            TEXT,
    trace_id            TEXT NOT NULL,
    trigger_json        TEXT NOT NULL DEFAULT '{}',
    input_json          TEXT,
    result_summary_json TEXT,
    owner_token_id      TEXT,
    cancel_requested    INTEGER NOT NULL DEFAULT 0,
    error_code          TEXT,
    error_message       TEXT,
    created_at_ms       INTEGER NOT NULL,
    started_at_ms       INTEGER,
    finished_at_ms      INTEGER,
    FOREIGN KEY (rule_id, rule_version) REFERENCES rules(id, version)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_jobs_rule ON jobs(rule_id, rule_version);
CREATE INDEX IF NOT EXISTS idx_jobs_trace ON jobs(trace_id);
CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_token_id);
CREATE INDEX IF NOT EXISTS idx_jobs_capability ON jobs(capability_name);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at_ms);

CREATE TABLE IF NOT EXISTS job_steps (
    job_id          TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    step_index      INTEGER NOT NULL,
    step_id         TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    capability_name TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempt         INTEGER NOT NULL DEFAULT 0,
    input_json      TEXT,
    output_json     TEXT,
    error_code      TEXT,
    error_message   TEXT,
    started_at_ms   INTEGER,
    finished_at_ms  INTEGER,
    duration_ms     INTEGER,
    PRIMARY KEY (job_id, step_index)
);

CREATE INDEX IF NOT EXISTS idx_steps_job ON job_steps(job_id);
CREATE INDEX IF NOT EXISTS idx_steps_capability ON job_steps(capability_name);

CREATE TABLE IF NOT EXISTS rule_state (
    rule_id         TEXT NOT NULL,
    key             TEXT NOT NULL,
    value_json      TEXT NOT NULL,
    value_bytes     INTEGER NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    updated_at_ms   INTEGER NOT NULL,
    PRIMARY KEY (rule_id, key)
);

CREATE TABLE IF NOT EXISTS events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    id              TEXT NOT NULL UNIQUE,
    source          TEXT NOT NULL,
    type            TEXT NOT NULL,
    occurred_at_ms  INTEGER NOT NULL,
    received_at_ms  INTEGER NOT NULL,
    payload_json    TEXT NOT NULL,
    payload_summary TEXT NOT NULL DEFAULT '',
    trace_id        TEXT,
    ingress_token_id TEXT,
    size_bytes      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_source_type_seq ON events(source, type, seq);
CREATE INDEX IF NOT EXISTS idx_events_received ON events(received_at_ms);
CREATE INDEX IF NOT EXISTS idx_events_trace ON events(trace_id);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);

CREATE TABLE IF NOT EXISTS capability_calls (
    call_id         TEXT PRIMARY KEY,
    trace_id        TEXT NOT NULL,
    capability      TEXT NOT NULL,
    provider_module TEXT,
    caller_type     TEXT NOT NULL,
    caller_id       TEXT NOT NULL,
    job_id          TEXT,
    status          TEXT NOT NULL,
    error_code      TEXT,
    duration_ms     INTEGER,
    request_bytes   INTEGER,
    response_bytes  INTEGER,
    started_at_ms   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_calls_trace ON capability_calls(trace_id);
CREATE INDEX IF NOT EXISTS idx_calls_capability_time ON capability_calls(capability, started_at_ms);
CREATE INDEX IF NOT EXISTS idx_calls_started ON capability_calls(started_at_ms);
CREATE INDEX IF NOT EXISTS idx_calls_job ON capability_calls(job_id);
CREATE INDEX IF NOT EXISTS idx_calls_provider ON capability_calls(provider_module);

CREATE TABLE IF NOT EXISTS module_state (
    module_id       TEXT NOT NULL,
    namespace       TEXT NOT NULL,
    key             TEXT NOT NULL,
    value_json      TEXT NOT NULL,
    value_bytes     INTEGER NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    updated_at_ms   INTEGER NOT NULL,
    expires_at_ms   INTEGER,
    PRIMARY KEY (module_id, namespace, key)
);

CREATE INDEX IF NOT EXISTS idx_module_state_ns ON module_state(module_id, namespace);
CREATE INDEX IF NOT EXISTS idx_module_state_expires ON module_state(expires_at_ms);

CREATE TABLE IF NOT EXISTS logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms       INTEGER NOT NULL,
    level       TEXT NOT NULL,
    logger      TEXT NOT NULL,
    module_id   TEXT,
    job_id      TEXT,
    trace_id    TEXT,
    event_id    TEXT,
    capability  TEXT,
    msg         TEXT NOT NULL,
    extra_json  TEXT
);

CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts_ms);
CREATE INDEX IF NOT EXISTS idx_logs_level_ts ON logs(level, ts_ms);
CREATE INDEX IF NOT EXISTS idx_logs_module_ts ON logs(module_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_logs_job ON logs(job_id);
CREATE INDEX IF NOT EXISTS idx_logs_trace ON logs(trace_id);

CREATE TABLE IF NOT EXISTS tokens (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    token_prefix    TEXT NOT NULL,
    token_hash      TEXT NOT NULL UNIQUE,
    scopes_json     TEXT NOT NULL,
    created_at_ms   INTEGER NOT NULL,
    last_used_at_ms INTEGER,
    revoked_at_ms   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tokens_prefix ON tokens(token_prefix);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    sensitive   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          TEXT PRIMARY KEY,
    ts_ms       INTEGER NOT NULL,
    actor_type  TEXT NOT NULL,
    actor_id    TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    result      TEXT NOT NULL,
    ip          TEXT,
    details_json TEXT,
    trace_id    TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts_ms);
CREATE INDEX IF NOT EXISTS idx_audit_action_ts ON audit_log(action, ts_ms);
CREATE INDEX IF NOT EXISTS idx_audit_actor_ts ON audit_log(actor_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_audit_trace ON audit_log(trace_id);

PRAGMA user_version = 1;
