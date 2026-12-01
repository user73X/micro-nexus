-- V2: capability lifecycle and dependency declarations.
-- A module declares hard capability requirements in its manifest; these rows
-- are the dependency edges used to block capability deletion.
CREATE TABLE IF NOT EXISTS module_requirements (
    module_id       TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    capability_name TEXT NOT NULL,
    PRIMARY KEY (module_id, capability_name)
);

CREATE INDEX IF NOT EXISTS idx_module_requirements_capability
    ON module_requirements(capability_name);

-- The publication preference is intentionally separate from the active
-- provider binding. Disabling a module removes its provider bindings but keeps
-- the preference, so the admin can explicitly republish after re-enabling.
CREATE TABLE IF NOT EXISTS module_capability_selections (
    module_id       TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    capability_name TEXT NOT NULL,
    selected_at_ms  INTEGER NOT NULL,
    PRIMARY KEY (module_id, capability_name)
);

CREATE INDEX IF NOT EXISTS idx_selections_capability
    ON module_capability_selections(capability_name);

-- Upgrade path: V1 had no selective publication. Existing active providers are
-- treated as the initial publication preferences.
INSERT OR IGNORE INTO module_capability_selections(module_id, capability_name, selected_at_ms)
SELECT module_id, capability_name, bound_at_ms FROM capability_providers;

PRAGMA user_version = 2;
