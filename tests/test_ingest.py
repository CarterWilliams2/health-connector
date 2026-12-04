import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from health_connector.server import create_app, normalize_type

TOKEN = "test-token-0123456789abcdef"
EXAMPLE = json.loads((Path(__file__).parent.parent / "examples" / "one-workout.json").read_text())


@pytest.fixture
def setup(tmp_path):
    db_path = str(tmp_path / "health.db")
    client = TestClient(create_app(db_path=db_path, token=TOKEN))
    return client, db_path


def post(client, payload, token=TOKEN):
    return client.post("/ingest", json=payload, headers={"Authorization": f"Bearer {token}"})


def rows(db_path, table):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
    finally:
        conn.close()


def test_healthz_needs_no_token(setup):
    client, _ = setup
    assert client.get("/healthz").json() == {"status": "ok"}


def test_rejects_missing_or_wrong_token(setup):
    client, db_path = setup
    assert client.post("/ingest", json=EXAMPLE).status_code == 401
    assert post(client, EXAMPLE, token="wrong-token-0123456789").status_code == 401
    assert rows(db_path, "workouts") == []


def test_saves_example_and_converts_to_utc(setup):
    client, db_path = setup
    r = post(client, EXAMPLE)
    assert r.status_code == 200
    assert r.json() == {
        "workouts": {"added": 1, "updated": 0},
        "daily_steps": {"added": 1, "updated": 0},
        "resting_hr": {"added": 1, "updated": 0},
    }
    (w,) = rows(db_path, "workouts")
    assert w["type"] == "traditional_strength_training"
    assert w["start_utc"] == "2026-11-30T23:05:00Z"
    assert w["end_utc"] == "2026-11-30T23:50:12Z"
    assert w["duration_min"] == 45.2  # worked out from start and end
    assert w["indoor"] == 1
    assert rows(db_path, "daily_steps")[0]["steps"] == 8421
    assert rows(db_path, "resting_hr")[0]["bpm"] == 58


def test_sending_twice_does_not_duplicate(setup):
    client, db_path = setup
    post(client, EXAMPLE)
    r = post(client, EXAMPLE)
    assert r.json()["workouts"] == {"added": 0, "updated": 1}
    assert r.json()["daily_steps"] == {"added": 0, "updated": 1}
    assert len(rows(db_path, "workouts")) == 1
    assert len(rows(db_path, "daily_steps")) == 1
    assert len(rows(db_path, "resting_hr")) == 1


def test_same_workout_from_export_matches_shortcut(setup):
    """The export's type name and a different offset for the same moment still match."""
    client, db_path = setup
    post(client, EXAMPLE)
    from_export = dict(EXAMPLE["workouts"][0])
    from_export["type"] = "HKWorkoutActivityTypeTraditionalStrengthTraining"
    from_export["start"] = "2026-11-30T23:05:00+00:00"
    r = post(client, {"workouts": [from_export]})
    assert r.json()["workouts"] == {"added": 0, "updated": 1}
    assert len(rows(db_path, "workouts")) == 1


def test_later_step_total_replaces_earlier(setup):
    client, db_path = setup
    post(client, {"daily_steps": [{"date": "2026-12-01", "steps": 6000}]})
    post(client, {"daily_steps": [{"date": "2026-12-01", "steps": 9100}]})
    assert rows(db_path, "daily_steps")[0]["steps"] == 9100


def test_repeat_without_heart_rate_keeps_existing_heart_rate(setup):
    client, db_path = setup
    post(client, EXAMPLE)
    sparse = {k: v for k, v in EXAMPLE["workouts"][0].items() if k not in ("avg_hr", "max_hr")}
    post(client, {"workouts": [sparse]})
    (w,) = rows(db_path, "workouts")
    assert (w["avg_hr"], w["max_hr"]) == (103, 136)


@pytest.mark.parametrize(
    "bad",
    [
        {"workouts": [{**EXAMPLE["workouts"][0], "start": "2026-11-30T17:05:00"}]},  # no offset
        {"workouts": [{**EXAMPLE["workouts"][0], "end": "2026-11-30T16:00:00-06:00"}]},  # ends first
        {"daily_steps": [{"date": "2026-11-30", "steps": -5}]},
        {"daily_steps": [{"date": "2026-11-30", "stepz": 5}]},  # typo'd field
        {"sleep": []},  # not something we keep
    ],
)
def test_rejects_bad_data_and_saves_nothing(setup, bad):
    client, db_path = setup
    payload = {**bad, "resting_hr": [{"date": "2026-11-29", "bpm": 60}]}
    assert post(client, payload).status_code == 422
    assert rows(db_path, "resting_hr") == []


def test_refuses_to_start_without_a_real_token(tmp_path):
    with pytest.raises(RuntimeError):
        create_app(db_path=str(tmp_path / "h.db"), token="short")


@pytest.mark.parametrize(
    "raw",
    [
        "HKWorkoutActivityTypeTraditionalStrengthTraining",
        "Traditional Strength Training",
        "traditional-strength-training",
        "TraditionalStrengthTraining",
    ],
)
def test_normalize_type(raw):
    assert normalize_type(raw) == "traditional_strength_training"
