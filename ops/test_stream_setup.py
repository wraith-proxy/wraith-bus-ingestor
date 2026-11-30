"""ops/stream_setup.sh guards: its failure paths, proven without a broker.

The happy path needs a running Redpanda and is exercised by hand (see docs/operations.md);
these pin the verdict: a missing container fails loudly, with a FAIL line, a non-zero exit
and a log; a cluster setting the broker will not take (or will not keep) fails the same
way; and an unknown argument is a usage error.

The cluster-config cases run the script against a fake ``docker`` on PATH: the container
"runs" and is "healthy", but ``rpk cluster config`` misbehaves as each case says.
"""

import json
import os
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "stream_setup.sh"

# A stand-in for the docker CLI. FAKE_RPK_SET=fail makes every `rpk cluster config set`
# exit 1; otherwise it "succeeds" but changes nothing, so the read back still sees the
# broker's defaults (FAKE_RPK_GET), as a broker silently ignoring the setting would.
FAKE_DOCKER = r"""#!/usr/bin/env bash
case "$1" in
  inspect) echo true; exit 0 ;;
  exec) shift 2 ;;
  *) exit 1 ;;
esac
[[ "$1" == rpk ]] || exit 1
shift
case "$*" in
  "cluster health"*) exit 0 ;;
  "cluster config set"*)
    [[ "${FAKE_RPK_SET:-}" == fail ]] && { echo 'unknown property' >&2; exit 1; }
    exit 0 ;;
  "cluster config get enable_consumer_group_metrics") printf -- '- group\n- partition\n' ;;
  "cluster config get consumer_group_lag_collection_interval_sec") echo 60 ;;
  "cluster config get auto_create_topics_enabled") echo true ;;
  *) exit 1 ;;
esac
"""


class RecordingRegistry:
    """A schema registry stand-in where bus-positions-value is set up: BACKWARD, one version,
    any schema compatible. It records every request, so a test can see what was written."""

    SUBJECT = "bus-positions-value"

    def __init__(self):
        self.requests = []
        fake = self
        answers = {
            ("GET", f"/config/{self.SUBJECT}"): {"compatibilityLevel": "BACKWARD"},
            ("GET", f"/subjects/{self.SUBJECT}/versions"): [1],
            ("POST", f"/compatibility/subjects/{self.SUBJECT}/versions/latest"): {
                "is_compatible": True
            },
            ("GET", "/subjects"): [self.SUBJECT],
        }

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                path = self.path.split("?")[0]
                fake.requests.append((self.command, path))
                body = json.dumps(answers.get((self.command, path), {})).encode()
                self.send_response(200 if (self.command, path) in answers else 500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def _run(tmp_path, *args, **extra_env):
    env = dict(os.environ, LOG_ROOT=str(tmp_path), WAIT_SECONDS="2", **extra_env)
    return subprocess.run(
        [str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
    )


def _with_fake_docker(tmp_path, *args, **extra_env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    # By default a closed port: the registry stages fail fast instead of waiting on a timeout.
    extra_env.setdefault("SCHEMA_REGISTRY_URL", "http://127.0.0.1:9")
    return _run(
        tmp_path,
        *args,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        REDPANDA_CONTAINER="fake-redpanda",
        **extra_env,
    )


def _fail_lines(out):
    return [line for line in out.splitlines() if " FAIL " in line]


def test_check_against_a_missing_container_fails(tmp_path):
    name = f"no-such-redpanda-{uuid.uuid4().hex[:8]}"
    r = _run(tmp_path, "--check", REDPANDA_CONTAINER=name)

    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "FAIL" in out and name in out, out
    logs = list(tmp_path.glob("stream-setup-*/setup.log"))
    assert len(logs) == 1 and "FAIL" in logs[0].read_text()


@pytest.mark.parametrize("set_behaviour", ["fail", "ignored"])
def test_a_cluster_setting_that_does_not_take_fails(tmp_path, set_behaviour):
    r = _with_fake_docker(tmp_path, FAKE_RPK_SET=set_behaviour)

    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    fails = " ".join(_fail_lines(out))
    # Both settings the fake broker refuses are named; the one already right is not.
    assert "enable_consumer_group_metrics" in fails, out
    assert "auto_create_topics_enabled" in fails, out
    assert "consumer_group_lag_collection_interval_sec" not in fails, out


def test_check_reports_cluster_drift_without_setting_anything(tmp_path):
    # --check must never write: a set that would fail is never reached, and drift is a
    # WARN naming the value a real run would set.
    r = _with_fake_docker(tmp_path, "--check", FAKE_RPK_SET="fail")

    out = r.stdout + r.stderr
    assert "enable_consumer_group_metrics" not in " ".join(_fail_lines(out)), out
    assert "WARN enable_consumer_group_metrics=group,partition" in out, out
    assert "a real run sets group,partition,consumer_lag" in out, out


def test_check_runs_the_gate_without_writing_to_the_registry(tmp_path):
    registry = RecordingRegistry()
    try:
        r = _with_fake_docker(tmp_path, "--check", SCHEMA_REGISTRY_URL=registry.url)
    finally:
        registry.close()

    out = r.stdout + r.stderr
    assert any(" OK " in line and "gate passed" in line for line in out.splitlines()), out
    reads = {("GET", f"/config/{RecordingRegistry.SUBJECT}"), ("GET", "/subjects")}
    assert reads <= set(registry.requests), registry.requests
    writes = [
        (method, path)
        for method, path in registry.requests
        if method in ("PUT", "DELETE") or (method == "POST" and "/compatibility/" not in path)
    ]
    assert writes == [], "--check must write nothing to the registry"


def test_unknown_argument_is_a_usage_error(tmp_path):
    r = _run(tmp_path, "--bogus")

    assert r.returncode == 2
    assert "usage" in (r.stdout + r.stderr)
