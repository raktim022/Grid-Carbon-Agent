import json
import math
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SLOT = 30 * 60
HOUR = 60 * 60
DAY = 24 * HOUR
CYCLE = 6 * HOUR
HISTORY_DAYS = 98
ASSUMED_DELAY = HOUR
SOURCE = "https://api.carbonintensity.org.uk"


def stamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.microsecond:
        raise ValueError(f"Expected a whole-second timestamp with a timezone: {value}")
    return int(parsed.timestamp())


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def floor_slot(value):
    return value // SLOT * SLOT


def first_target(issue):
    return floor_slot(issue + SLOT - 1)


def parse_feed(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("NESO response has no data list")
    actuals = {}
    for row in payload["data"]:
        start, end = stamp(row["from"]), stamp(row["to"])
        if start % SLOT or end - start != SLOT:
            raise ValueError(f"Unexpected NESO interval starting {row['from']}")
        value = row["intensity"]["actual"]
        if value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid NESO actual at {row['from']}")
        if start in actuals and actuals[start] != value:
            raise ValueError(f"Conflicting NESO readings at {row['from']}")
        actuals[start] = float(value)
    return actuals


def get_json(path):
    request = Request(f"{SOURCE}{path}", headers={"Accept": "application/json", "User-Agent": "grid-carbon-forecast/1.0"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except (URLError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code < 500 and error.code not in (408, 429):
                raise
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def fetch_actuals(start, stop):
    actuals = {}
    for chunk_start in range(start, stop, 7 * DAY):
        chunk_stop = min(chunk_start + 7 * DAY, stop)
        path = f"/intensity/{iso(chunk_start)[:16]}Z/{iso(chunk_stop)[:16]}Z"
        chunk = parse_feed(get_json(path))
        actuals.update({slot: value for slot, value in chunk.items() if chunk_start <= slot < chunk_stop})
    return actuals


def demo_actuals(start, stop):
    """Deterministic sample with daily seasonality and changing generation patterns."""
    actuals = {}
    for slot in range(start, stop, SLOT):
        phase = slot / DAY
        intraday = 33 * math.cos(2 * math.pi * (phase - 0.76))
        intraday += 14 * math.cos(4 * math.pi * (phase - 0.8))
        weather = 34 * math.sin(phase * 1.12) + 18 * math.cos(phase * 0.43)
        weekend = datetime.fromtimestamp(slot, timezone.utc).weekday() >= 5
        noise = 4 * math.sin(slot / SLOT * 1.77)
        actuals[slot] = round(155 + intraday + weather + noise - 13 * weekend, 1)
    return actuals
