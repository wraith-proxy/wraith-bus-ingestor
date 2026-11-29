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
from positions import NS, from_activity, to_ilp
from stream import Publisher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
# The schema registry client logs every HTTP request at INFO.
for _name in ("httpx", "httpx2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

API_KEY = os.environ["BODS_API_KEY"]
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


def ingest(publisher):
    """Poll the feed once and return whether it succeeded.

    Returns True on success (an empty feed still counts), False on a
    failure that should count toward the backoff in main().

    Args:
        publisher: Stream publisher (stream.Publisher), handed the rows only
            after the QuestDB post, so it can never fail or reorder that write
            (at worst it adds a few seconds to the poll).

    Returns:
        True when the poll succeeded, False when it failed.
    """
    try:
        response = requests.get(AVL_URL, timeout=60)
        if response.status_code != 200:
            logging.info("Fetch failed with status: %s", response.status_code)
            return False

        root = ET.fromstring(response.content)
        rows = []
        for v in root.findall(".//siri:VehicleActivity", NS):
            try:
                rows.append(from_activity(v))
            except (AttributeError, TypeError, ValueError):
                continue

        if rows:
            r = requests.post(
                QUESTDB_ILP_URL, data="\n".join(map(to_ilp, rows)) + "\n", timeout=10
            )
            logging.info("Ingested %d buses (questdb %s)", len(rows), r.status_code)
            try:
                publisher.publish(rows)
            except Exception:
                # publish() never raises by contract; if a bug ever makes it, the poll still
                # succeeded, so it must not count toward the backoff and slow the live write.
                logging.exception("Stream publish raised; the QuestDB write above stands")
        else:
            logging.info("Feed returned no vehicles")
        return True

    except Exception:
        logging.exception("Ingest failed")
        return False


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
    while not stop.is_set():
        if ingest(publisher):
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
