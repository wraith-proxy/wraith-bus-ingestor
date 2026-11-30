"""Seam A: produce-stage dead letters stay bounded, with QuestDB faked by a local HTTP server.

The ingestor's poll loop waits for publish(), and publish() records its dead letters, so
the dead-letter table is created once per process (not once per poll) and every QuestDB
call at this stage is short. The broker side is a stub: produce() and poll() only.
"""

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from deadletter import CONSUME, CORRUPT_BYTES, PRODUCE, SERIALISE_FAILED, DeadLetter, DeadLetters

ROW = {"bus_id": "T1", "operator": "TEST", "recorded_at": None}


class StubProducer:
    def __init__(self):
        self.produced = []

    def produce(self, topic, **kwargs):
        self.produced.append((topic, kwargs))

    def poll(self, timeout):
        return 0

    def flush(self, timeout):
        return 0


class FakeQuestDB:
    """Answers /exec and /write, recording each request; exec_status sets /exec's answer."""

    def __init__(self):
        self.requests = []
        self.exec_status = 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                fake.requests.append(("exec", parse_qs(url.query)["query"][0]))
                self._answer(fake.exec_status)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.requests.append(("write", body.decode()))
                self._answer(204)

            def _answer(self, status):
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def kinds(self):
        return [kind if kind == "write" else query.split()[0] for kind, query in self.requests]

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def questdb():
    fake = FakeQuestDB()
    yield fake
    fake.close()


def _letter():
    return DeadLetter.produced(ROW, "bus-positions", SERIALISE_FAILED, ValueError("no time"))


def test_the_table_is_created_once_per_process_not_once_per_poll(questdb):
    letters = DeadLetters(PRODUCE, StubProducer(), questdb.url)

    letters.record([_letter()])
    letters.record([_letter()])

    assert questdb.kinds() == ["CREATE", "ALTER", "write", "write"]


def test_a_failed_creation_is_tried_again_on_the_next_dead_letter(questdb):
    letters = DeadLetters(PRODUCE, StubProducer(), questdb.url)
    questdb.exec_status = 500

    letters.record([_letter()])  # best effort: logged, never raised
    questdb.exec_status = 200
    letters.record([_letter()])
    letters.record([_letter()])

    assert questdb.kinds() == ["CREATE", "CREATE", "ALTER", "write", "write"]


def test_a_hung_questdb_costs_the_produce_stage_a_bounded_wait():
    with socket.socket() as hung:  # accepts connections, never answers
        hung.bind(("127.0.0.1", 0))
        hung.listen(16)
        letters = DeadLetters(PRODUCE, StubProducer(), f"http://127.0.0.1:{hung.getsockname()[1]}")

        started = time.monotonic()
        letters.record([_letter()])
        elapsed = time.monotonic() - started

    assert elapsed < 3.0, f"recording took {elapsed:.1f}s against a hung QuestDB"


def test_free_text_from_outside_never_breaks_the_dead_letters_ilp_line(questdb):
    # A garbage record's key and an exception message are arbitrary text: a newline would
    # end the ILP row early, and QuestDB's 400 would jam the consume stage.
    letters = DeadLetters(CONSUME, StubProducer(), questdb.url, table="dl")
    letter = DeadLetter(
        CORRUPT_BYTES,
        ValueError('line one\nline "two"'),
        b"garbage",
        b"OP\nX\\:B1",
        "OP\nX\\",
        "B1",
        "t",
        partition=0,
        offset=7,
    )

    letters.record([letter])

    (body,) = [query for kind, query in questdb.requests if kind == "write"]
    assert body == (
        "dl,stage=consume,reason=corrupt_bytes,operator=OP_X_,bus_id=B1,topic=t "
        'detail="ValueError: line one line \\"two\\"",kafka_partition=0i,kafka_offset=7i\n'
    )
