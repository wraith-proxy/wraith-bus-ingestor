"""dbt unit tests (#117) run in a throwaway sandbox, never against the real warehouse.

The unit tests themselves live in dbt/models/intermediate/_intermediate__unit_tests.yml.
This runs them from bin/run_tests.sh; CI's sandbox step runs them again through its
plain `dbt test`. dbt needs a model's parents to exist to type the fixture rows, so the
parents are built first with --empty (zero rows, schema only).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VENV_DBT = ROOT / ".venv" / "bin" / "dbt"
DBT = str(VENV_DBT) if VENV_DBT.exists() else shutil.which("dbt")


def _dbt(sandbox, *args):
    return subprocess.run(
        [DBT, *args, "--project-dir", str(sandbox), "--profiles-dir", str(sandbox)],
        capture_output=True,
        text=True,
        cwd=sandbox,
    )


@pytest.mark.skipif(DBT is None, reason="dbt not installed here")
def test_segmentation_unit_tests_pass(tmp_path):
    sb = tmp_path / "sb"
    subprocess.run(
        [str(ROOT / "ops" / "dbt_sandbox.sh"), str(sb)], check=True, capture_output=True
    )
    built = _dbt(sb, "run", "--empty", "--select", "+int_journeys_shaped_and_directed")
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr[-2000:]
    r = _dbt(
        sb,
        "test",
        "--select",
        "int_pings_segmented_to_journeys,test_type:unit",
        "int_journeys_shaped_and_directed,test_type:unit",
    )
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS=23" in r.stdout, r.stdout[-2000:]
