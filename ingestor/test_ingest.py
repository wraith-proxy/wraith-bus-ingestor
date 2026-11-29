"""Seam A: one ingest() poll, with BODS and QuestDB replaced at the HTTP boundary.

The stream is a side channel: whatever the publisher does, a poll whose QuestDB post went
through is a successful poll (no backoff, no slower live write).
"""

import logging
from pathlib import Path

from conftest import activity, feed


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


def test_the_image_ships_every_ingestor_module():
    """The Dockerfile names its modules (no wildcard), so a new one must be added there."""
    here = Path(__file__).resolve().parent
    copy = next(
        line
        for line in (here / "Dockerfile").read_text().splitlines()
        if line.startswith("COPY ingestor/")
    )
    modules = {
        p.name
        for p in here.glob("*.py")
        if not p.name.startswith("test_") and p.name != "conftest.py"
    }
    assert {Path(src).name for src in copy.split()[1:-1]} == modules
