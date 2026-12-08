# Health Connector

A small, self-hosted server that stores your Apple Health data and makes it
available to AI assistants through the [Model Context Protocol](https://modelcontextprotocol.io) (MCP).

Apple Health has no web API, so your data normally stays locked on your phone.
Health Connector gives it a home you control: your iPhone sends it a daily summary,
the server keeps it in a single SQLite file, and an assistant like Claude can
ask questions about it, such as "how many runs did I do this week?"

> **Status:** early. Data ingestion, storage and a one-time history import work
> today. The iPhone sync and the MCP tools are next (see [Roadmap](#roadmap)).

## How it works

```mermaid
flowchart LR
    phone["iPhone<br/>(Shortcut, nightly)"] -- "POST /ingest<br/>+ secret token" --> server
    export["Apple Health<br/>export.xml"] -. "one-time import" .-> server
    subgraph host["Your computer (Docker)"]
        server["Health Connector"] --> db[("SQLite")]
    end
    assistant["AI assistant"] -- "MCP tools<br/>(planned)" --> server
```

- **Ingest:** one endpoint accepts workouts, daily step totals and resting heart rate.
  Only requests carrying your secret token can write.
- **Store:** each record has a natural key, so sending the same data twice updates
  the existing row instead of creating a duplicate.
- **Serve (planned):** read-only MCP tools let an assistant query the data.

## Quick start

Requires [Docker](https://docs.docker.com/get-docker/) (Docker Desktop or OrbStack on macOS).

```bash
git clone https://github.com/CarterWilliams2/health-connector.git
cd health-connector

# Create a secret token. .env is gitignored.
echo "INGEST_TOKEN=$(openssl rand -hex 32)" > .env

# Start the server. The database is created at ./data/health.db
docker compose up -d --build

curl localhost:8000/healthz
# {"status":"ok"}
```

Send the sample data:

```bash
source .env
curl -X POST localhost:8000/ingest \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d @examples/one-workout.json
```

The first request reports `"added": 1` for each table. Send it again and it
reports `"updated": 1` instead, with no duplicate rows.

Stop the server with `docker compose down`. Your data stays in `./data`.

## Import your history

To load everything already in Apple Health, export it once from the Health app
(your profile picture, then **Export All Health Data**), unzip it, and run the
importer against `export.xml`. It reads the file as a stream, so a
multi-gigabyte export needs only a few hundred MB of memory, and it sends the
data through `POST /ingest` like any other client. Repeats are ignored, so it
is safe to run more than once.

With the server running (`docker compose up -d --build`), from the project folder:

```bash
EXPORT=~/Downloads/apple_health_export   # the unzipped folder

# 1. Read the export and print a summary. Nothing is sent.
docker compose run --rm -v "$EXPORT":/export:ro health-connector \
  python -m health_connector.import_export /export/export.xml --dry-run

# 2. Send it to the server.
docker compose run --rm -v "$EXPORT":/export:ro health-connector \
  python -m health_connector.import_export /export/export.xml --url http://health-connector:8000
```

The dry run lists workouts by type, the date range and average of daily steps,
and the last seven days of steps, so you can compare them with the Health app
before sending anything. Without Docker, run
`python -m health_connector.import_export path/to/export.xml` from the project
folder; it reads the token from `.env`.

What the importer keeps:

- **Workouts:** type, start and end, duration, time zone, indoor or outdoor,
  active calories, average and max heart rate, and distance (converted to km).
- **Daily steps:** iPhone and Apple Watch both count the same steps, so adding
  them double counts. Each sample is spread over the minutes it covers, and for
  every minute only one source is used: Apple Watch first, then iPhone, then
  any other app.
- **Resting heart rate:** one value per day, the average if a day has several.

Source names in the export include the owner's name, so only the device kind
(`Apple Watch` or `iPhone`) is stored.

## API

### `POST /ingest`

Requires `Authorization: Bearer <INGEST_TOKEN>`. The body may contain any of the
three lists:

```json
{
  "workouts": [{
    "type": "Traditional Strength Training",
    "start": "2026-11-30T17:05:00-06:00",
    "end": "2026-11-30T17:50:12-06:00",
    "time_zone": "America/Chicago",
    "active_cal": 241,
    "avg_hr": 103,
    "max_hr": 136,
    "indoor": true,
    "source": "Apple Watch"
  }],
  "daily_steps": [{ "date": "2026-11-30", "steps": 8421 }],
  "resting_hr":  [{ "date": "2026-11-30", "bpm": 58 }]
}
```

| Workout field | Required | Notes |
|---|---|---|
| `type` | yes | Any spelling. `HKWorkoutActivityTypeRunning` and `Running` both become `running`. |
| `start`, `end` | yes | ISO 8601 with a UTC offset. Stored in UTC. |
| `duration_min` | no | Calculated from `start` and `end` when omitted. |
| `time_zone` | no | IANA name, e.g. `America/Chicago`. |
| `active_cal`, `avg_hr`, `max_hr`, `distance_km`, `indoor`, `source` | no | |

Response:

```json
{
  "workouts":    { "added": 1, "updated": 0 },
  "daily_steps": { "added": 1, "updated": 0 },
  "resting_hr":  { "added": 1, "updated": 0 }
}
```

Each request is saved as a whole or not at all. Invalid data (unknown fields,
negative values, a workout that ends before it starts) returns `422` with
details, and a missing or wrong token returns `401`.

### `GET /healthz`

Returns `{"status": "ok"}`. No token needed, and it exposes no data.

## Data model

| Table | Unique key | Columns | On repeat |
|---|---|---|---|
| `workouts` | type + start time | type, start/end (UTC), time zone, duration, active calories, avg/max heart rate, distance (km), indoor, source | Updates the row; a missing value never erases a saved one |
| `daily_steps` | date | steps | Newest total wins |
| `resting_hr` | date | bpm | Newest value wins |

## Security

- Writes require a bearer token of at least 16 characters; the server will not start without one.
- Docker publishes the port on `127.0.0.1` only. Expose it to your phone through
  an HTTPS tunnel (Cloudflare Tunnel or Tailscale Funnel), never by opening a router port.
- `.env` and `data/` are gitignored so the token and your health data never reach git.

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

```
health_connector/
  server.py         web app, request validation, token check
  db.py             SQLite schema and upserts
  import_export.py  one-time import of an Apple Health export
tests/          endpoint, deduplication and import tests
examples/       sample request body
```

## Roadmap

- [x] Ingest endpoint and SQLite storage
- [x] One-time import of a full Apple Health export
- [ ] Nightly sync from an iOS Shortcut
- [ ] Remote access through an HTTPS tunnel
- [ ] MCP tools, starting with "workouts this week"
- [ ] Strength-training log, insights and a dashboard
