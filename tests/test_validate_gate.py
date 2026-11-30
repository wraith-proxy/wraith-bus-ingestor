"""validate.py in gate mode (--marts given, as build.sh and cutover.sh do) must fail
when nothing was checked; a bare run keeps degrading to a skip (CI has no engines).

No live QuestDB or warehouse: QuestDB points at a closed port, marts at tmp files."""

import importlib.util
import shutil
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("validate", ROOT / "contracts" / "validate.py")
validate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validate)

DEAD_QUESTDB = "http://127.0.0.1:1"
POSITIONS = str(ROOT / "contracts" / "bus-positions.odcs.yaml")


def _run(monkeypatch, tmp_path, *args):
    monkeypatch.setattr(validate, "DEFAULT_MARTS", str(tmp_path / "no-default.duckdb"))
    monkeypatch.setattr(validate, "DEFAULT_GTFS", None)
    monkeypatch.setattr(
        sys, "argv", ["validate.py", "--questdb", DEAD_QUESTDB, "--no-ontology", *args]
    )
    return validate.main()


def test_gate_mode_missing_marts_and_no_questdb_fails(monkeypatch, tmp_path, capsys):
    rc = _run(
        monkeypatch, tmp_path, "--marts", str(tmp_path / "missing.duckdb"), "--contract", POSITIONS
    )
    assert rc == 1
    assert "nothing" in capsys.readouterr().out.lower()


def test_gate_mode_present_marts_but_every_contract_skipped_fails(monkeypatch, tmp_path, capsys):
    marts = tmp_path / "marts.duckdb"
    duckdb.connect(str(marts)).close()
    # bus-positions needs QuestDB, which is down: the one contract is skipped, 0 checks ran
    rc = _run(monkeypatch, tmp_path, "--marts", str(marts), "--contract", POSITIONS)
    assert rc == 1
    assert "nothing" in capsys.readouterr().out.lower()


def test_bare_run_with_no_engines_still_skips_cleanly(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path) == 0


def test_nothing_checked_message_names_the_cause(monkeypatch, tmp_path, capsys):
    _run(monkeypatch, tmp_path, "--marts", str(tmp_path / "missing.duckdb"))
    out = capsys.readouterr().out
    assert "marts unavailable" in out


def test_ontology_check_runs_without_any_engine(monkeypatch, tmp_path, capsys):
    """It reads contract YAML only, so CI (no database) still gates on it."""
    monkeypatch.setattr(validate, "DEFAULT_MARTS", str(tmp_path / "no-default.duckdb"))
    monkeypatch.setattr(validate, "DEFAULT_GTFS", None)
    monkeypatch.setattr(sys, "argv", ["validate.py", "--questdb", DEAD_QUESTDB])
    assert validate.main() == 0
    assert "bind to contract columns" in capsys.readouterr().out


def test_ontology_passes_do_not_satisfy_the_gate(monkeypatch, tmp_path, capsys):
    marts = tmp_path / "marts.duckdb"
    duckdb.connect(str(marts)).close()
    monkeypatch.setattr(validate, "DEFAULT_GTFS", None)
    argv = ["validate.py", "--questdb", DEAD_QUESTDB, "--marts", str(marts)]
    monkeypatch.setattr(sys, "argv", [*argv, "--contract", POSITIONS])
    assert validate.main() == 1
    out = capsys.readouterr().out
    assert "bind to contract columns" in out and "nothing checked" in out


def test_no_ontology_skips_the_ontology_check(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path) == 0
    assert "bind to contract columns" not in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--ontology", "--mapping", "--sidecar", "--ossie"])
def test_missing_ontology_file_fails_without_a_traceback(monkeypatch, tmp_path, capsys, flag):
    monkeypatch.setattr(validate, "DEFAULT_MARTS", str(tmp_path / "no-default.duckdb"))
    monkeypatch.setattr(validate, "DEFAULT_GTFS", None)
    argv = ["validate.py", "--questdb", DEAD_QUESTDB, flag, str(tmp_path / "gone.yaml")]
    monkeypatch.setattr(sys, "argv", argv)
    assert validate.main() == 1
    assert "gone.yaml" in capsys.readouterr().out


def _contracts_copy(monkeypatch, tmp_path, name, text):
    """Point validate at a copy of contracts/ in which file `name` holds `text`."""
    copy = tmp_path / "contracts"
    shutil.copytree(ROOT / "contracts", copy, ignore=shutil.ignore_patterns("__pycache__"))
    (copy / name).write_text(text)
    monkeypatch.setattr(validate, "HERE", str(copy))
    monkeypatch.setattr(validate, "DEFAULT_MARTS", str(tmp_path / "no-default.duckdb"))
    monkeypatch.setattr(validate, "DEFAULT_GTFS", None)
    return copy


def test_broken_gtfs_contract_does_not_fail_the_marts_gate(monkeypatch, tmp_path, capsys):
    """build.sh and cutover.sh gate on positions and marts: GTFS has its own refresh."""
    copy = _contracts_copy(monkeypatch, tmp_path, "gtfs-timetable.odcs.yaml", "- broken\n")
    # the live obligations of the two selected contracts are not under test here
    monkeypatch.setattr(
        validate, "validate_contract", lambda path, engines, res: res.ok(Path(path).name)
    )
    marts = tmp_path / "marts.duckdb"
    duckdb.connect(str(marts)).close()
    argv = ["validate.py", "--questdb", DEAD_QUESTDB, "--marts", str(marts)]
    for name in ("bus-positions.odcs.yaml", "bus-marts.odcs.yaml"):
        argv += ["--contract", str(copy / name)]
    monkeypatch.setattr(sys, "argv", argv)
    assert validate.main() == 0
    out = capsys.readouterr().out
    assert "bind to contract columns" in out and "'gtfs' is not selected" in out


MALFORMED_CONTRACTS = {
    "empty file": "",
    "list root": "- a\n",
    "schema null": "schema:\n",
    "property without name": "schema: [{name: t, properties: [{logicalType: string}]}]\n",
    "enum of plain strings": "schema: [{name: t, properties: [{name: p, enum: [a, b]}]}]\n",
}


@pytest.mark.parametrize("case", MALFORMED_CONTRACTS)
def test_malformed_contract_fails_without_a_traceback(monkeypatch, tmp_path, capsys, case):
    name = "bus-marts.odcs.yaml"
    _contracts_copy(monkeypatch, tmp_path, name, MALFORMED_CONTRACTS[case])
    monkeypatch.setattr(sys, "argv", ["validate.py", "--questdb", DEAD_QUESTDB])
    assert validate.main() == 1
    assert f"- {name}" in capsys.readouterr().out
