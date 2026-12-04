"""The web server: one endpoint that takes health data in and saves it.

POST /ingest   saves workouts, daily steps and resting heart rate (needs the token)
GET  /healthz  says the server is up (no token, no data)

Run it with:  uvicorn health_connector.server:create_app --factory
"""

import os
import re
import secrets
from datetime import date, datetime, timezone
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from health_connector import db

# ---------------------------------------------------------------------------
# What a post looks like. Anything that doesn't match is rejected with a
# message saying which field is wrong, and nothing from that post is saved.
# ---------------------------------------------------------------------------


class Workout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1)
    start: AwareDatetime  # must include an offset, e.g. 2026-11-30T17:05:00-06:00
    end: AwareDatetime
    time_zone: Optional[str] = None  # e.g. America/Chicago
    duration_min: Optional[float] = Field(default=None, ge=0)  # worked out from start/end if left out
    active_cal: Optional[float] = Field(default=None, ge=0)
    avg_hr: Optional[float] = Field(default=None, gt=0, lt=300)
    max_hr: Optional[float] = Field(default=None, gt=0, lt=300)
    distance_km: Optional[float] = Field(default=None, ge=0)
    indoor: Optional[bool] = None
    source: Optional[str] = None


class DailySteps(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    steps: int = Field(ge=0)


class RestingHR(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    bpm: float = Field(gt=0, lt=300)


class IngestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workouts: list[Workout] = []
    daily_steps: list[DailySteps] = []
    resting_hr: list[RestingHR] = []

    @field_validator("workouts")
    @classmethod
    def end_after_start(cls, workouts):
        for w in workouts:
            if w.end < w.start:
                raise ValueError(f"workout starting {w.start} ends before it starts")
        return workouts


# ---------------------------------------------------------------------------
# Turning posted data into table rows
# ---------------------------------------------------------------------------


def normalize_type(raw: str) -> str:
    """Make workout types match no matter who sent them.

    The export says "HKWorkoutActivityTypeTraditionalStrengthTraining" and a
    Shortcut may say "Traditional Strength Training". Both become
    "traditional_strength_training", so the same workout gets the same key.
    """
    name = raw.strip().removeprefix("HKWorkoutActivityType")
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)  # CamelCase -> Camel_Case
    name = re.sub(r"[^A-Za-z0-9]+", "_", name)  # spaces, dashes -> _
    return name.strip("_").lower()


def to_utc(moment: datetime) -> str:
    """Store every time in UTC to the second, e.g. 2026-11-30T23:05:00Z."""
    return moment.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def workout_row(w: Workout) -> dict:
    duration = w.duration_min
    if duration is None:
        duration = round((w.end - w.start).total_seconds() / 60, 1)
    return {
        "type": normalize_type(w.type),
        "start_utc": to_utc(w.start),
        "end_utc": to_utc(w.end),
        "time_zone": w.time_zone,
        "duration_min": duration,
        "active_cal": w.active_cal,
        "avg_hr": w.avg_hr,
        "max_hr": w.max_hr,
        "distance_km": w.distance_km,
        "indoor": None if w.indoor is None else int(w.indoor),
        "source": w.source,
    }


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def create_app(db_path: Optional[str] = None, token: Optional[str] = None) -> FastAPI:
    db_path = db_path or os.environ.get("DB_PATH", "data/health.db")
    token = token or os.environ.get("INGEST_TOKEN", "")
    if len(token) < 16:
        raise RuntimeError(
            "INGEST_TOKEN is missing or too short (needs 16+ characters). "
            "Make one with: openssl rand -hex 32"
        )

    db.init_db(db_path)
    app = FastAPI(title="Health Connector", docs_url=None, redoc_url=None, openapi_url=None)

    def require_token(authorization: Annotated[Optional[str], Header()] = None) -> None:
        sent = (authorization or "").removeprefix("Bearer ").strip()
        # compare_digest takes the same time whether the guess is close or
        # not, so the token can't be worked out by timing responses.
        if not secrets.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or wrong token")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.post("/ingest", dependencies=[Depends(require_token)])
    def ingest(payload: IngestPayload):
        # One transaction: either the whole post is saved or none of it is.
        with db.connect(db_path) as conn:
            return {
                "workouts": db.save_workouts(conn, [workout_row(w) for w in payload.workouts]),
                "daily_steps": db.save_daily_steps(
                    conn, [{"date": s.date.isoformat(), "steps": s.steps} for s in payload.daily_steps]
                ),
                "resting_hr": db.save_resting_hr(
                    conn, [{"date": r.date.isoformat(), "bpm": r.bpm} for r in payload.resting_hr]
                ),
            }

    return app
