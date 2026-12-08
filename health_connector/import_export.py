"""One-time import of an Apple Health export into a running Health Connector.

Reads export.xml (from Health app > profile > Export All Health Data) as a
stream, keeps only what the server stores, and posts it to POST /ingest in
batches. The server ignores repeats, so the import can be run again safely.

    python -m health_connector.import_export path/to/export.xml --dry-run
    python -m health_connector.import_export path/to/export.xml

The token comes from INGEST_TOKEN, or from a .env file in the current folder.

What it keeps:
  workouts     type, start/end, duration, time zone, indoor, calories,
               average/max heart rate, distance
  daily steps  one total per day, each minute counted once (see below)
  resting HR   one value per day (the average if a day has several)
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

STEPS = "HKQuantityTypeIdentifierStepCount"
RESTING_HR = "HKQuantityTypeIdentifierRestingHeartRate"
BATCH_SIZE = 500

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def parse_time(raw: str) -> datetime:
    """Export times look like "2026-11-30 17:05:00 -0600"."""
    return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S %z")


def device_kind(elem: ET.Element) -> str:
    """Classify a record's source as "Apple Watch", "iPhone" or other.

    The export names sources after the owner (e.g. "Alex's Apple Watch"), so
    only the device kind is kept, never the full name.
    """
    text = f"{elem.get('sourceName', '')} {elem.get('device', '')}"
    if "Watch" in text:
        return "Apple Watch"
    if "iPhone" in text:
        return "iPhone"
    return "other"


def to_km(value: float, unit: str) -> Optional[float]:
    factor = {"km": 1.0, "m": 0.001, "mi": 1.609344, "yd": 0.0009144, "ft": 0.0003048}.get(unit)
    return None if factor is None else value * factor


def to_kcal(value: float, unit: str) -> Optional[float]:
    factor = {"Cal": 1.0, "kcal": 1.0, "cal": 0.001, "kJ": 1 / 4.184}.get(unit)
    return None if factor is None else value * factor


def to_minutes(value: float, unit: str) -> Optional[float]:
    factor = {"min": 1.0, "s": 1 / 60, "hr": 60.0, "h": 60.0}.get(unit)
    return None if factor is None else value * factor


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


# ---------------------------------------------------------------------------
# Workouts
# ---------------------------------------------------------------------------


def workout_from_element(elem: ET.Element) -> dict:
    """Turn one <Workout> element into the JSON shape /ingest expects."""
    start = parse_time(elem.get("startDate"))
    end = parse_time(elem.get("endDate"))
    metadata = {m.get("key"): m.get("value") for m in elem.iter("MetadataEntry")}

    duration = None
    if elem.get("duration"):
        duration = to_minutes(float(elem.get("duration")), elem.get("durationUnit", "min"))

    active_cal = avg_hr = max_hr = distance_km = None
    for stat in elem.iter("WorkoutStatistics"):
        kind, unit = stat.get("type", ""), stat.get("unit", "")
        if kind == "HKQuantityTypeIdentifierActiveEnergyBurned" and stat.get("sum"):
            active_cal = to_kcal(float(stat.get("sum")), unit)
        elif kind == "HKQuantityTypeIdentifierHeartRate":
            avg_hr = float(stat.get("average")) if stat.get("average") else None
            max_hr = float(stat.get("maximum")) if stat.get("maximum") else None
        elif kind.startswith("HKQuantityTypeIdentifierDistance") and stat.get("sum"):
            distance_km = to_km(float(stat.get("sum")), unit)

    # Older exports put totals on the <Workout> element itself.
    if active_cal is None and elem.get("totalEnergyBurned"):
        active_cal = to_kcal(float(elem.get("totalEnergyBurned")), elem.get("totalEnergyBurnedUnit", "kcal"))
    if distance_km is None and elem.get("totalDistance"):
        distance_km = to_km(float(elem.get("totalDistance")), elem.get("totalDistanceUnit", "km"))
    if distance_km == 0:
        distance_km = None  # lifts and other non-distance workouts

    indoor = metadata.get("HKIndoorWorkout")
    source = device_kind(elem)

    return {
        "type": elem.get("workoutActivityType"),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "time_zone": metadata.get("HKTimeZone"),
        "duration_min": _round(duration),
        "active_cal": _round(active_cal),
        "avg_hr": _round(avg_hr),
        "max_hr": _round(max_hr),
        "distance_km": _round(distance_km, 3),
        "indoor": None if indoor is None else indoor == "1",
        "source": source if source != "other" else elem.get("sourceName"),
    }


# ---------------------------------------------------------------------------
# Daily steps: count each minute once
# ---------------------------------------------------------------------------
#
# The iPhone and the Watch both count the same walking, so adding their
# samples together double counts. Each sample is spread evenly over the
# minutes it covers. For every minute, only the best source that has data
# for it is used: Apple Watch first, then iPhone, then anything else. This
# matches how the Health app itself avoids double counting.

PRIORITY = {"Apple Watch": 0, "iPhone": 1, "other": 2}


class StepCounter:
    def __init__(self) -> None:
        # minute (UTC epoch minutes) -> [priority, steps, local UTC offset in minutes]
        self.minutes: dict[int, list] = {}

    def add(self, start: datetime, end: datetime, steps: float, kind: str) -> None:
        priority = PRIORITY[kind]
        offset = int(start.utcoffset().total_seconds() // 60)
        t0, t1 = start.timestamp(), end.timestamp()
        if t1 <= t0:
            self._add_minute(int(t0 // 60), steps, priority, offset)
            return
        span = t1 - t0
        minute = int(t0 // 60)
        while minute * 60 < t1:
            overlap = min(t1, (minute + 1) * 60) - max(t0, minute * 60)
            if overlap > 0:
                self._add_minute(minute, steps * overlap / span, priority, offset)
            minute += 1

    def _add_minute(self, minute: int, steps: float, priority: int, offset: int) -> None:
        slot = self.minutes.get(minute)
        if slot is None or priority < slot[0]:
            self.minutes[minute] = [priority, steps, offset]
        elif priority == slot[0]:
            slot[1] += steps

    def daily_totals(self) -> dict[str, int]:
        """Total steps per local calendar day, keyed YYYY-MM-DD."""
        days: dict[str, float] = defaultdict(float)
        for minute, (_, steps, offset) in self.minutes.items():
            local = datetime.fromtimestamp((minute + offset) * 60, tz=timezone.utc)
            days[local.date().isoformat()] += steps
        return {day: round(total) for day, total in sorted(days.items())}


# ---------------------------------------------------------------------------
# Reading the export
# ---------------------------------------------------------------------------


class ExportSummary:
    def __init__(self) -> None:
        self.workouts: list[dict] = []
        self.steps = StepCounter()
        self._resting: dict[str, list[float]] = defaultdict(list)

    def add_resting_hr(self, when: datetime, bpm: float) -> None:
        self._resting[when.date().isoformat()].append(bpm)

    @property
    def daily_steps(self) -> list[dict]:
        return [{"date": d, "steps": s} for d, s in self.steps.daily_totals().items()]

    @property
    def resting_hr(self) -> list[dict]:
        return [
            {"date": d, "bpm": round(sum(v) / len(v), 1)}
            for d, v in sorted(self._resting.items())
        ]


def read_export(path: str, progress: bool = False) -> ExportSummary:
    """Stream export.xml once and collect everything the server keeps.

    Each top-level element is processed as soon as it is complete and then
    discarded, so memory use stays small however large the file is.
    """
    summary = ExportSummary()
    depth = 0
    root = None
    seen = 0

    for event, elem in ET.iterparse(path, events=("start", "end")):
        if event == "start":
            if root is None:
                root = elem
            depth += 1
            continue

        depth -= 1
        if depth != 1:  # only act on direct children of <HealthData>
            continue

        if elem.tag == "Record":
            kind = elem.get("type")
            if kind == STEPS:
                summary.steps.add(
                    parse_time(elem.get("startDate")),
                    parse_time(elem.get("endDate")),
                    float(elem.get("value")),
                    device_kind(elem),
                )
            elif kind == RESTING_HR:
                summary.add_resting_hr(parse_time(elem.get("startDate")), float(elem.get("value")))
        elif elem.tag == "Workout":
            summary.workouts.append(workout_from_element(elem))

        root.clear()  # drop everything read so far
        seen += 1
        if progress and seen % 250_000 == 0:
            print(f"  read {seen:,} records...", file=sys.stderr)

    return summary


# ---------------------------------------------------------------------------
# Sending to the server
# ---------------------------------------------------------------------------


def batches(summary: ExportSummary, size: int = BATCH_SIZE) -> Iterator[dict]:
    for key, items in (
        ("workouts", summary.workouts),
        ("daily_steps", summary.daily_steps),
        ("resting_hr", summary.resting_hr),
    ):
        for i in range(0, len(items), size):
            yield {key: items[i : i + size]}


def post(url: str, token: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url.rstrip("/") + "/ingest",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        raise SystemExit(f"Server refused a batch ({err.code}): {err.read().decode()[:500]}")
    except urllib.error.URLError as err:
        raise SystemExit(f"Could not reach {url}: {err.reason}. Is the server running?")


def find_token() -> str:
    token = os.environ.get("INGEST_TOKEN", "")
    if not token and Path(".env").exists():
        for line in Path(".env").read_text().splitlines():
            if line.strip().startswith("INGEST_TOKEN="):
                token = line.split("=", 1)[1].strip().strip("\"'")
    return token


def print_summary(summary: ExportSummary) -> None:
    steps = summary.daily_steps
    by_type: dict[str, int] = defaultdict(int)
    for w in summary.workouts:
        by_type[w["type"].removeprefix("HKWorkoutActivityType")] += 1

    print(f"Workouts:   {len(summary.workouts):,}")
    for name, count in sorted(by_type.items(), key=lambda kv: -kv[1])[:8]:
        print(f"  {name:<28} {count:,}")
    print(f"Resting HR: {len(summary.resting_hr):,} days")
    print(f"Steps:      {len(steps):,} days", end="")
    if steps:
        average = sum(s["steps"] for s in steps) / len(steps)
        print(f" ({steps[0]['date']} to {steps[-1]['date']}, average {average:,.0f} a day)")
        print("Last 7 days of steps (compare with the Health app):")
        for s in steps[-7:]:
            print(f"  {s['date']}  {s['steps']:,}")
    else:
        print()


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("export", help="path to export.xml")
    parser.add_argument("--url", default="http://localhost:8000", help="server address (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="read and summarize, send nothing")
    args = parser.parse_args(argv)

    token = find_token()
    if not args.dry_run and not token:
        raise SystemExit("INGEST_TOKEN is not set. Export it, or run from the folder that holds .env.")

    print(f"Reading {args.export} (this takes a few minutes for a full export)...", file=sys.stderr)
    summary = read_export(args.export, progress=True)
    print_summary(summary)

    if args.dry_run:
        print("\nDry run: nothing was sent.")
        return

    totals: dict[str, dict[str, int]] = defaultdict(lambda: {"added": 0, "updated": 0})
    batch_list = list(batches(summary))
    for n, payload in enumerate(batch_list, 1):
        result = post(args.url, token, payload)
        for table, counts in result.items():
            totals[table]["added"] += counts["added"]
            totals[table]["updated"] += counts["updated"]
        print(f"  sent batch {n}/{len(batch_list)}", file=sys.stderr)

    print("\nSaved:")
    for table, counts in totals.items():
        print(f"  {table:<12} {counts['added']:,} added, {counts['updated']:,} updated")


if __name__ == "__main__":
    main()
