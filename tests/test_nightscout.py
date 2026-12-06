"""M3-T3 — the Nightscout client: watermark paging, bounded retries, no partial writes.

The stub below is a real pager: it honours ``count`` and ``find[_id][$gt]`` the way the
Nightscout API is documented to, so the tests exercise the client's own loop rather than a
canned list of answers. The fixtures are the checked-in payloads, verbatim — 288 clean-day
rows spanning six pages at 50 rows a page.

What is pinned here:

* every row comes back, once, in ``_id`` order, and the next watermark is the last one;
* a resumed pull asks for ``_id > watermark`` and nothing else;
* transient failures (503, a refused connection) are retried with a fixed backoff and the
  backoff sequence is asserted, not slept;
* the retry budget is finite, a 401 is not retried, and no message contains the token;
* a page that does not parse, a page that repeats an ``_id`` and a page that fails to
  advance all raise — and in every case the caller's writer is never handed a row, because
  rows exist only inside the returned ``FetchResult``;
* the treatments payload is normalised with its event time derived from ``created_at``
  only when that string carries an explicit offset;
* the client never reads the clock, so two pulls over the same input serialise identically.
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from glucoseledger import nightscout
from glucoseledger.authprobe import Response
from glucoseledger.config import SecretConfig
from glucoseledger.nightscout import (
    AuthError,
    NightscoutClient,
    ParseError,
    ProtocolError,
    TransportError,
    parse_entries,
    parse_treatments,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
TREATMENTS = json.loads((FIXTURES / "treatments_sensor_start.json").read_text(encoding="utf-8"))

# Constructed rather than written out, so no token-shaped literal sits in a tracked file.
TOKEN = "5a" * 8
DUMMY_SECRET = "dummy-secret-no-client-reads-this-value-ever"


def _config(token: str = TOKEN) -> SecretConfig:
    return SecretConfig(
        api_secret=DUMMY_SECRET,
        read_token=token,
        bind_ip="192.168.0.10",
        host="192.168.0.10",
        port=1337,
        units="mg/dl",
        source_path=Path("/nonexistent/secret.env"),
    )


class FakeStore:
    """A pager that answers like Nightscout: ``count`` plus an optional ``_id`` filter."""

    def __init__(self, rows, *, ignore_filter: bool = False, versions=None):
        self.rows = list(rows)
        self.ignore_filter = ignore_filter
        self.versions = versions or {}
        self.calls: list[str] = []
        self.faults: list[Response] = []

    def __call__(self, url: str, timeout: float) -> Response:
        self.calls.append(url)
        if self.faults:
            return self.faults.pop(0)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        count = int(query["count"][0])
        watermark = query.get("find[_id][$gt]", [None])[0]
        if self.ignore_filter or watermark is None:
            page = self.rows[:count]
        else:
            page = [row for row in self.rows if row["_id"] > watermark][:count]
        body = json.dumps(page)
        if len(self.calls) in self.versions:
            body = self.versions[len(self.calls)]
        return Response(status=200, body=body)


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _client(store, *, page_size: int = 50, **kwargs) -> NightscoutClient:
    kwargs.setdefault("max_attempts", 5)
    return NightscoutClient(
        _config(),
        page_size=page_size,
        transport=store,
        sleep=Sleeps(),
        **kwargs,
    )


# --- paging ----------------------------------------------------------------------


def test_paginates_every_fixture_row_once_and_ends_on_the_last_id():
    store = FakeStore(CLEAN)
    result = _client(store, page_size=50).fetch_entries()

    assert result.kind == "entries"
    assert result.n_rows == len(CLEAN) == 288
    assert [row["_id"] for row in result.rows] == [row["_id"] for row in CLEAN]
    assert result.watermark == CLEAN[-1]["_id"]
    assert result.start_watermark is None
    # 5 full pages of 50 plus a 38-row tail; the tail ends the loop without an extra call.
    assert result.pages == 6
    assert result.requests == 6
    assert result.retries == 0
    assert len(store.calls) == 6


def test_a_resumed_pull_asks_only_for_ids_past_the_watermark():
    start = CLEAN[99]["_id"]
    store = FakeStore(CLEAN)
    result = _client(store, page_size=50).fetch_entries(watermark=start)

    assert result.n_rows == len(CLEAN) - 100
    assert result.rows[0]["_id"] == CLEAN[100]["_id"]
    assert result.start_watermark == start
    assert result.watermark == CLEAN[-1]["_id"]

    first = urllib.parse.parse_qs(urllib.parse.urlsplit(store.calls[0]).query)
    assert first["find[_id][$gt]"] == [start]
    assert first["count"] == ["50"]
    assert first["token"] == [TOKEN]


def test_every_page_carries_the_watermark_of_the_page_before_it():
    store = FakeStore(CLEAN)
    _client(store, page_size=50).fetch_entries()

    requested = [
        urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("find[_id][$gt]", [None])[0]
        for url in store.calls
    ]
    assert requested[0] is None
    assert requested[1:] == [CLEAN[49]["_id"], CLEAN[99]["_id"], CLEAN[149]["_id"],
                             CLEAN[199]["_id"], CLEAN[249]["_id"]]


def test_an_empty_answer_keeps_the_watermark_and_returns_no_rows():
    store = FakeStore([])
    result = _client(store).fetch_entries(watermark=CLEAN[-1]["_id"])

    assert result.n_rows == 0
    assert result.watermark == CLEAN[-1]["_id"]
    assert result.pages == 1


def test_a_page_that_does_not_advance_is_refused_rather_than_looped():
    # A server that ignores find[_id][$gt] hands back page one forever; paging would
    # either spin or, if it accepted the repeat, look like a complete sync.
    store = FakeStore(CLEAN, ignore_filter=True)
    with pytest.raises(ProtocolError, match="does not advance the watermark"):
        _client(store, page_size=50).fetch_entries()
    assert len(store.calls) == 2


def test_a_repeated_id_inside_one_page_is_refused():
    duplicated = [CLEAN[0], dict(CLEAN[0])]
    store = FakeStore(duplicated)
    with pytest.raises(ProtocolError, match="repeated an _id"):
        _client(store, page_size=10).fetch_entries()


def test_a_newest_first_server_still_yields_a_correct_cursor():
    reversed_page = list(reversed(CLEAN[:50]))
    store = FakeStore(reversed_page)
    result = _client(store, page_size=50).fetch_entries()

    assert result.watermark == max(row["_id"] for row in CLEAN[:50])
    assert [row["_id"] for row in result.rows] == sorted(row["_id"] for row in CLEAN[:50])


# --- retries ---------------------------------------------------------------------


def test_transient_failures_are_retried_with_a_fixed_backoff():
    store = FakeStore(CLEAN[:50])
    sleeps = Sleeps()
    store.faults = [
        Response(status=503, body="busy"),
        Response(status=None, error="URLError: connection refused"),
    ]
    client = NightscoutClient(_config(), page_size=50, transport=store, sleep=sleeps,
                              max_attempts=4)

    result = client.fetch_entries()

    assert result.n_rows == 50
    # Two failures then the page itself; the full 50-row page costs one more request to
    # learn that nothing follows it.
    assert result.pages == 2
    assert result.requests == 4
    assert result.retries == 2
    assert sleeps.calls == [0.5, 1.0]


def test_the_retry_budget_is_finite_and_reports_every_attempt():
    store = FakeStore(CLEAN)
    store.faults = [Response(status=500, body="boom")] * 3
    sleeps = Sleeps()
    client = NightscoutClient(_config(), page_size=50, transport=store, sleep=sleeps,
                              max_attempts=3)

    with pytest.raises(TransportError) as caught:
        client.fetch_entries()

    assert "after 3 attempts" in str(caught.value)
    assert "HTTP 500" in str(caught.value)
    assert sleeps.calls == [0.5, 1.0]
    assert len(store.calls) == 3


def test_a_rejected_token_is_not_retried():
    store = FakeStore(CLEAN)
    sleeps = Sleeps()
    store.faults = [Response(status=401, body="Unauthorized")]
    client = NightscoutClient(_config(), transport=store, sleep=sleeps)

    with pytest.raises(AuthError, match="401"):
        client.fetch_entries()

    assert len(store.calls) == 1
    assert sleeps.calls == []


def test_a_non_retryable_status_is_a_protocol_error():
    store = FakeStore(CLEAN)
    store.faults = [Response(status=404, body="not found")]
    with pytest.raises(ProtocolError, match="404"):
        _client(store).fetch_entries()


def test_the_token_never_appears_in_a_failure_message():
    store = FakeStore(CLEAN)
    # A hostile answer that echoes the URL, token included, back in its error.
    store.faults = [Response(status=None, error=f"cannot reach {TOKEN}")] * 5
    with pytest.raises(TransportError) as caught:
        _client(store, max_attempts=2).fetch_entries()

    assert TOKEN not in str(caught.value)
    assert "***" in str(caught.value)


# --- parse failures write nothing -------------------------------------------------


def test_a_broken_page_stores_nothing_at_all():
    broken = json.loads(json.dumps(CLEAN[:50]))
    broken[17]["sgv"] = "91"  # a string is not a reading, and 16 good rows come before it
    store = FakeStore(CLEAN, versions={1: json.dumps(broken)})

    written: list[dict] = []
    with pytest.raises(ParseError, match="sgv"):
        written = list(_client(store, page_size=50).fetch_entries().rows)

    assert written == []
    assert store.calls  # page one was fetched and rejected, not skipped


def test_an_html_login_page_is_a_parse_error_not_an_empty_night():
    store = FakeStore(CLEAN, versions={1: "<html>login</html>"})
    with pytest.raises(ParseError, match="not JSON"):
        _client(store).fetch_entries()


def test_a_non_array_answer_is_a_parse_error():
    store = FakeStore(CLEAN, versions={1: json.dumps({"status": 401})})
    with pytest.raises(ParseError, match="not an array"):
        _client(store).fetch_entries()


@pytest.mark.parametrize(
    "mutation, message",
    [
        ({"sgv": 0}, "minimum"),
        ({"sgv": 91.5}, "not an integer"),
        ({"sgv": True}, "not an integer"),
        ({"date": "1794290400000"}, "not an integer"),
        ({"_id": "not-an-object-id"}, "ObjectId"),
        ({"type": "wat"}, "outside"),
    ],
)
def test_a_row_off_the_data_contract_fails_its_page(mutation, message):
    row = dict(CLEAN[0])
    row.update(mutation)
    with pytest.raises(ParseError, match=message):
        parse_entries(json.dumps([row]))


def test_entries_keep_only_the_columns_the_mirror_owns():
    parsed = parse_entries(json.dumps([CLEAN[1]]))[0]
    assert set(parsed) == {"_id", "sgv", "date", "dateString", "type", "direction",
                          "device", "delta"}
    assert "fetched_at" not in parsed  # supplied by the writer, never by the reader


# --- treatments ------------------------------------------------------------------


def test_the_sensor_start_treatment_is_normalised():
    rows = parse_treatments(json.dumps(TREATMENTS))
    assert len(rows) == 1
    row = rows[0]
    assert row["eventType"] == "Sensor Start"
    assert row["date"] == TREATMENTS[0]["date"] == 1794463200000
    assert row["created_at"] == TREATMENTS[0]["created_at"]
    assert set(row) == {"_id", "eventType", "created_at", "date", "carbs", "notes", "enteredBy"}


def test_a_treatment_without_date_derives_it_from_created_at_only_with_an_offset():
    without_date = {key: value for key, value in TREATMENTS[0].items() if key != "date"}
    rows = parse_treatments(json.dumps([without_date]))
    assert rows[0]["date"] == TREATMENTS[0]["date"]

    naive = dict(without_date, created_at="2026-11-12T00:00:00.000")
    with pytest.raises(ParseError, match="no UTC offset"):
        parse_treatments(json.dumps([naive]))


def test_a_treatment_with_no_usable_time_fails_loudly():
    with pytest.raises(ParseError, match="neither"):
        parse_treatments(json.dumps([{"_id": "6" * 24, "eventType": "Note"}]))


def test_treatments_page_from_their_own_endpoint():
    store = FakeStore(TREATMENTS)
    result = _client(store).fetch_treatments()

    assert result.kind == "treatments"
    assert result.n_rows == 1
    assert urllib.parse.urlsplit(store.calls[0]).path == "/api/v1/treatments.json"


def test_a_negative_carb_entry_is_refused_rather_than_stored():
    with pytest.raises(ParseError, match="negative carbs"):
        parse_treatments(json.dumps([dict(TREATMENTS[0], carbs=-4)]))


# --- determinism and configuration ------------------------------------------------


def test_two_pulls_over_the_same_input_serialise_identically():
    first = _client(FakeStore(CLEAN), page_size=50).fetch_entries().as_json()
    second = _client(FakeStore(CLEAN), page_size=50).fetch_entries().as_json()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_the_fetch_path_reads_no_clock(monkeypatch):
    class ClocklessTime:
        def sleep(self, seconds):  # pragma: no cover - the injected sleep is used
            raise AssertionError("the client slept without being asked to")

        def time(self):
            raise AssertionError("the client read the clock")

        def localtime(self, *args):
            raise AssertionError("the client read the clock")

    monkeypatch.setattr(nightscout, "time", ClocklessTime())
    result = _client(FakeStore(GAP), page_size=100).fetch_entries()
    assert result.n_rows == len(GAP)


@pytest.mark.parametrize("page_size", [0, 5001])
def test_an_impossible_page_size_is_refused(page_size):
    with pytest.raises(ValueError):
        NightscoutClient(_config(), page_size=page_size, transport=FakeStore(CLEAN))


def test_the_url_never_carries_the_secret_or_a_password():
    store = FakeStore([])
    _client(store).fetch_entries()
    url = store.calls[0]
    assert DUMMY_SECRET not in url
    assert "password" not in url
    assert urllib.parse.urlsplit(url).netloc == "192.168.0.10:1337"


# --- the real transport -----------------------------------------------------------


class _NightscoutHandler(BaseHTTPRequestHandler):
    """A two-page Nightscout stand-in that speaks HTTP, so ``http_get`` is exercised."""

    rows = CLEAN
    seen_tokens: list[str] = []
    deny = False

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        self.seen_tokens.extend(query.get("token", []))
        if self.deny:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized")
            return
        count = int(query.get("count", ["1000"])[0])
        watermark = query.get("find[_id][$gt]", [None])[0]
        page = [row for row in self.rows if watermark is None or row["_id"] > watermark][:count]
        body = json.dumps(page).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # keep pytest output readable
        pass


@pytest.fixture()
def live_stack():
    handler = type("Handler", (_NightscoutHandler,), {"seen_tokens": [], "deny": False})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _live_config(server) -> SecretConfig:
    host, port = server.server_address[:2]
    return SecretConfig(
        api_secret=DUMMY_SECRET,
        read_token=TOKEN,
        bind_ip=host,
        host=host,
        port=port,
        units="mg/dl",
        source_path=Path("/nonexistent/secret.env"),
    )


def test_a_real_http_read_pages_the_fixture_and_sends_the_token(live_stack):
    server, handler = live_stack
    client = NightscoutClient(_live_config(server), page_size=100, timeout=5.0)

    result = client.fetch_entries()

    assert result.n_rows == len(CLEAN)
    assert result.pages == 3  # 100, 100, 88
    assert result.watermark == CLEAN[-1]["_id"]
    assert set(handler.seen_tokens) == {TOKEN}


def test_a_real_401_becomes_an_auth_error_not_an_empty_result(live_stack):
    server, handler = live_stack
    handler.deny = True
    client = NightscoutClient(_live_config(server), page_size=100, timeout=5.0,
                              max_attempts=2, sleep=Sleeps())

    with pytest.raises(AuthError, match="401") as caught:
        client.fetch_entries()

    assert "GLUCOSE_READ_TOKEN" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_a_refused_connection_is_retried_then_reported(live_stack):
    server, _ = live_stack
    host, port = server.server_address[:2]
    # Bind and immediately release a port so the dial is refused rather than hanging.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        dead_port = probe.getsockname()[1]
    config = SecretConfig(
        api_secret=DUMMY_SECRET,
        read_token=TOKEN,
        bind_ip=host,
        host=host,
        port=dead_port,
        units="mg/dl",
        source_path=Path("/nonexistent/secret.env"),
    )
    sleeps = Sleeps()
    client = NightscoutClient(config, timeout=1.0, max_attempts=2, sleep=sleeps)

    with pytest.raises(TransportError, match="after 2 attempts"):
        client.fetch_entries()
    assert len(sleeps.calls) == 1

