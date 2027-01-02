# Earthquake MQTT Fetcher

Fetches recent earthquake information from the Japan Meteorological Agency (JMA)
and publishes per-prefecture seismic intensity to MQTT for Home Assistant.

Two feeds are polled by two workers that run together in a single container,
managed by `supervisord`:

- **json worker** — `https://www.jma.go.jp/bosai/quake/data/list.json`
- **atom worker** — `https://www.data.jma.go.jp/developer/xml/feed/eqvol.xml`

## Layout

```
src/earthquake_mqtt_fetcher/
  config.py        Pydantic settings (env-driven)
  logging.py       Logging helper
  db.py            SQLite connection + linked earthquake/prefecture history
  mqtt.py          MQTT transport
  prefectures.py   Prefecture ISO-code lookup
  jma.py           Feed fetch/parse + earthquake publishing
  discovery.py     Home Assistant MQTT discovery (runs once at startup)
  workers/
    json_worker.py
    atom_worker.py
data/prefecture.json
data/epicenters.json  JMA epicenter area code -> English name (for Atom reports)
supervisord.conf
Dockerfile
docker-compose.yml
```

## Configuration

All configuration comes from environment variables (defined in
`docker-compose.yml`, no `.env` file):

| Variable | Default | Description |
| --- | --- | --- |
| `MODE` | `sender` | `sender` polls both feeds; `receiver` only accepts HTTP reports |
| `RECEIVER_URLS` | unset | Comma-separated receiver endpoints, e.g. `http://receiver:8080/earthquakes` |
| `RECEIVER_PORT` | `8080` | HTTP listening port in receiver mode |
| `MQTT_HOST` | `earthquake.mayberry.farm` | MQTT broker host |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | `japan` / `earthquake` | MQTT credentials |
| `DATABASE` | `/data/earthquake.db` | SQLite database path |
| `DATA_DIR` | `/data` | Directory for the DB and per-feed state |
| `SEND_MQTT` | `1` | Publish to MQTT (`0` to disable) |
| `LOAD_FILE` | `0` | Read `LOAD_FILE_PATH` instead of the live JSON feed |
| `RESET_EVERY_RUN` | `0` | Clear saved state on startup |
| `POLL_INTERVAL_MIN` / `POLL_INTERVAL_MAX` | `30` / `60` | Poll sleep range (seconds) |
| `LOG_LEVEL` | `INFO` | Log level |

## What gets stored

The `earthquakes` table keeps **one parent row per earthquake** (`eid`), with
the overall maximum intensity, magnitude, region, source, and timestamps from
the most recently processed result.

Epicenter `latitude` and `longitude` are stored as decimal degrees, and `depth`
in kilometers (`0` means very shallow), in this parent row, parsed from JMA's
JSON `cod` or Atom XML hypocenter coordinates. These are database and receiver
fields: MQTT payloads and Home Assistant entities are unchanged.
Missing or invalid values remain `NULL`; reports without them do not erase
previously stored values. Invalid nonempty coordinates are logged.

### Database migration

Existing linked databases gain any missing `latitude`, `longitude`, and `depth`
columns automatically when a sender or receiver starts, without losing history.
No manual step is needed. Older rows remain `NULL` until a report supplies the
values.

The `prefecture_observations` table keeps **every distinct prefecture report**:

`id, eid, prefecture, prefecture_code, intensity, max_intensity, magnitude, region,
source, observed_at, reported_at, created_at, report_marker`

Each observation's `eid` is a foreign key to `earthquakes.eid`. `intensity` is
the prefecture's maximum; `max_intensity` is the overall earthquake maximum.
`observed_at` is the earthquake time, `reported_at` is the JMA report time,
and `created_at` is the local processing time. `report_marker` holds the JSON
feed's `ctt` value (empty for Atom reports).

Revisions are retained, not overwritten. Reprocessing the same combination of
earthquake, prefecture, source, report time, and report marker does not duplicate
an observation, even if its local processing time changes. Missing source,
report time, and report marker values use empty strings for deduplication.
JSON and Atom reports are stored separately.

