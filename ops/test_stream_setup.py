"""ops/stream_setup.sh guards: its failure path, proven without a broker.

The happy path needs a running Redpanda and is exercised by hand (see docs/operations.md);
these pin the verdict: a missing container fails loudly, with a FAIL line, a non-zero exit
and a log, and an unknown argument is a usage error.
"""

import os
import subprocess
import uuid
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "stream_setup.sh"


def _run(tmp_path, *args, **extra_env):
    env = dict(os.environ, LOG_ROOT=str(tmp_path), WAIT_SECONDS="2", **extra_env)
    return subprocess.run(
        [str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
    )


def test_check_against_a_missing_container_fails(tmp_path):
    name = f"no-such-redpanda-{uuid.uuid4().hex[:8]}"
    r = _run(tmp_path, "--check", REDPANDA_CONTAINER=name)

    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "FAIL" in out and name in out, out
    logs = list(tmp_path.glob("stream-setup-*/setup.log"))
    assert len(logs) == 1 and "FAIL" in logs[0].read_text()


def test_unknown_argument_is_a_usage_error(tmp_path):
    r = _run(tmp_path, "--bogus")

    assert r.returncode == 2
    assert "usage" in (r.stdout + r.stderr)
