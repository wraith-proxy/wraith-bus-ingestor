"""Seam A: one ingest() poll, with BODS and QuestDB replaced at the HTTP boundary.

The stream is a side channel: whatever the publisher does, a poll whose QuestDB post went
through is a successful poll (no backoff, no slower live write).
"""

import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from conftest import activity, feed

HERE = Path(__file__).resolve().parent


class BrokenPublisher:
    def publish(self, rows):
        raise RuntimeError("a bug in the publisher")


def test_a_publisher_that_raises_cannot_fail_a_poll_whose_questdb_post_went_through(poll, caplog):
    caplog.set_level(logging.ERROR)

    ok, posts = poll(feed(activity()), BrokenPublisher())

    assert ok is True
    assert len(posts) == 1
    assert posts[0].startswith("bus_positions,bus_id=T1,line=X5,operator=TEST ")
    logged = [r.exc_info[1] for r in caplog.records if r.exc_info]
    assert [str(e) for e in logged] == ["a bug in the publisher"]


def test_without_the_stream_extra_the_ingestor_imports_and_polls_as_before():
    """Story 1: with KAFKA_BOOTSTRAP unset, ingest.py needs nothing beyond the base deps."""
    script = textwrap.dedent(
        """
        import sys
        sys.modules["confluent_kafka"] = None  # as if the `stream` extra were not installed
        import ingest
        from conftest import FakeHttp, activity, feed

        publisher = ingest.Publisher.from_env({})
        http = FakeHttp(feed(activity()))
        ingest.requests = http
        assert not publisher.enabled
        assert ingest.ingest(publisher) is True
        assert http.posts[0].startswith("bus_positions,bus_id=T1,line=X5,operator=TEST ")
        """
    )
    env = dict(os.environ, BODS_API_KEY="not-a-key", QUESTDB_URL="http://questdb.invalid")
    env.pop("KAFKA_BOOTSTRAP", None)
    r = subprocess.run(
        [sys.executable, "-c", script],
        cwd=HERE,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert r.returncode == 0, r.stderr


def test_the_image_ships_every_ingestor_module():
    """The Dockerfile names its modules (no wildcard), so a new one must be added there."""
    copy = next(
        line
        for line in (HERE / "Dockerfile").read_text().splitlines()
        if line.startswith("COPY ingestor/")
    )
    modules = {
        p.name
        for p in HERE.glob("*.py")
        if not p.name.startswith("test_") and p.name != "conftest.py"
    }
    assert {Path(src).name for src in copy.split()[1:-1]} == modules
