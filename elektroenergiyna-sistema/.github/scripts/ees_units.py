"""Refresh the two latest Bulgarian months from Fraunhofer ISE Energy-Charts."""
import json
import math
import os
import re
from datetime import datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Sofia")
OUT = Path(__file__).resolve().parents[2] / "elektroenergiyna-sistema" / "ees-units.json"
BASE = "https://www.energy-charts.info/charts/power/data_unit/bg/month_"
SOURCES = {
    "t": "fossil_brown_coal_lignite_unit",
    "h": "hydro_pumped_storage_unit",
    "n": "nuclear_unit",
    "g": "fossil_gas_unit",
    "r": "fossil_hard_coal_unit",
    "w": "hydro_water_reservoir_unit",
}
# Required Bulgarian generator EICs, abbreviated here by omitting the common prefix.
EICS = {
    "t": "007O 008M 009K 0498 0935 0943 041O 042M 043K 044I 045G 046E 047C 048A 037F 038D 039B 040Q",
    "h": "0951 097Y 098W 099U",
    "n": "016N 017L",
    "g": "030T 031R 032P",  # Varna 4, 5 and 6
    "r": "024O",            # Ruse Iztok 4 only
    "w": "366X 367V",       # Sestrimo 1 and 2
}
DATA_ERRORS = (ValueError, TypeError, IndexError, KeyError, AttributeError, OverflowError)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def validate(rows, month, kind, now_ms):
    check(isinstance(rows, list) and 0 < len(rows) <= 150 and all(isinstance(r, dict) for r in rows),
          "invalid series")
    axis, stamp = rows[0].get("xAxisValues"), rows[0].get("date")
    check(isinstance(axis, list) and axis and all(type(t) is int for t in axis), "invalid timestamps")
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=ZONE)
    end = (start + timedelta(days=32)).replace(day=1)
    check(axis[0] == int(start.timestamp()) * 1000 and axis[-1] < int(end.timestamp()) * 1000,
          "timestamps outside requested month")
    step = axis[1] - axis[0] if len(axis) > 1 else 0
    check(step in (0, 900000, 1800000, 3600000) and (step or len(axis) == 1)
          and all(b - a == step for a, b in zip(axis, axis[1:])), "unexpected sampling interval")
    check(type(stamp) is int and axis[-1] <= stamp <= now_ms + 900000, "invalid source date")

    result, codes = [], set()
    for row in rows:
        code, values, show = row.get("EntsoeCode"), row.get("data"), row.get("showInLegend")
        check(isinstance(values, list) and len(values) == len(axis), "different sample counts")
        check(all(v is None or (type(v) in (float, int) and math.isfinite(v)) for v in values),
              "non-numeric sample")
        check(type(show) is bool, "invalid legend flag")
        if code is not None:
            check(isinstance(code, str) and re.fullmatch(r"[A-Z0-9-]{16}", code) and code not in codes,
                  "invalid or duplicate EIC")
            codes.add(code)
            check(any(v is not None for v in values), "empty generator series")
            check(all(v is None or abs(v) < 3000 for v in values), "invalid generator power")
        result.append({"EntsoeCode": code, "data": values, "showInLegend": show})
    check(all("32W001100100" + suffix in codes for suffix in EICS[kind].split()), "missing plant EIC")
    result[0].update(xAxisValues=axis, date=stamp)
    return result


def download(month, kind):
    url = BASE + SOURCES[kind] + "_" + month.replace("-", "_") + ".json"
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=25) as response:
        body = response.read(4000001)
    check(len(body) <= 4000000, "oversize response")
    rows = json.loads(body)
    check(isinstance(rows, list) and rows and isinstance(rows[0], dict), "missing data")
    check(rows[0].get("datasource") == "ENTSO-E" and rows[0].get("timeZone") == "UTC"
          and rows[0].get("y0AxisLabel", [{}])[0].get("en") == "Power (MW)", "wrong source, time zone or unit")
    return rows


def update(old, new):
    if not old:
        return new
    previous, current = old[0], new[0]
    axis = previous["xAxisValues"]
    check(current["date"] >= previous["date"] and current["xAxisValues"][:len(axis)] == axis,
          "older or shorter series")
    fresh = {r["EntsoeCode"]: r["data"] for r in new if r["EntsoeCode"]}
    for row in old:
        code = row["EntsoeCode"]
        if code:
            check(code in fresh and not any(a is not None and b is None
                  for a, b in zip(row["data"], fresh[code])), "previously available values missing")
    # Do not commit when the publisher has only refreshed the file timestamp.
    if [dict(current, date=previous["date"]), *new[1:]] == old:
        return old
    return new


def main():
    now = datetime.now(ZONE)
    now_ms = int(now.timestamp() * 1000)
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    previous_month = (first - timedelta(days=1)).strftime("%Y-%m")
    current_month = first.strftime("%Y-%m")
    # Check completed months for corrections once daily or on manual runs.
    # Until the last interval arrives, check them on every run.
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    saved = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"version": 1, "months": {}}
    check(isinstance(saved, dict) and saved.get("version") == 1 and isinstance(saved.get("months"), dict),
          "invalid existing archive")
    output = {"version": 1, "months": {}}
    successes = 0
    for month in (current_month, previous_month):
        groups = {}
        existing = saved["months"].get(month, {})
        for kind in SOURCES:
            old = existing.get(kind) if isinstance(existing, dict) else None
            if old:
                try:
                    old = validate(old, month, kind, now_ms)
                except DATA_ERRORS as exc:
                    print(f"::warning::{month} {kind} invalid cached series ({exc})")
                    old = None
            if old and month == previous_month and scheduled and now.hour != 8:
                axis = old[0]["xAxisValues"]
                if len(axis) > 1 and axis[-1] + (axis[1] - axis[0]) == int(first.timestamp() * 1000):
                    groups[kind] = old
                    continue
            try:
                fresh = validate(download(month, kind), month, kind, now_ms)
                groups[kind] = update(old, fresh)
                successes += 1
                print(month, kind, len(groups[kind][0]["xAxisValues"]), "intervals")
            except (OSError, HTTPException, *DATA_ERRORS) as exc:
                print(f"::warning::{month} {kind} skipped ({exc})")
                if old:
                    groups[kind] = old
        if groups:
            output["months"][month] = groups
    check(successes and output["months"], "no valid response, archive left untouched")
    if output != saved:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(output, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8")
        tmp.replace(OUT)


if __name__ == "__main__":
    main()
