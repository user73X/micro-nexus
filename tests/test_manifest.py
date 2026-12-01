from __future__ import annotations

from pathlib import Path

import pytest

from nexus.errors import ManifestInvalid
from nexus.manifest import load_manifest, scan_module_root

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_MODULES = ROOT / "tests" / "fixtures" / "modules"


def test_load_demo_manifest() -> None:
    loaded = load_manifest(FIXTURE_MODULES / "demo-echo")
    assert loaded.manifest.id == "demo-echo"
    assert loaded.manifest.runtime.lifecycle == "on_demand"
    names = {cap.decl.name for cap in loaded.capabilities}
    assert "demo.echo" in names
    assert len(loaded.manifest_hash) == 64


def test_scan_module_root() -> None:
    paths = scan_module_root(FIXTURE_MODULES)
    ids = {load_manifest(path).manifest.id for path in paths}
    assert {"demo-echo", "demo-client"} <= ids


def test_duplicate_yaml_key_is_rejected(tmp_path: Path) -> None:
    module = tmp_path / "bad"
    (module / "schemas").mkdir(parents=True)
    (module / "schemas" / "in.json").write_text('{"type":"object"}', encoding="utf-8")
    (module / "schemas" / "out.json").write_text('{"type":"object"}', encoding="utf-8")
    (module / "module.yaml").write_text(
        """
manifest_version: 1
id: bad
id: bad2
name: Bad
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-c", "pass"]
provides:
  - name: bad.cap
    input_schema: ./schemas/in.json
    output_schema: ./schemas/out.json
    idempotent: true
    side_effects: read
""",
        encoding="utf-8",
    )
    with pytest.raises(ManifestInvalid):
        load_manifest(module)


def test_external_ref_is_rejected(tmp_path: Path) -> None:
    module = tmp_path / "bad"
    (module / "schemas").mkdir(parents=True)
    (module / "schemas" / "in.json").write_text(
        '{"type":"object","properties":{"x":{"$ref":"https://example.com/schema.json"}}}',
        encoding="utf-8",
    )
    (module / "schemas" / "out.json").write_text('{"type":"object"}', encoding="utf-8")
    (module / "module.yaml").write_text(
        """
manifest_version: 1
id: bad
name: Bad
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-c", "pass"]
provides:
  - name: bad.cap
    input_schema: ./schemas/in.json
    output_schema: ./schemas/out.json
    idempotent: true
    side_effects: read
""",
        encoding="utf-8",
    )
    with pytest.raises(ManifestInvalid):
        load_manifest(module)


def test_path_escape_is_rejected(tmp_path: Path) -> None:
    module = tmp_path / "bad"
    module.mkdir()
    (module / "module.yaml").write_text(
        """
manifest_version: 1
id: bad
name: Bad
version: 1.0.0
protocol: 1
runtime:
  type: exec
  command: ["python", "-c", "pass"]
provides:
  - name: bad.cap
    input_schema: ../../etc/passwd
    output_schema: ./out.json
    idempotent: true
    side_effects: read
""",
        encoding="utf-8",
    )
    with pytest.raises(ManifestInvalid):
        load_manifest(module)