On first start against a database predating the linked schema, **all existing earthquake history is
deleted** and the tables are recreated with the linked schema. No migration or
backup is performed. Subsequent starts preserve the newly collected history.

Both workers save their parsed prefecture results even with MQTT disabled.
The existing first-run baseline behavior is unchanged: historical feed entries
are skipped when a worker has no saved state.

## Home Assistant

`discovery.py` publishes retained MQTT discovery configs for all 47 prefectures
plus an `Any` aggregate. Entities are named `Japan Earthquake <Prefecture>` and
grouped under a single `Japan Earthquake Intensity` device. Topics and
`unique_id`s are unchanged from previous versions, so existing entities are not
duplicated.

## Sender and receiver

The default `MODE: sender` keeps existing polling, first-run baseline, database,
and MQTT behavior. With `RECEIVER_URLS` configured, every newly stored earthquake
ID is forwarded regardless of intensity. Reports for existing IDs are forwarded
when overall `max_intensity > 0`. Each forwarded report includes all its prefecture
observations (including zero-intensity prefectures) and epicenter coordinates and
depth.
Only parsed reports with prefecture observations are stored or forwarded; skipped
historical entries and MQTT resets are not forwarded.

Reports are queued for each configured URL in `receiver_outbox`, in the same
SQLite transaction as the sender's earthquake write. A separate worker delivers
them and retries failures every 10 seconds, with a 10-second HTTP timeout.
An unavailable receiver does not block polling or MQTT, or discard deliveries
for other receivers. Queued reports survive restarts and are delivered in queue
order per receiver. Delivery is at least once: retries may repeat a report, but
the existing observation deduplication prevents duplicate history.
The queue has no retention limit; monitor disk usage during prolonged outages.
Removing a URL stops new deliveries to it, but already queued deliveries remain.

For a receiver, change `MODE` to `receiver` in `docker-compose.yml` and uncomment
the `8080:8080` port mapping (or expose that port only within your Docker network).
These settings require an image built from this updated source. For local testing,
build with `docker build -t earthquake-mqtt-fetcher:dev .` and change the Compose
`image` to `earthquake-mqtt-fetcher:dev` before starting either role.
Give each instance its own persistent `/data` volume. Receiver mode ignores
MQTT/feed settings and does not start discovery, polling, or the delivery worker.
It uses the same SQLite schema, upserts, coordinate handling, and deduplication,
without resetting timestamps or fetching anything from JMA.

Receivers accept `POST /earthquakes` with `Content-Type: application/json`:

```json
{
  "items": [
    {
      "jma_eid": "E1",
      "prefecture_name": "Fukushima",
      "prefecture_code": "07",
      "prefecture_maxi": 1,
      "max_intensity": 2,
      "source": "sender",
      "jma_rdt": "2026-01-01T00:03:00+09:00"
    }
  ],
  "latitude": 37.2,
  "longitude": 136.7,
  "depth": 10
}
```

**Upgrade receivers before the sender.** An older receiver rejects reports that
contain `depth` with HTTP 400; the sender keeps them queued and retries until the
receiver is upgraded. An upgraded receiver still accepts reports without `depth`.

Items use the sender's existing parsed fields, including magnitude, region,
timestamps, and report marker. A successful response is sent only after the
database transaction commits. Malformed reports return HTTP 400; database failures
return HTTP 500 so the sender retries. Request bodies are limited to 1 MiB.
There is **no authentication**: use only on a trusted private network and never
expose this listener directly to the Internet.

## Local development

No virtualenv is used; install into the global interpreter.

```
pip install .[dev]     # or: make install
ruff check .           # make lint
mypy src               # make typecheck
pytest -q              # make test
bandit -r src
```

## Run in Docker

```
docker build -t earthquake-mqtt-fetcher:dev .
docker compose up
```

The container runs as a non-root user (`appuser`), so the host directory bound
to `/data` must be writable by it (uid 1000), e.g.
`sudo chown -R 1000:1000 /earthquake_mqtt_fetcher`.

v2.0.0
