"""Read the two public gross-load figures published by Kozloduy NPP.

This module reads the official public production page.  It does not contact
operational/SCADA systems.  The site's displayed date is source_published_at;
it is not asserted to be the physical measurement time.  Callers must apply
their own freshness policy and must never treat a collection failure as 0 MW.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import math
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


SOURCE_URL = "https://www.kznpp.org/bg/proizvodstvo/danni-za-elektroproizvodstvoto"
SOURCE_LABEL = "АЕЦ „Козлодуй“ · официално публикуван брутен товар"
MAX_BODY_BYTES = 2 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 20
SOFIA = ZoneInfo("Europe/Sofia")
UTC = timezone.utc
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})


class SourceDataError(ValueError):
    """The source did not contain one complete, valid public power widget."""


@dataclass
class _Node:
    tag: str
    classes: frozenset[str] = frozenset()
    children: list = field(default_factory=list)

    def text(self) -> str:
        return "".join(x if isinstance(x, str) else x.text() for x in self.children)

    def find_all(self, *, classes: set[str], tag: str = "div") -> list[_Node]:
        found = []
        for child in self.children:
            if not isinstance(child, _Node):
                continue
            if child.tag == tag and classes <= child.classes:
                found.append(child)
            found.extend(child.find_all(classes=classes, tag=tag))
        return found


class _WidgetParser(HTMLParser):
    """Retain only candidate public infographic modules, never other tables."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.candidates: list[_Node] = []
        self.stack: list[_Node] = []

    def handle_starttag(self, tag, attrs):
        classes = frozenset(dict(attrs).get("class", "").split())
        if not self.stack:
            if tag != "div" or not {"module", "module--split_at_small"} <= classes:
                return
            node = _Node(tag, classes)
            self.candidates.append(node)
            self.stack.append(node)
            return
        if len(self.stack) >= 128:
            raise SourceDataError("Source widget nesting exceeds the supported limit")
        node = _Node(tag, classes)
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        # HTML elsewhere may omit optional end tags.  Within a retained module,
        # close the matching ancestor without letting an unrelated close leak.
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        if self.stack:
            self.stack[-1].children.append(data)


def _text(node: _Node) -> str:
    return " ".join(node.text().split())


def _one(nodes: list[_Node], description: str) -> _Node:
    if len(nodes) != 1:
        raise SourceDataError(f"Expected exactly one {description}; found {len(nodes)}")
    return nodes[0]


def _now_utc(now: datetime | None) -> datetime:
    now = datetime.now(UTC) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise SourceDataError("Collection time must be timezone-aware")
    return now.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_source_time(text: str, now: datetime) -> datetime:
    match = re.fullmatch(
        r"(\d{2})\.(\d{2})\.(\d{4})\s*(?:г\.?)?\s+(\d{2}):(\d{2})(?::(\d{2}))?",
        text,
    )
    if not match:
        raise SourceDataError("Missing or unrecognized public source date/time")
    day, month, year, hour, minute, second = match.groups()
    try:
        local = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
    except ValueError as exc:
        raise SourceDataError("Invalid public source date/time") from exc
    # Round trips reject nonexistent local times.  Reject both valid folds of
    # an ambiguous DST hour because the source does not publish a UTC offset.
    candidates = {
        local.replace(tzinfo=SOFIA, fold=fold).astimezone(UTC)
        for fold in (0, 1)
        if local.replace(tzinfo=SOFIA, fold=fold).astimezone(UTC).astimezone(SOFIA).replace(tzinfo=None) == local
    }
    if len(candidates) != 1:
        raise SourceDataError("Source local time is ambiguous or nonexistent at a DST transition")
    published_at = candidates.pop()
    if published_at > now + timedelta(minutes=5):
        raise SourceDataError("Public source date/time is more than five minutes in the future")
    return published_at


def _parse_mw(text: str) -> int | float:
    # Thousands grouping must be intentional, not a concatenation of values.
    if re.fullmatch(r"\d{1,3}(?: \d{3})+(?:[.,]\d{1,3})?", text):
        text = text.replace(" ", "")
    if not re.fullmatch(r"\d{1,4}(?:[.,]\d{1,3})?", text):
        raise SourceDataError("Missing or invalid MW value")
    value = float(text.replace(",", "."))
    if not math.isfinite(value) or not 0 <= value <= 1250:
        raise SourceDataError("Unit gross power is outside the accepted 0–1250 MW range")
    return int(value) if value.is_integer() else value


