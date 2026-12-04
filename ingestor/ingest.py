"""Poll the BODS SIRI-VM feed and write vehicle positions to QuestDB over ILP/HTTP.

This is the long-running ghost-ingestor process. It only appends rows to
bus_positions; it must never read back from, alter or delete anything in
QuestDB, and it must never log the BODS API key.

After each QuestDB post the same rows are handed to the stream publisher
(ingestor/stream.py, ADR-0012), so publishing can never fail or reorder the
QuestDB write; in the worst case (registry or QuestDB hung) it adds a few
seconds to a poll. It is a no-op when KAFKA_BOOTSTRAP is unset. A row the
stream cannot serialise becomes a produce-stage dead letter
(ingestor/deadletter.py); the direct write is unaffected.

Each Position report is written once (ADR-0014): a vehicle (operator plus bus
id) still carrying the recorded_at it had in the previous poll is a repeat and
is dropped before both the QuestDB write and the publish. The last-seen state
is the previous feed only, held in main(), so a restart needs no persisted
state and no read from QuestDB. A vehicle that leaves the feed and returns with
the same recorded_at is written again.

Environment:
    BODS_API_KEY: BODS API key (required).
    QUESTDB_URL: QuestDB HTTP base URL (required).
    KAFKA_BOOTSTRAP, SCHEMA_REGISTRY_URL, STREAM_TOPIC: see ingestor/stream.py.
    STREAM_DLQ_TOPIC, STREAM_DLQ_TABLE: see ingestor/deadletter.py.
"""

import logging
import os
import signal
import sys
import threading
import xml.etree.ElementTree as ET

import requests
from positions import NS, from_activity, record_key, to_ilp
from stream import Publisher, quiet_http_logs

API_KEY = os.environ["BODS_API_KEY"]


class Redacting(logging.Formatter):
    """Formats as usual, then masks the BODS key wherever it appears.

    The key rides in the feed URL, and a failed fetch's traceback quotes that URL (#132).
    Masked by value on the whole formatted line, so no library's way of printing the URL
    can get around it.
    """

    def format(self, record):
        """The usual line, traceback included, with every copy of the key as `***`."""
        text = super().format(record)
        return text.replace(API_KEY, "***") if API_KEY else text


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(Redacting("%(asctime)s %(levelname)s %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler])
quiet_http_logs()

# Mainland Great Britain. Excludes Northern Ireland (not in BODS anyway),
# Isle of Man and the Channel Islands (not part of the UK, not in BODS),
# Orkney, Shetland, the Outer Hebrides and the Scillies (a rectangular bbox
# can't carve out an enclave, so Isle of Wight -- hard against the mainland
# south coast -- still sneaks in; measured at 129 vehicles out of 24,536
# GB-wide, i.e. all the excluded islands combined cost 0.5% of the feed).
BBOX = "-6.3,49.9,1.8,58.75"
AVL_URL = f"https://data.bus-data.dft.gov.uk/api/v1/datafeed/?api_key={API_KEY}&boundingBox={BBOX}"
# ILP over HTTP lives on the REST port (/write); 9009 is the raw TCP socket
QUESTDB_ILP_URL = os.environ["QUESTDB_URL"] + "/write"


def fresh(rows, seen):
    """Split a poll's rows into new reports, dropping repeats of the previous poll.

    Args:
        rows: This poll's Position report rows.
        seen: The previous poll's state: record key to recorded_at.

    Returns:
        (new rows, number of repeats dropped, this poll's state). The state covers every
        vehicle in this feed that carries a recorded_at; a row without one is always new.
    """
    new, now = [], {}
    for row in rows:
        key, at = record_key(row), row["recorded_at"]
        if at is not None:
            now[key] = at
            if seen.get(key) == at:
                continue
        new.append(row)
    return new, len(rows) - len(new), now


def ingest(publisher, seen):
    """Poll the feed once, writing only the reports new since the previous poll.

    Args:
        publisher: Stream publisher (stream.Publisher), handed the new rows only
            after the QuestDB post, so it can never fail or reorder that write
            (at worst it adds a few seconds to the poll).
        seen: The last-seen state the previous call returned ({} on the first poll).

    Returns:
        (succeeded, state for the next poll). succeeded is True on success (an empty or
        unchanged feed still counts), False on a failure that should count toward the
        backoff in main(). The state advances only when the new rows reached QuestDB
        (or there were none), so a failed post is retried on the next poll.
    """
    try:
        response = requests.get(AVL_URL, timeout=60)
        if response.status_code != 200:
            logging.info("Fetch failed with status: %s", response.status_code)
            return False, seen

        root = ET.fromstring(response.content)
        rows = []
        for v in root.findall(".//siri:VehicleActivity", NS):
            try:
                rows.append(from_activity(v))
            except (AttributeError, TypeError, ValueError):
                continue

        if not rows:
            logging.info("Feed returned no vehicles")
            return True, {}

        new, repeats, now = fresh(rows, seen)
        status = "skipped"
        if new:
            r = requests.post(QUESTDB_ILP_URL, data="\n".join(map(to_ilp, new)) + "\n", timeout=10)
            status = r.status_code
        logging.info(
            "Ingested %d new reports, skipped %d repeats (questdb %s)", len(new), repeats, status
        )
        if new and not r.ok:
            # Not published and not remembered: the next poll posts these again, and the
            # stream gets them once, after the post that goes through.
            return True, seen
        if new:
            try:
                publisher.publish(new)
            except Exception:
                # publish() never raises by contract; if a bug ever makes it, the poll still
                # succeeded, so it must not count toward the backoff and slow the live write.
                logging.exception("Stream publish raised; the QuestDB write above stands")
        return True, now

    except Exception:
        logging.exception("Ingest failed")
        return False, seen


# Nominal poll rate stays 60s. On consecutive failures back off (doubling)
# up to a ~15 minute ceiling so a dead upstream doesn't get hammered every
# 60s; the first success resets straight back to 60s.
POLL_S = 60
MAX_BACKOFF_S = 15 * 60


def main():
    """Run the poll loop until SIGTERM or SIGINT, backing off on failures."""
    stop = threading.Event()

    def handle_signal(signum, frame):
        stop.set()

    # So `docker stop` (SIGTERM) exits cleanly within the grace period
    # instead of blocking in the wait and getting SIGKILLed.
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    publisher = Publisher.from_env()
    consecutive_failures = 0
    seen = {}  # the previous feed's record key -> recorded_at; replaced every poll
    while not stop.is_set():
        ok, seen = ingest(publisher, seen)
        if ok:
            consecutive_failures = 0
            interval = POLL_S
        else:
            consecutive_failures += 1
            interval = min(POLL_S * (2**consecutive_failures), MAX_BACKOFF_S)
        # Event.wait (not time.sleep) so a signal during the wait returns
        # immediately instead of only being noticed on the next wake.
        stop.wait(interval)
    # Short: whatever is still queued is a side channel's loss, and docker stop's
    # grace period is 10 s.
    publisher.close(timeout=5)


if __name__ == "__main__":
    main()
