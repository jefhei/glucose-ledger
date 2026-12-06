"""Read the Nightscout API into validated rows, watermarked on ``_id``.

BUILD_PLAN M3-T3, PRD §Data Contracts. This module is the only place that speaks HTTP to
the store; it pulls ``/api/v1/entries`` and ``/api/v1/treatments`` page by page and returns
rows that are already shaped like the mirror's columns. It writes nothing — the writer
(M3-T4) supplies ``fetched_at`` and applies ``INSERT OR IGNORE`` — and that split is what
makes the "never writes on parse failure" rule structural: a page is either parsed whole
or the call raises and no row escapes.

The rules this client keeps:

* **Watermark, not timestamps.** Paging resumes from the highest ``_id`` already mirrored
  and asks for ``find[_id][$gt]=<watermark>``. Mongo ObjectIds are monotonic within an
  instance, so a backfilled reading that arrives late still gets a newer ``_id`` and is
  not missed because its ``date`` is old. Nothing here reads the clock.
* **A page must advance.** If a page repeats or undercuts the watermark the client raises
  instead of looping: a server that ignores the filter would otherwise spin forever or,
  worse, look like a short night. Rows are sorted by ``_id`` before the new watermark is
  taken, so a server that answers newest-first still yields a correct cursor.
* **Best-effort transport, all-or-nothing parse.** 408/425/429 and the 5xx family are
  retried with a deterministic exponential backoff — no jitter, no randomness, so two
  runs against the same failing stack wait the same way. A 401/403 is a credential
  problem and is not retried. A page that does not parse (wrong JSON, wrong field type,
  a treatment with no usable time) raises ``ParseError`` and yields nothing.
* **No silent drops.** A row the mirror cannot store fails its page loudly. Dropping it
  would create exactly the kind of invisible hole the project exists to avoid.
* **The token never appears in an error.** Failure messages name the endpoint and the
  status, and are scrubbed against the configured token before they are raised.

``datetime.fromisoformat`` on ``created_at`` is the only calendar arithmetic here, and it
refuses a timestamp with no UTC offset rather than assuming a timezone.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from glucoseledger.authprobe import Response
from glucoseledger.config import SecretConfig

__all__ = [
    "BACKOFF_BASE",
    "BACKOFF_MAX",
    "DEFAULT_PAGE_SIZE",
    "ENTRIES_PATH",
    "MAX_ATTEMPTS",
    "MAX_PAGES",
    "MAX_PAGE_BYTES",
    "MAX_PAGE_SIZE",
    "RETRY_STATUS",
    "TREATMENTS_PATH",
    "AuthError",
    "FetchResult",
    "NightscoutClient",
    "NightscoutError",
    "ParseError",
    "ProtocolError",
    "TransportError",
]

ENTRIES_PATH = "/api/v1/entries.json"
TREATMENTS_PATH = "/api/v1/treatments.json"

#: Nightscout's own default page is small; a night of 5-minute readings is 288 rows.
DEFAULT_PAGE_SIZE = 1000
MAX_PAGE_SIZE = 5000

#: Runaway guard: 10 000 pages at 1000 rows is 17 years of 5-minute data.
MAX_PAGES = 10000

#: The API answers JSON; a page larger than this is not a page, it is a surprise.
MAX_PAGE_BYTES = 8 * 1024 * 1024

REQUEST_TIMEOUT = 30.0

#: Attempts per page, including the first. Backoff is base, 2x base, 4x base, ... capped.
MAX_ATTEMPTS = 5
BACKOFF_BASE = 0.5
BACKOFF_MAX = 8.0

#: Worth trying again: the store is busy, restarting, or rate-limiting, not saying "no".
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

OK_STATUS = 200
DENIED_STATUS = frozenset({401, 403})

#: Mongo ObjectId as Nightscout emits it. Lower-case hex sorts identically to the bytes.
OBJECT_ID_RE = re.compile(r"^[0-9a-f]{24}$")

ENTRY_TYPES = ("sgv", "mbg", "cal")


class NightscoutError(Exception):
    """Base class: the store could not be read, or said something unusable."""


class TransportError(NightscoutError):
    """Every attempt failed at the transport or with a retryable status."""


class AuthError(NightscoutError):
    """The store rejected the read token. Never retried — the token will not change."""


class ProtocolError(NightscoutError):
    """The store answered in a way that would corrupt the watermark."""


class ParseError(NightscoutError):
    """A page did not match the data contract, so none of it may be stored."""


@dataclass(frozen=True)
class FetchResult:
    """One completed pull. ``rows`` are ready for the mirror except for ``fetched_at``."""

    kind: str
    rows: tuple[dict[str, Any], ...]
    watermark: str | None
    pages: int
    requests: int
    retries: int
    start_watermark: str | None = None

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def as_json(self) -> dict[str, Any]:
        """Fixed-key, clock-free summary — identical input gives identical bytes."""
        return {
            "kind": self.kind,
            "n_rows": self.n_rows,
            "pages": self.pages,
            "requests": self.requests,
            "retries": self.retries,
            "start_watermark": self.start_watermark,
            "watermark": self.watermark,
        }


# --- parsing ---------------------------------------------------------------------


def _as_int(value: Any, field_name: str, *, kind: str, minimum: int = 1) -> int:
    # bool is an int subclass; True is not an epoch millisecond.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"{kind}: field {field_name!r} is not an integer ({type(value).__name__})")
    if value < minimum:
        raise ParseError(f"{kind}: field {field_name!r} is {value}, below the minimum {minimum}")
    return value


def _as_optional_int(value: Any, field_name: str, *, kind: str) -> int | None:
    if value is None:
        return None
    return _as_int(value, field_name, kind=kind)


def _as_optional_text(value: Any, field_name: str, *, kind: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParseError(f"{kind}: field {field_name!r} is not text ({type(value).__name__})")
    return value


def _as_optional_number(value: Any, field_name: str, *, kind: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParseError(f"{kind}: field {field_name!r} is not a number ({type(value).__name__})")
    return float(value)


def _parse_object_id(row: Mapping[str, Any], *, kind: str, index: int) -> str:
    value = row.get("_id")
    if not isinstance(value, str) or not OBJECT_ID_RE.match(value):
        raise ParseError(
            f"{kind}: row {index} has no Mongo ObjectId-shaped _id "
            f"({type(value).__name__}); the mirror's dedupe key is unavailable"
        )
    return value


def parse_entries(body: str) -> list[dict[str, Any]]:
    """Validate one ``/api/v1/entries.json`` page. Raises rather than returning partials."""
    kind = "entries"
    payload = _load_array(body, kind=kind)
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, Mapping):
            raise ParseError(f"{kind}: row {index} is {type(raw).__name__}, not an object")
        entry_id = _parse_object_id(raw, kind=kind, index=index)
        entry_type = raw.get("type", "sgv")
        if entry_type not in ENTRY_TYPES:
            raise ParseError(f"{kind}: row {index} has type {entry_type!r}, outside {ENTRY_TYPES}")
        sgv = _as_optional_int(raw.get("sgv"), "sgv", kind=kind)
        if sgv is not None and sgv > 1000:
            # Not a physiological mg/dL value; a unit mix-up or a corrupt row, either way
            # not something to freeze into an append-only table.
            raise ParseError(f"{kind}: row {index} has sgv {sgv}, outside 1-1000 mg/dL")
        rows.append(
            {
                "_id": entry_id,
                "sgv": sgv,
                "date": _as_int(raw.get("date"), "date", kind=kind),
                "dateString": _as_optional_text(raw.get("dateString"), "dateString", kind=kind),
                "type": entry_type,
                "direction": _as_optional_text(raw.get("direction"), "direction", kind=kind),
                "device": _as_optional_text(raw.get("device"), "device", kind=kind),
                "delta": _as_optional_number(raw.get("delta"), "delta", kind=kind),
            }
        )
    return rows


def _treatment_ms(raw: Mapping[str, Any], *, index: int) -> int:
    """The event time in epoch ms: ``date`` if present, else ``created_at`` with an offset."""
    if raw.get("date") is not None:
        return _as_int(raw["date"], "date", kind="treatments")
    created = raw.get("created_at")
    if not isinstance(created, str) or not created:
        raise ParseError(
            f"treatments: row {index} has neither an integer 'date' nor a 'created_at' string"
        )
    try:
        parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        raise ParseError(
            f"treatments: row {index} created_at {created!r} is not ISO 8601"
        ) from None
    if parsed.tzinfo is None:
        # A bare wall clock cannot be placed in UTC without guessing the exporter's zone.
        raise ParseError(
            f"treatments: row {index} created_at {created!r} carries no UTC offset; "
            "refusing to assume a timezone"
        )
    return round(parsed.timestamp() * 1000)


def parse_treatments(body: str) -> list[dict[str, Any]]:
    """Validate one ``/api/v1/treatments.json`` page. Raises rather than returning partials."""
    kind = "treatments"
    payload = _load_array(body, kind=kind)
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, Mapping):
            raise ParseError(f"{kind}: row {index} is {type(raw).__name__}, not an object")
        entry_id = _parse_object_id(raw, kind=kind, index=index)
        carbs = _as_optional_number(raw.get("carbs"), "carbs", kind=kind)
        if carbs is not None and carbs < 0:
            raise ParseError(f"{kind}: row {index} has negative carbs ({carbs})")
        rows.append(
            {
                "_id": entry_id,
                "eventType": _as_optional_text(raw.get("eventType"), "eventType", kind=kind),
                "created_at": _as_optional_text(raw.get("created_at"), "created_at", kind=kind),
                "date": _treatment_ms(raw, index=index),
                "carbs": carbs,
                "notes": _as_optional_text(raw.get("notes"), "notes", kind=kind),
                "enteredBy": _as_optional_text(raw.get("enteredBy"), "enteredBy", kind=kind),
            }
        )
    return rows


def _load_array(body: str, *, kind: str) -> list[Any]:
    if not body.strip():
        raise ParseError(f"{kind}: the response body is empty")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ParseError(
            f"{kind}: the response is not JSON ({exc.msg} at column {exc.colno})"
        ) from None
    if not isinstance(payload, list):
        # Nightscout answers a bad token with an object; treating that as "no new data"
        # would look like a clean sync that quietly stored nothing.
        raise ParseError(f"{kind}: the response is {type(payload).__name__}, not an array")
    return payload


# --- transport -------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: a 3xx is the answer, not a step towards a 200."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 - urllib hook
        return None


def _read_capped(stream) -> str:  # noqa: ANN001 - file-like object from urllib
    raw = stream.read(MAX_PAGE_BYTES + 1)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return raw


def http_get(url: str, timeout: float = REQUEST_TIMEOUT) -> Response:
    """GET ``url``, following no redirects and raising nothing transport-shaped."""
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "glucoseledger-nightscout"},
    )
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            body = _read_capped(response)
            if len(body) > MAX_PAGE_BYTES:
                raise ProtocolError(
                    f"response exceeded {MAX_PAGE_BYTES} bytes; lower the page size rather than "
                    "loading the whole night into memory"
                )
            return Response(status=response.status, body=body)
    except urllib.error.HTTPError as exc:
        try:
            body = _read_capped(exc)[:4096]
        except OSError:
            body = ""
        return Response(status=exc.code, body=body)
    except OSError as exc:
        reason = getattr(exc, "reason", None) or exc
        return Response(status=None, error=f"{type(exc).__name__}: {reason}")


# --- client ----------------------------------------------------------------------


@dataclass
class NightscoutClient:
    """Paginate the API from an ``_id`` watermark, retrying transient failures.

    ``transport`` and ``sleep`` are injected in tests: the transport is called as
    ``transport(url, timeout)`` and must return a :class:`Response`; the sleep is called
    with a delay in seconds.
    """

    config: SecretConfig
    page_size: int = DEFAULT_PAGE_SIZE
    timeout: float = REQUEST_TIMEOUT
    max_attempts: int = MAX_ATTEMPTS
    backoff_base: float = BACKOFF_BASE
    backoff_max: float = BACKOFF_MAX
    max_pages: int = MAX_PAGES
    transport: Callable[[str, float], Response] | None = None
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)

    def __post_init__(self) -> None:
        if not 1 <= self.page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be 1-{MAX_PAGE_SIZE}, got {self.page_size}")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

    # -- public -------------------------------------------------------------------

    def fetch_entries(self, watermark: str | None = None) -> FetchResult:
        """Every entry newer than ``watermark`` (all of them when it is ``None``)."""
        return self._collect("entries", ENTRIES_PATH, parse_entries, watermark)

    def fetch_treatments(self, watermark: str | None = None) -> FetchResult:
        """Every treatment newer than ``watermark``."""
        return self._collect("treatments", TREATMENTS_PATH, parse_treatments, watermark)

    # -- internals ----------------------------------------------------------------

    def _collect(
        self,
        kind: str,
        path: str,
        parse: Callable[[str], list[dict[str, Any]]],
        watermark: str | None,
    ) -> FetchResult:
        cursor = watermark
        rows: list[dict[str, Any]] = []
        pages = 0
        requests = 0
        retries = 0

        while True:
            if pages >= self.max_pages:
                raise ProtocolError(
                    f"{kind}: stopped after {pages} pages at watermark {cursor}; raise "
                    "--page-size or check the server's find-filter handling"
                )
            body, attempts = self._request_page(self._build_url(path, cursor))
            requests += attempts
            retries += attempts - 1

            batch = parse(body)  # raises ParseError before anything is appended
            pages += 1
            if not batch:
                break

            ids = [row["_id"] for row in batch]
            if len(set(ids)) != len(ids):
                raise ProtocolError(f"{kind}: page {pages} repeated an _id within one response")
            if cursor is not None and min(ids) <= cursor:
                raise ProtocolError(
                    f"{kind}: page {pages} returned _id {min(ids)}, which does not advance the "
                    f"watermark {cursor}; the server is not honouring find[_id][$gt] and paging "
                    "would loop (or skip rows)"
                )

            # Sorted so the next cursor is the maximum _id even if the server answered
            # newest-first; ObjectId hex order equals byte order.
            batch.sort(key=lambda row: row["_id"])
            cursor = batch[-1]["_id"]
            rows.extend(batch)

            if len(batch) < self.page_size:
                break

        return FetchResult(
            kind=kind,
            rows=tuple(rows),
            watermark=cursor,
            pages=pages,
            requests=requests,
            retries=retries,
            start_watermark=watermark,
        )

    def _build_url(self, path: str, watermark: str | None) -> str:
        params: list[tuple[str, str]] = [("count", str(self.page_size))]
        if watermark is not None:
            params.append(("find[_id][$gt]", watermark))
        query = urllib.parse.urlencode(params)
        token = urllib.parse.quote(self.config.read_token, safe="")
        return f"{self.config.base_url.rstrip('/')}{path}?{query}&token={token}"

    def _request_page(self, url: str) -> tuple[str, int]:
        """Return ``(body, attempts)``; retry transient failures with a fixed backoff."""
        send = self.transport or http_get
        delay = self.backoff_base
        attempts = 0

        while True:
            attempts += 1
            try:
                response = send(url, self.timeout)
            except NightscoutError:
                raise
            except OSError as exc:  # a transport that raised instead of reporting
                response = Response(status=None, error=f"{type(exc).__name__}: {exc}")

            if response.status is None:
                why = self._redact(response.error or "no answer")
            elif response.status in RETRY_STATUS:
                why = f"HTTP {response.status}"
            elif response.status in DENIED_STATUS:
                raise AuthError(
                    f"the store rejected the read token (HTTP {response.status}); check "
                    "GLUCOSE_READ_TOKEN in the secrets file"
                )
            elif response.status != OK_STATUS:
                raise ProtocolError(f"unexpected HTTP {response.status} from {self._where(url)}")
            else:
                return response.body, attempts

            if attempts >= self.max_attempts:
                raise TransportError(
                    f"{self._where(url)} failed after {attempts} attempts ({why})"
                )

            self.sleep(delay)
            delay = min(delay * 2, self.backoff_max)

    def _where(self, url: str) -> str:
        """The URL without its query, so a token in the query can never be logged."""
        parsed = urllib.parse.urlsplit(url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    def _redact(self, text: str) -> str:
        token = self.config.read_token
        return text.replace(token, "***") if token else text