def parse_html(body: str, now: datetime | None = None) -> dict:
    """Parse only the explicitly labelled current gross-load infographic.

    Return complete readings for units 5 and 6 or raise SourceDataError.  The
    state 'ok' means the source parsed successfully; consumers must still
    compare source_published_at to their current time before showing 'current'.
    """
    collected_at = _now_utc(now)
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise SourceDataError("Source HTML is missing or exceeds 2 MiB")
    parser = _WidgetParser()
    try:
        parser.feed(body)
        parser.close()
    except (RecursionError, ValueError) as exc:
        if isinstance(exc, SourceDataError):
            raise
        raise SourceDataError("Malformed source HTML") from exc
    matches = []
    for module in parser.candidates:
        heading_parts = [
            n for n in module.find_all(classes={"part--text--infographic"})
            if "part--infographic" not in n.classes
        ]
        for heading in heading_parts:
            titles = heading.find_all(classes={"title"})
            subtitles = heading.find_all(classes={"subtitle"})
            if len(titles) == 1 and _text(titles[0]) == "Брутен товар":
                if len(subtitles) != 1 or _text(subtitles[0]).casefold() != "в реално време":
                    raise SourceDataError("The gross-load widget is not labelled current")
                matches.append((module, heading))
    if len(matches) != 1:
        raise SourceDataError(f"Expected exactly one current gross-load widget; found {len(matches)}")
    module, heading = matches[0]
    date_node = _one(heading.find_all(classes={"text", "semibold", "ital"}), "source date/time")
    published_at = _parse_source_time(_text(date_node), collected_at)
    units_part = _one(module.find_all(classes={"part--infographic"}), "unit-value section")
    columns = units_part.find_all(classes={"column"})
    if len(columns) != 2:
        raise SourceDataError(f"Expected exactly two unit columns; found {len(columns)}")
    values = {}
    for column in columns:
        title = _text(_one(column.find_all(classes={"title"}), "unit title"))
        match = re.fullmatch(r"Блок\s+([56])", title)
        if not match or match.group(1) in values:
            raise SourceDataError("The gross-load widget has an unknown or duplicated unit")
        unit = _text(_one(column.find_all(classes={"footer"}), "power unit"))
        if unit != "MW":
            raise SourceDataError("Gross-load unit is not MW")
        values[match.group(1)] = _parse_mw(_text(_one(column.find_all(classes={"content"}), "unit MW value")))
    if set(values) != {"5", "6"}:
        raise SourceDataError("The gross-load widget does not contain both units 5 and 6")
    return {
        "plant_id": "npp",
        "source_url": SOURCE_URL,
        "source_label": SOURCE_LABEL,
        "measurement": "gross_electrical_power",
        "unit": "MW",
        "source_published_at": _iso_utc(published_at),
        "collected_at": _iso_utc(collected_at),
        "units": [
            {"id": unit_id, "label": f"Блок {unit_id}", "value_mw": values[unit_id]}
            for unit_id in ("5", "6")
        ],
        "total_mw": round(values["5"] + values["6"], 3),
        "state": "ok",
    }


class _OfficialRedirectsOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in {"www.kznpp.org", "kznpp.org"} or target.username or target.password:
            raise SourceDataError("Official source redirected outside its HTTPS origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def collect(now: datetime | None = None) -> dict:
    """Fetch the official public page with a 20 s timeout and 2 MiB limit."""
    request = Request(SOURCE_URL, headers={
        "User-Agent": "EducationalEnergyDashboard/1.0",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "identity",
    })
    opener = build_opener(_OfficialRedirectsOnly())
    with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise SourceDataError(f"Unexpected source HTTP status: {response.status}")
        if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
            raise SourceDataError("Official source did not return HTML")
        content_length = response.headers.get("Content-Length")
        if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
            raise SourceDataError("Official source exceeds 2 MiB")
        payload = response.read(MAX_BODY_BYTES + 1)
        if len(payload) > MAX_BODY_BYTES:
            raise SourceDataError("Official source exceeds 2 MiB")
        encoding = response.headers.get_content_charset() or "utf-8"
        try:
            body = payload.decode(encoding, errors="strict")
        except (UnicodeDecodeError, LookupError) as exc:
            raise SourceDataError("Unable to decode official HTML") from exc
    return parse_html(body, now=now)


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
