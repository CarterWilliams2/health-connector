import sqlite3

import pytest
from fastapi.testclient import TestClient

from health_connector import import_export
from health_connector.import_export import batches, read_export
from health_connector.server import create_app

TOKEN = "test-token-0123456789abcdef"

# A tiny export in the same shape as a real one, including the DTD header.
EXPORT = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE HealthData [
<!ELEMENT HealthData (ExportDate,Me,(Record|Correlation|Workout)*)>
<!ATTLIST HealthData locale CDATA #REQUIRED>
]>
<HealthData locale="en_US">
 <ExportDate value="2026-12-01 08:00:00 -0600"/>
 <Me HKCharacteristicTypeIdentifierBiologicalSex="HKBiologicalSexNotSet"/>

 <!-- 09:00-09:02: Watch and iPhone both counted the same walk -->
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Alex's Apple Watch" unit="count"
   startDate="2026-11-30 09:00:00 -0600" endDate="2026-11-30 09:02:00 -0600" value="200"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Alex's iPhone" unit="count"
   startDate="2026-11-30 09:00:00 -0600" endDate="2026-11-30 09:02:00 -0600" value="190"/>
 <!-- 12:00-12:01: Watch off the wrist, only the iPhone counted -->
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Alex's iPhone" unit="count"
   startDate="2026-11-30 12:00:00 -0600" endDate="2026-11-30 12:01:00 -0600" value="50"/>
 <!-- 23:59-00:01 spans midnight: half goes to each day -->
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Alex's Apple Watch" unit="count"
   startDate="2026-11-30 23:59:00 -0600" endDate="2026-12-01 00:01:00 -0600" value="40"/>

 <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Alex's Apple Watch" unit="count/min"
   startDate="2026-11-30 00:01:00 -0600" endDate="2026-11-30 23:50:00 -0600" value="56"/>
 <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Alex's Apple Watch" unit="count/min"
   startDate="2026-11-30 12:00:00 -0600" endDate="2026-11-30 23:50:00 -0600" value="60"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Alex's Apple Watch" unit="count/min"
   startDate="2026-11-30 12:00:00 -0600" endDate="2026-11-30 12:00:00 -0600" value="90">
  <MetadataEntry key="HKMetadataKeyHeartRateMotionContext" value="0"/>
 </Record>

 <Workout workoutActivityType="HKWorkoutActivityTypeTraditionalStrengthTraining"
   duration="45.2" durationUnit="min" sourceName="Alex's Apple Watch"
   startDate="2026-11-30 17:05:00 -0600" endDate="2026-11-30 17:50:12 -0600">
  <MetadataEntry key="HKIndoorWorkout" value="1"/>
  <MetadataEntry key="HKTimeZone" value="America/Chicago"/>
  <WorkoutStatistics type="HKQuantityTypeIdentifierActiveEnergyBurned" sum="241" unit="Cal"/>
  <WorkoutStatistics type="HKQuantityTypeIdentifierBasalEnergyBurned" sum="84" unit="Cal"/>
  <WorkoutStatistics type="HKQuantityTypeIdentifierHeartRate" average="103" minimum="76" maximum="136" unit="count/min"/>
 </Workout>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning"
   duration="30" durationUnit="min" sourceName="Alex's Apple Watch"
   startDate="2026-11-29 07:00:00 -0600" endDate="2026-11-29 07:30:00 -0600">
  <MetadataEntry key="HKIndoorWorkout" value="0"/>
  <WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="3.1" unit="mi"/>
  <WorkoutRoute sourceName="Alex's Apple Watch">
   <FileReference path="/workout-routes/route_2026-11-29_7.00am.gpx"/>
  </WorkoutRoute>
 </Workout>
</HealthData>
"""


@pytest.fixture
def export_path(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(EXPORT)
    return str(path)


def test_steps_count_each_minute_once(export_path):
    steps = {s["date"]: s["steps"] for s in read_export(export_path).daily_steps}
    # Watch 200 (iPhone's 190 for the same minutes ignored) + iPhone-only 50
    # + 20 of the 40 steps before midnight.
    assert steps == {"2026-11-30": 270, "2026-12-01": 20}


def test_resting_hr_averages_each_day(export_path):
    assert read_export(export_path).resting_hr == [{"date": "2026-11-30", "bpm": 58.0}]


def test_workouts_keep_stats_and_drop_personal_names(export_path):
    lift, run = read_export(export_path).workouts
    assert lift == {
        "type": "HKWorkoutActivityTypeTraditionalStrengthTraining",
        "start": "2026-11-30T17:05:00-06:00",
        "end": "2026-11-30T17:50:12-06:00",
        "time_zone": "America/Chicago",
        "duration_min": 45.2,
        "active_cal": 241.0,
        "avg_hr": 103.0,
        "max_hr": 136.0,
        "distance_km": None,
        "indoor": True,
        "source": "Apple Watch",
    }
    assert run["distance_km"] == 4.989  # 3.1 mi
    assert run["indoor"] is False
    assert run["time_zone"] is None


def test_batches_split_large_lists(export_path):
    summary = read_export(export_path)
    assert [list(b) for b in batches(summary, size=1)] == [
        ["workouts"], ["workouts"], ["daily_steps"], ["daily_steps"], ["resting_hr"],
    ]


def test_full_import_through_the_server_is_repeatable(export_path, tmp_path, monkeypatch):
    db_path = str(tmp_path / "health.db")
    client = TestClient(create_app(db_path=db_path, token=TOKEN))

    def post(url, token, payload):
        r = client.post("/ingest", json=payload, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        return r.json()

    monkeypatch.setattr(import_export, "post", post)
    monkeypatch.setenv("INGEST_TOKEN", TOKEN)
    import_export.main([export_path])
    import_export.main([export_path])  # second run only updates

    conn = sqlite3.connect(db_path)
    try:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("workouts", "daily_steps", "resting_hr")}
        types = {r[0] for r in conn.execute("SELECT type FROM workouts")}
    finally:
        conn.close()
    assert counts == {"workouts": 2, "daily_steps": 2, "resting_hr": 1}
    assert types == {"traditional_strength_training", "running"}
