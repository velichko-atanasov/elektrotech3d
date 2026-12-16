#!/usr/bin/env python3
"""Publish a small, timestamped record of two official public plant readouts.

No SCADA access, credentials, inferred plant shares, or synthetic MW values.
Run from GitHub Actions or locally with Python 3.11+ (standard library only).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import tempfile

import kozloduy_source
import maritsa2_source

SCHEMA = 'ees-plant-generation/v1'
SOURCES = {'npp': kozloduy_source, 'me2': maritsa2_source}


def iso_now(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def valid_number(value, maximum):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= maximum and math.isfinite(value)


def valid_timestamp(value, now=None):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', value):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        reference = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None or stamp.utcoffset() is None or reference.tzinfo is None or reference.utcoffset() is None:
            return None
        stamp = stamp.astimezone(timezone.utc)
        if stamp > reference.astimezone(timezone.utc) + timedelta(minutes=5):
            return None
        return stamp
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def usable_previous(record, plant_id, now=None):
    if plant_id not in SOURCES or not isinstance(record, dict) or record.get('plant_id') != plant_id or record.get('state') not in ('ok', 'stale') or record.get('unit') != 'MW':
        return False
    collected_at = valid_timestamp(record.get('collected_at'), now)
    if collected_at is None or record.get('source_url') != SOURCES[plant_id].SOURCE_URL:
        return False
    if not valid_number(record.get('total_mw'), 2500 if plant_id == 'npp' else 2000):
        return False
    units = record.get('units')
    if not isinstance(units, list):
        return False
    if plant_id == 'npp':
        source_published_at = valid_timestamp(record.get('source_published_at'), now)
        if record.get('measurement') != 'gross_electrical_power' or source_published_at is None or source_published_at > collected_at + timedelta(minutes=5) or len(units) != 2:
            return False
        readings = {u.get('id'): u.get('value_mw') for u in units if isinstance(u, dict)}
        return set(readings) == {'5', '6'} and all(valid_number(v, 1250) for v in readings.values()) and abs(sum(readings.values()) - record['total_mw']) <= .01
    return record.get('measurement') == 'active_electrical_power' and record.get('source_published_at') is None and units == []


def load_previous(path):
    try:
        if path.stat().st_size > 100000:
            return {}
        raw = json.loads(path.read_text(encoding='utf-8'))
        return raw['plants'] if raw.get('schema') == SCHEMA and isinstance(raw.get('plants'), dict) else {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def build_feed(previous=None, collectors=None, now=None):
    previous = previous or {}
    collectors = collectors or {key: module.collect for key, module in SOURCES.items()}
    plants = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {key: pool.submit(collectors[key]) for key in SOURCES}
        for plant_id, future in jobs.items():
            try:
                record = future.result()
                if not usable_previous(record, plant_id, now) or record.get('state') != 'ok':
                    raise ValueError('Collector returned an incomplete record')
                plants[plant_id] = record
            except Exception as error:
                print(f'::warning title=Public production source unavailable::{plant_id}: {type(error).__name__}. Last valid reading is retained with its original time.')
                old = previous.get(plant_id)
                if usable_previous(old, plant_id, now):
                    plants[plant_id] = dict(old, state='stale', last_attempt_at=iso_now(now), error_code='source_unavailable')
                else:
                    module = SOURCES[plant_id]
                    plants[plant_id] = {
                        'plant_id': plant_id,
                        'source_url': module.SOURCE_URL,
                        'source_label': module.SOURCE_LABEL,
                        'measurement': 'gross_electrical_power' if plant_id == 'npp' else 'active_electrical_power',
                        'unit': 'MW', 'source_published_at': None,
                        'collected_at': None, 'units': [], 'total_mw': None,
                        'state': 'unavailable', 'last_attempt_at': iso_now(now),
                        'error_code': 'source_unavailable',
                    }
    return {'schema': SCHEMA, 'generated_at': iso_now(now), 'plants': plants}


def write_feed(path, feed):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(feed, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, prefix='.plant-generation-', suffix='.tmp', delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(payload)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('elektroenergiyna-sistema/plant-generation.json'))
    args = parser.parse_args()
    feed = build_feed(load_previous(args.output))
    write_feed(args.output, feed)
    healthy = ', '.join(key for key, value in feed['plants'].items() if value['state'] == 'ok') or 'none'
    print(f'Wrote {args.output}; successfully read sources: {healthy}')


if __name__ == '__main__':
    main()
