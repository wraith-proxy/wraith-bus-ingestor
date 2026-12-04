"""Seam A: one ingest() poll, with BODS and QuestDB replaced at the HTTP boundary.

The stream is a side channel: whatever the publisher does, a poll whose QuestDB post went
through is a successful poll (no backoff, no slower live write).

Successive polls drop repeats (#115): a report is written and published once, on the first
poll that sees its vehicle carry that recorded_at.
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


class CapturingPublisher:
    def __init__(self):
        self.published = []

    def publish(self, rows):
        self.published.extend((r["operator"], r["bus_id"]) for r in rows)


def written(posts):
    """(operator, bus_id) of every posted ILP line, in order."""
    out = []
    for body in posts:
        for line in body.splitlines():
            tags = dict(t.split("=", 1) for t in line.split(" ", 1)[0].split(",")[1:])
            out.append((tags["operator"], tags["bus_id"]))
    return out


T1, T2 = ("TEST", "T1"), ("TEST", "T2")
AT, LATER = "2026-11-29T10:15:30+00:00", "2026-11-29T10:16:00+00:00"


def test_the_first_poll_writes_everything_and_an_unchanged_second_writes_nothing(poll):
    pub = CapturingPublisher()
    body = feed(activity("T1"), activity("T2"))

    ok, posts = poll(body, pub)
    assert ok is True
    assert written(posts) == pub.published == [T1, T2]

    pub.published.clear()
    ok, posts = poll(body, pub)
    assert ok is True  # still a successful poll: no backoff
    assert posts == []
    assert pub.published == []


def test_a_line_break_in_one_vehicle_does_not_split_the_batch(poll):
    # #107: one bad field used to split its ILP line, so QuestDB rejected the whole poll.
    pub = CapturingPublisher()

    ok, posts = poll(feed(activity("T1", operator="TE\nST"), activity("T2")), pub)

    assert ok is True
    assert written(posts) == [("TE_ST", "T1"), T2]


def test_a_vehicle_whose_recorded_at_advances_is_written_on_that_poll(poll):
    pub = CapturingPublisher()
    poll(feed(activity("T1", recorded_at=AT), activity("T2", recorded_at=AT)), pub)
    pub.published.clear()

    _, posts = poll(feed(activity("T1", recorded_at=LATER), activity("T2", recorded_at=AT)), pub)

    assert written(posts) == pub.published == [T1]


def test_the_same_bus_id_under_two_operators_is_judged_separately(poll):
    pub = CapturingPublisher()
    poll(feed(activity("T1", operator="A", recorded_at=AT)), pub)
    pub.published.clear()

    _, posts = poll(
        feed(
            activity("T1", operator="A", recorded_at=AT),
            activity("T1", operator="B", recorded_at=AT),
        ),
        pub,
    )

    assert written(posts) == pub.published == [("B", "T1")]


def test_a_report_with_no_recorded_at_is_written_on_every_poll(poll):
    pub = CapturingPublisher()
    body = feed(activity("T1", recorded_at=None))

    _, first = poll(body, pub)
    _, second = poll(body, pub)

    assert written(first) == written(second) == [T1]
    assert pub.published == [T1, T1]


def test_a_failed_questdb_post_does_not_advance_the_state(poll):
    pub = CapturingPublisher()
    body = feed(activity("T1"))

    poll(body, pub, post_status=500)
    _, posts = poll(body, pub)

    assert written(posts) == [T1]  # retried
    assert pub.published == [T1]  # published once, after the post that went through


def test_a_vehicle_that_leaves_and_returns_with_the_same_recorded_at_is_written_again(poll):
    """The documented bound: state is only the previous poll's feed."""
    pub = CapturingPublisher()
    poll(feed(activity("T1"), activity("T2")), pub)
    poll(feed(activity("T2")), pub)
    pub.published.clear()

    _, posts = poll(feed(activity("T1"), activity("T2")), pub)

    assert written(posts) == pub.published == [T1]


def test_the_log_line_counts_new_reports_and_skipped_repeats(poll, caplog):
    caplog.set_level(logging.INFO)
    pub = CapturingPublisher()
    poll(feed(activity("T1")), pub)
    caplog.clear()

    poll(feed(activity("T1"), activity("T2")), pub)

    assert "Ingested 1 new reports, skipped 1 repeats (questdb 204)" in caplog.messages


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
        assert ingest.ingest(publisher, {})[0] is True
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


def test_a_failed_fetch_never_logs_the_api_key():
    """The key rides in the feed URL, and a failed fetch's traceback quotes that URL (#132).

    A subprocess, because ingest configures the root logger on import and pytest's own
    handlers would make that a no-op in-process.
    """
    script = textwrap.dedent(
        """
        import ingest

        class Unreachable:
            def get(self, url, timeout):
                raise ConnectionError(f"Max retries exceeded with url: {url}")

        ingest.requests = Unreachable()
        assert ingest.ingest(ingest.Publisher.from_env({}), {})[0] is False
        """
    )
    env = dict(os.environ, BODS_API_KEY="k3y-in-the-url", QUESTDB_URL="http://questdb.invalid")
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
    assert "Ingest failed" in r.stdout
    assert "Traceback (most recent call last)" in r.stdout
    assert "ConnectionError: Max retries exceeded" in r.stdout
    assert "api_key=***&boundingBox" in r.stdout
    assert "k3y-in-the-url" not in r.stdout + r.stderr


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
