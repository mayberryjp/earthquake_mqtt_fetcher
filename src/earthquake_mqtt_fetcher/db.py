from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from earthquake_mqtt_fetcher.config import settings
from earthquake_mqtt_fetcher.logging import get_logger

log = get_logger("db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS earthquakes (
    eid TEXT PRIMARY KEY NOT NULL,
    max_intensity INTEGER,
    magnitude TEXT,
    region TEXT,
    latitude REAL,
    longitude REAL,
    source TEXT,
    observed_at TEXT,
    reported_at TEXT,
    created_at TEXT
)
"""

_OBSERVATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS prefecture_observations (
    id INTEGER PRIMARY KEY,
    eid TEXT NOT NULL REFERENCES earthquakes(eid),
    prefecture TEXT NOT NULL,
    prefecture_code TEXT,
    intensity INTEGER,
    max_intensity INTEGER,
    magnitude TEXT,
    region TEXT,
    source TEXT NOT NULL,
    observed_at TEXT,
    reported_at TEXT NOT NULL,
    created_at TEXT,
    report_marker TEXT NOT NULL,
    UNIQUE (eid, prefecture, source, reported_at, report_marker)
)
"""

_UPSERT_EVENT = """
INSERT INTO earthquakes (
    eid, max_intensity, magnitude, region, latitude, longitude,
    source, observed_at, reported_at, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (eid) DO UPDATE SET
    max_intensity = excluded.max_intensity,
    magnitude = excluded.magnitude,
    region = excluded.region,
    latitude = COALESCE(excluded.latitude, earthquakes.latitude),
    longitude = COALESCE(excluded.longitude, earthquakes.longitude),
    source = excluded.source,
    observed_at = excluded.observed_at,
    reported_at = excluded.reported_at,
    created_at = excluded.created_at
"""

_INSERT_OBSERVATION = """
INSERT INTO prefecture_observations (
    eid, prefecture, prefecture_code, intensity, max_intensity,
    magnitude, region, source, observed_at, reported_at, created_at, report_marker
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (eid, prefecture, source, reported_at, report_marker) DO NOTHING
"""


def get_connection() -> sqlite3.Connection:
    Path(settings.database).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.database, timeout=settings.sqlite_timeout)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def initialize() -> None:
    conn = get_connection()
    try:
        with conn:
            # Both workers initialize at startup; serialize schema detection and replacement.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("PRAGMA table_info(earthquakes)").fetchall()
            observations = conn.execute("PRAGMA table_info(prefecture_observations)").fetchall()
            if existing and not observations:
                log.info("Discarding existing earthquake history for the linked schema")
                conn.execute("DROP TABLE earthquakes")
            conn.execute(_SCHEMA)
            conn.execute(_OBSERVATIONS_SCHEMA)
            columns = {column[1] for column in conn.execute("PRAGMA table_info(earthquakes)")}
            for name in ("latitude", "longitude"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE earthquakes ADD COLUMN {name} REAL")
    finally:
        conn.close()


def _row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "eid": item.get("jma_eid"),
        "prefecture": item.get("prefecture_name"),
        "prefecture_code": item.get("prefecture_code"),
        "intensity": item.get("prefecture_maxi"),
        "max_intensity": item.get("max_intensity"),
        "magnitude": item.get("jma_mag"),
        "region": item.get("jma_en_anm"),
        "source": item.get("source"),
        "observed_at": item.get("jma_at"),
        "reported_at": item.get("jma_rdt"),
        "created_at": item.get("mqtt_timestamp"),
        "report_marker": item.get("jma_ctt"),
    }


def _save_row(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        _UPSERT_EVENT,
        tuple(
            row.get(key)
            for key in (
                "eid",
                "max_intensity",
                "magnitude",
                "region",
                "latitude",
                "longitude",
                "source",
                "observed_at",
                "reported_at",
                "created_at",
            )
        ),
    )
    conn.execute(
        _INSERT_OBSERVATION,
        (
            row["eid"],
            row["prefecture"],
            row.get("prefecture_code"),
            row.get("intensity"),
            row.get("max_intensity"),
            row.get("magnitude"),
            row.get("region"),
            row.get("source") or "",
            row.get("observed_at"),
            row.get("reported_at") or "",
            row.get("created_at"),
            row.get("report_marker") or "",
        ),
    )


def record_earthquakes(
    items: Iterable[dict[str, Any]],
    *,
    latitude: float | None = None,
    longitude: float | None = None,
) -> None:
    rows = [dict(_row(item), latitude=latitude, longitude=longitude) for item in items]
    if not rows:
        return
    conn = get_connection()
    try:
        with conn:
            for row in rows:
                _save_row(conn, row)
    finally:
        conn.close()
