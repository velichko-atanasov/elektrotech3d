"""Collect publicly published active electrical power from Maritsa Iztok 2.

Evidence: official https://www.tpp2.com/realtimedataouter.php?lang=bg uses
``dispatch/loadrealtimedata.php``. ID 633 is the official headline MW value.
The row captioned ``Nel [MW]`` also binds IDs 619 through 626, but its
generator-number labels were not independently confirmed. This collector
therefore exposes only the verified plant total. The public JSON has no measurement
or publication timestamp, so collected_at must NEVER be treated as one.
Gross/net basis is not specified clearly in the source: do not infer it.

The collector runs server-side because this endpoint did not return an
Access-Control-Allow-Origin header during verification on 2026-11-25.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import re
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SOURCE_URL = "https://www.tpp2.com/site/realTimeData.html"
SOURCE_LABEL = "ТЕЦ „Марица изток 2“ · официално публикувана активна мощност"
SOURCE_DATA_URL = "https://www.tpp2.com/dispatch/loadrealtimedata.php"
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 20
TOTAL_ID = 633
# Conservative sanity limit, not an installed capacity claim.
TOTAL_MAX_MW = 2000.0
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


class SourceDataError(ValueError):
    """The public source does not contain a complete plausible reading."""


def _number(value: Any, maximum: float, label: str) -> float:
    if isinstance(value, bool) or value is None:
        raise SourceDataError(f"Invalid {label}")
    if isinstance(value, str):
        value = value.strip()
        if not value or len(value) > 64 or not NUMBER.fullmatch(value):
            raise SourceDataError(f"Invalid {label}")
    elif not isinstance(value, (int, float)):
        raise SourceDataError(f"Invalid {label}")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        raise SourceDataError(f"Invalid {label}") from None
    if not math.isfinite(number) or not 0 <= number <= maximum:
        raise SourceDataError(f"Out-of-range {label}")
    return 0.0 if number == 0 else number


def _utc_time(now: datetime | None) -> str:
    now = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    return now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceDataError("Duplicate source JSON key")
        result[key] = value
    return result


def _constant(value):
    raise SourceDataError("Nonfinite source JSON number")


def parse_json(body: bytes | str, now: datetime | None = None) -> dict[str, Any]:
    """Validate and normalize the verified official plant-total reading.

    Reject missing, duplicate, nonfinite, negative, or implausibly large
    total values. Explicit zero remains valid. Generator, pressure,
    reactive-power, and efficiency values are ignored; no derived total.
    """
    if not isinstance(body, (bytes, str)):
        raise SourceDataError("Expected a JSON body")
    size = len(body) if isinstance(body, bytes) else len(body.encode("utf-8"))
    if size > MAX_BYTES:
        raise SourceDataError("Source body too large")
    try:
        rows = json.loads(body, object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, UnicodeError):
        raise SourceDataError("Invalid source JSON") from None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise SourceDataError("Expected a bounded reading array")

    values: dict[int, Any] = {}
    seen_ids = set()
    for row in rows:
        if not isinstance(row, dict):
            raise SourceDataError("Invalid source row")
        ident = row.get("ID")
        if isinstance(ident, bool) or not isinstance(ident, int):
            raise SourceDataError("Invalid source ID")
        if ident in seen_ids:
            raise SourceDataError("Duplicate source ID")
        seen_ids.add(ident)
        if ident != TOTAL_ID:
            continue
        if "Value" not in row:
            raise SourceDataError("Missing active-power value")
        values[ident] = row["Value"]
    if TOTAL_ID not in values:
        raise SourceDataError("Missing total active-power ID")
    total = _number(values[TOTAL_ID], TOTAL_MAX_MW, "total MW")

    return {
        "plant_id": "me2",
        "measurement": "active_electrical_power",
        "measurement_basis": "unspecified",
        "source_url": SOURCE_URL,
        "source_label": SOURCE_LABEL,
        "source_data_url": SOURCE_DATA_URL,
        "unit": "MW",
        "source_published_at": None,
        "collected_at": _utc_time(now),
        "units": [],
        "total_mw": total,
        "state": "ok",
    }


class _SameSourceHTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.hostname != "www.tpp2.com":
            raise SourceDataError("Unexpected source redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def collect(now: datetime | None = None) -> dict[str, Any]:
    """Retrieve the official public JSON without credentials or dependencies."""
    request = Request(
        SOURCE_DATA_URL,
        headers={
            "User-Agent": "EES-Public-Generation/1.0 (public electrical-power data)",
            "Accept": "application/json,text/plain,text/html;q=0.5",
            "Cache-Control": "no-cache",
        },
    )
    opener = build_opener(_SameSourceHTTPSRedirect())
    with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise SourceDataError("Unexpected source HTTP status")
        length = response.headers.get("Content-Length")
        if length is not None:
            try:
                size = int(length)
            except ValueError:
                raise SourceDataError("Invalid source length") from None
            if not 0 <= size <= MAX_BYTES:
                raise SourceDataError("Invalid source length")
        body = response.read(MAX_BYTES + 1)
    return parse_json(body, now)


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2, allow_nan=False))
