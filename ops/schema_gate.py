"""The manual register gate: the only way a schema reaches the stream's registry subject.

The producer never auto-registers (ADR-0012), so a schema change goes live only through
here, in this order:

1. the schema file must still match the contract it is generated from
   (`contracts/avsc.py check`); a drifted file is refused before any registry call;
2. the subject is set to BACKWARD, so a consumer on the new schema can read every
   record already on the topic; `--check-only` writes nothing, so it instead reads the
   subject's level and refuses one that is not BACKWARD (a registering run sets it);
3. when the subject already has versions, the registry checks the new schema against
   the latest one; an incompatible schema is refused and nothing is registered;
4. unless `--check-only`, the schema is registered (an identical one is a no-op that
   returns the existing version).

    python3 ops/schema_gate.py                # check, then register
    python3 ops/schema_gate.py --check-only   # check, write nothing to the registry

Exit codes: 0 compatible (and registered), 1 incompatible (or, with --check-only, the
subject not BACKWARD), 2 schema drifted from its contract, 3 registry unreachable or
erroring.
"""

import argparse
import importlib.util
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = "http://127.0.0.1:18081"
DEFAULT_SUBJECT = "bus-positions-value"
DEFAULT_SCHEMA = ROOT / "contracts" / "bus-positions.avsc"
COMPATIBILITY = "BACKWARD"
TIMEOUT_S = 10
_CONTENT_TYPE = "application/vnd.schemaregistry.v1+json"

# contracts/ is not a package and holds other generic names (validate, policy), so the
# generator is loaded by path rather than by putting contracts/ on sys.path.
_SPEC = importlib.util.spec_from_file_location("avsc", ROOT / "contracts" / "avsc.py")
avsc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(avsc)


@dataclass
class GateResult:
    """What the gate decided for one schema.

    Attributes:
        compatible: True when the registry accepts the schema under BACKWARD (always
            True for a subject's first version).
        registered_version: The subject version now holding the schema, or None when
            nothing was registered (incompatible, or a check-only run).
        messages: Human-readable lines: the registry's reasons on a refusal, the
            schema id and version on a registration.
    """

    compatible: bool
    registered_version: int | None
    messages: list[str] = field(default_factory=list)


def _call(method, url, body=None):
    return requests.request(
        method,
        url,
        data=None if body is None else json.dumps(body),
        headers={"Content-Type": _CONTENT_TYPE, "Accept": _CONTENT_TYPE},
        timeout=TIMEOUT_S,
    )


def _ok(r):
    r.raise_for_status()
    return r.json()


def _subject_level(base, subject):
    r = _call("GET", f"{base}/config/{subject}")
    if r.status_code == 404:  # no level of its own (yet): not one the gate has set
        return None
    return _ok(r)["compatibilityLevel"]


def _has_versions(base, subject):
    r = _call("GET", f"{base}/subjects/{subject}/versions")
    if r.status_code == 404:  # no such subject yet: its first schema has nothing to break
        return False
    return bool(_ok(r))


def gate(registry_url, subject, schema_str, *, register=True):
    """Set BACKWARD on a subject, check a schema against it, and register it.

    Checks only compatibility; the contract-drift check belongs to the schema file and
    runs in main() before this is ever called.

    Args:
        registry_url: Base URL of the schema registry.
        subject: Registry subject, e.g. "bus-positions-value".
        schema_str: The Avro schema as JSON text.
        register: False to check only: nothing is written to the registry, and a subject
            whose own level is not BACKWARD is refused instead of set.

    Returns:
        The gate's decision. Nothing is registered when it is incompatible.

    Raises:
        requests.RequestException: The registry is unreachable or answers with an error
            other than "no such subject".
    """
    base = registry_url.rstrip("/")
    body = {"schema": schema_str, "schemaType": "AVRO"}
    if register:
        _ok(_call("PUT", f"{base}/config/{subject}", {"compatibility": COMPATIBILITY}))
    else:
        level = _subject_level(base, subject)
        if level != COMPATIBILITY:
            return GateResult(
                False,
                None,
                [
                    f"{subject} compatibility is {level or 'not set'}, want {COMPATIBILITY} "
                    "(a registering run sets it)"
                ],
            )

    if _has_versions(base, subject):
        url = f"{base}/compatibility/subjects/{subject}/versions/latest?verbose=true"
        verdict = _ok(_call("POST", url, body))
        if not verdict.get("is_compatible"):
            return GateResult(False, None, list(verdict.get("messages") or ["incompatible"]))

    if not register:
        return GateResult(True, None, [f"compatible with {subject} ({COMPATIBILITY})"])

    schema_id = _ok(_call("POST", f"{base}/subjects/{subject}/versions", body))["id"]
    # Registering returns only the id; looking the schema up names the version it holds.
    version = _ok(_call("POST", f"{base}/subjects/{subject}", body))["version"]
    return GateResult(True, version, [f"registered {subject}: id {schema_id}, version {version}"])


def main(argv):
    """Command-line entry point: drift check, then gate().

    Args:
        argv: Command-line arguments, without the program name.

    Returns:
        Process exit code: 0 compatible, 1 incompatible (or, check-only, the subject not
        BACKWARD), 2 drifted from the contract, 3 registry unreachable or erroring.
    """
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check-only", action="store_true", help="check, write nothing")
    ap.add_argument("--registry", default=os.environ.get("SCHEMA_REGISTRY_URL", DEFAULT_REGISTRY))
    ap.add_argument("--subject", default=DEFAULT_SUBJECT)
    ap.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    args = ap.parse_args(argv)

    problems = avsc.check(ROOT / avsc.SOURCE, args.schema)
    if problems:
        print("schema drifted from contract, run avsc.py run")
        for problem in problems:
            print(problem)
        return 2

    try:
        result = gate(
            args.registry, args.subject, args.schema.read_text(), register=not args.check_only
        )
    except requests.RequestException as exc:
        print(f"registry error at {args.registry}: {exc}")
        return 3
    for message in result.messages:
        print(message)
    if not result.compatible:
        print(f"refused for {args.subject}; nothing registered")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
