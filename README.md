# health-connector

A personal Apple Health connector. Your iPhone sends health data to this small
server, the server keeps it in SQLite, and (soon) Claude reads it through MCP tools.

**Where it stands:** Step 2, first move. The server can take data in and save it.
Nothing sends it data automatically yet; you test it by hand from Terminal.

## What it keeps

| Table | One row per | Key (repeats update this row instead of adding one) |
|---|---|---|
| `workouts` | workout: type, start/end (UTC), time zone, duration, active calories, avg/max HR, distance (km), indoor, source | type + start time |
| `daily_steps` | day: total steps | date |
| `resting_hr` | day: resting heart rate | date |

Times are stored in UTC. Workout types are tidied so the export's
`HKWorkoutActivityTypeTraditionalStrengthTraining` and a Shortcut's
`Traditional Strength Training` both become `traditional_strength_training`,
which means the same workout from either source is saved once.

## Run it on your Mac

You need Docker Desktop or OrbStack running.

```bash
git clone https://github.com/CarterWilliams2/health-connector.git ~/health-connector
cd ~/health-connector

# 1. Make your secret token (once). The .env file stays out of git.
echo "INGEST_TOKEN=$(openssl rand -hex 32)" > .env

# 2. Start the server. The database appears at ~/health-connector/data/health.db
docker compose up -d --build

# 3. Check it's up
curl localhost:8000/healthz
# {"status":"ok"}
```

## Try it: send one made-up workout, twice

```bash
cd ~/health-connector
source .env

curl -X POST localhost:8000/ingest \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d @examples/one-workout.json
```

The first time you'll see `"added": 1` for each table. Run the exact same
command again and you'll see `"added": 0, "updated": 1`: no duplicates.

Leave out the `Authorization` line and you get `401`, because only someone with
the token can write.

To look inside the database:

```bash
sqlite3 data/health.db "SELECT type, start_utc, duration_min, avg_hr FROM workouts;"
```

To stop the server: `docker compose down` (your data stays in `data/`).

## What a post looks like

`POST /ingest` with any of the three lists (all optional). See
[`examples/one-workout.json`](examples/one-workout.json).

- Workout `start` and `end` must include an offset, like `2026-11-30T17:05:00-06:00`.
  `duration_min` is worked out from them if you leave it out.
- Anything malformed (a typo'd field, negative steps, a workout ending before it
  starts) is rejected with a message saying what's wrong, and nothing from that
  post is saved.

## Run the tests (optional)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

## Next

1. History import: read the full Apple Health export once and send it here.
2. Connect the phone: a nightly Shortcut posts through a tunnel.
3. First MCP tool: `workouts_this_week`.
