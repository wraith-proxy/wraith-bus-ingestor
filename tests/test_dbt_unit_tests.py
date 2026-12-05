"""dbt unit tests (#117) run in a throwaway sandbox, never against the real warehouse.

The unit tests themselves live in dbt/models/intermediate/_intermediate__unit_tests.yml
and dbt/models/marts/_marts__unit_tests.yml. This runs them from bin/run_tests.sh; CI's
sandbox step runs them again through its plain `dbt test`. dbt needs a model's parents to
exist to type the fixture rows, so the parents are built first with --empty (zero rows,
schema only).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VENV_DBT = ROOT / ".venv" / "bin" / "dbt"
DBT = str(VENV_DBT) if VENV_DBT.exists() else shutil.which("dbt")

pytestmark = pytest.mark.skipif(DBT is None, reason="dbt not installed here")


def _dbt(sandbox, *args):
    return subprocess.run(
        [DBT, *args, "--project-dir", str(sandbox), "--profiles-dir", str(sandbox)],
        capture_output=True,
        text=True,
        cwd=sandbox,
    )


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    sb = tmp_path_factory.mktemp("dbt") / "sb"
    subprocess.run(
        [str(ROOT / "ops" / "dbt_sandbox.sh"), str(sb)], check=True, capture_output=True
    )
    built = _dbt(sb, "run", "--empty", "--select", "+line_punctuality", "+eta_model_summary")
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr[-2000:]
    return sb


def test_segmentation_unit_tests_pass(sandbox):
    r = _dbt(
        sandbox,
        "test",
        "--select",
        "int_pings_segmented_to_journeys,test_type:unit",
        "int_journeys_shaped_and_directed,test_type:unit",
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=23" in r.stdout, r.stdout[-2000:]


def test_punctuality_unit_tests_pass(sandbox):
    r = _dbt(
        sandbox,
        "test",
        "--select",
        "int_journey_delays,test_type:unit",
        "line_punctuality,test_type:unit",
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=3 " in r.stdout, r.stdout[-2000:]


def test_line_summary_unit_tests_pass(sandbox):
    r = _dbt(sandbox, "test", "--select", "line_punctuality_summary,test_type:unit")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=4 " in r.stdout, r.stdout[-2000:]


def test_system_summary_unit_tests_pass(sandbox):
    r = _dbt(sandbox, "test", "--select", "system_punctuality_summary,test_type:unit")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=3 " in r.stdout, r.stdout[-2000:]


def test_eta_model_summary_unit_tests_pass(sandbox):
    r = _dbt(sandbox, "test", "--select", "eta_model_summary,test_type:unit")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=2 " in r.stdout, r.stdout[-2000:]
