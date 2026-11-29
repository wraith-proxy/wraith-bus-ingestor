"""Seam B: ops/schema_gate.py against a live schema registry, on throwaway subjects.

The registry URL comes from SCHEMA_REGISTRY_URL (default: the broker's loopback host port,
which is also how the host-network CI job reaches it, #89). Every registry test skips
cleanly when nothing answers there. The drift test needs no registry at all: a schema that
no longer matches its contract is refused before any registry call.
"""

import json
import os
import uuid
from pathlib import Path

import pytest
import requests
import schema_gate

ROOT = Path(__file__).resolve().parent.parent
AVSC = ROOT / "contracts" / "bus-positions.avsc"
REGISTRY = os.environ.get("SCHEMA_REGISTRY_URL", "http://127.0.0.1:18081").rstrip("/")


@pytest.fixture(scope="module")
def registry():
    try:
        requests.get(f"{REGISTRY}/subjects", timeout=2).raise_for_status()
    except requests.RequestException as exc:
        pytest.skip(f"schema registry unreachable at {REGISTRY}: {exc.__class__.__name__}")
    return REGISTRY


@pytest.fixture
def subject(registry):
    name = f"test-bus-positions-{uuid.uuid4().hex[:8]}-value"
    yield name
    # Hard delete: a soft delete first, then the permanent one, so no test subject lingers.
    requests.delete(f"{registry}/subjects/{name}", timeout=5)
    requests.delete(f"{registry}/subjects/{name}", params={"permanent": "true"}, timeout=5)


def _versions(subject):
    r = requests.get(f"{REGISTRY}/subjects/{subject}/versions", timeout=5)
    return [] if r.status_code == 404 else r.json()


def _with_field(field):
    schema = json.loads(AVSC.read_text())
    schema["fields"].append(field)
    return json.dumps(schema)


def test_registers_the_generated_schema_under_backward(subject):
    result = schema_gate.gate(REGISTRY, subject, AVSC.read_text())

    assert result.compatible
    assert result.registered_version == 1
    assert _versions(subject) == [1]
    config = requests.get(f"{REGISTRY}/config/{subject}", timeout=5).json()
    assert config["compatibilityLevel"] == "BACKWARD"


def test_registering_the_same_schema_again_adds_no_version(subject):
    schema_gate.gate(REGISTRY, subject, AVSC.read_text())
    again = schema_gate.gate(REGISTRY, subject, AVSC.read_text())

    assert again.compatible and again.registered_version == 1
    assert _versions(subject) == [1]


def test_optional_field_with_default_is_accepted(subject):
    schema_gate.gate(REGISTRY, subject, AVSC.read_text())

    added = _with_field({"name": "extra_note", "type": ["null", "string"], "default": None})
    result = schema_gate.gate(REGISTRY, subject, added)

    assert result.compatible
    assert result.registered_version == 2
    assert _versions(subject) == [1, 2]


def test_required_field_without_default_is_rejected(subject):
    schema_gate.gate(REGISTRY, subject, AVSC.read_text())

    result = schema_gate.gate(
        REGISTRY, subject, _with_field({"name": "extra_note", "type": "string"})
    )

    assert not result.compatible
    assert result.registered_version is None
    assert result.messages, "the registry's reasons should be passed on"
    assert _versions(subject) == [1]


def test_check_only_registers_nothing(subject):
    result = schema_gate.gate(REGISTRY, subject, AVSC.read_text(), register=False)

    assert result.compatible
    assert result.registered_version is None
    assert _versions(subject) == []


def test_cli_registers_and_exits_zero(subject, capsys):
    rc = schema_gate.main(["--registry", REGISTRY, "--subject", subject])

    assert rc == 0
    assert "version 1" in capsys.readouterr().out
    assert _versions(subject) == [1]


def test_drifted_schema_is_refused_before_any_registry_call(tmp_path, capsys):
    edited = json.loads(AVSC.read_text())
    edited["fields"][0]["doc"] = "hand edited"
    path = tmp_path / "bus-positions.avsc"
    path.write_text(json.dumps(edited, indent=2) + "\n")

    # Nothing listens on port 9: had the gate called the registry it would have failed
    # with the unreachable-registry exit code (3), not the drift one (2).
    rc = schema_gate.main(["--schema", str(path), "--registry", "http://127.0.0.1:9"])

    assert rc == 2
    assert "drifted from contract" in capsys.readouterr().out
