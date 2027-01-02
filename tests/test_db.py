from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from earthquake_mqtt_fetcher import db
from earthquake_mqtt_fetcher.config import settings


def _item(prefecture: str, code: str, intensity: int) -> dict[str, object]:
    return {
        "jma_eid": "E1",
        "prefecture_name": prefecture,
        "prefecture_code": code,
        "prefecture_maxi": intensity,
        "max_intensity": 4,
        "jma_mag": "5.0",
        "jma_en_anm": "Region",
        "source": "test",
        "jma_at": "2026-01-01T00:00:00+09:00",
        "jma_rdt": "2026-01-01T00:03:00+09:00",
        "mqtt_timestamp": "2026-01-01T00:05:00+09:00",
    }


@pytest.fixture(autouse=True)
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database", str(tmp_path / "test.db"))


def test_record_earthquakes_links_every_prefecture_to_parent() -> None:
    db.initialize()
    db.record_earthquakes([_item("Fukushima", "07", 3), _item("Miyagi", "04", 2)])

    conn = db.get_connection()
    try:
        rows = conn.execute(
            """
            SELECT o.prefecture, o.prefecture_code, o.intensity, o.max_intensity,
                   o.observed_at, o.reported_at, o.created_at, e.magnitude
            FROM prefecture_observations o JOIN earthquakes e ON e.eid = o.eid
            WHERE e.eid = ? ORDER BY o.prefecture
            """,
            ("E1",),
        ).fetchall()
        parents = conn.execute("SELECT eid, max_intensity FROM earthquakes").fetchall()
    finally:
        conn.close()

    timestamps = (
        "2026-01-01T00:00:00+09:00",
        "2026-01-01T00:03:00+09:00",
        "2026-01-01T00:05:00+09:00",
    )
    assert rows == [
        ("Fukushima", "07", 3, 4, *timestamps, "5.0"),
        ("Miyagi", "04", 2, 4, *timestamps, "5.0"),
    ]
    assert parents == [("E1", 4)]


def test_record_earthquakes_deduplicates_reprocessing() -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    db.record_earthquakes([item])
    item["mqtt_timestamp"] = "2026-01-01T00:06:00+09:00"
    db.record_earthquakes([item])

    conn = db.get_connection()
    try:
        rows = conn.execute(
            "SELECT intensity, created_at FROM prefecture_observations WHERE eid = ?", ("E1",)
        ).fetchall()
    finally:
        conn.close()

    assert rows == [(1, "2026-01-01T00:05:00+09:00")]


@pytest.mark.parametrize("blank", ["", None])
def test_blank_region_does_not_replace_saved_name(blank: str | None) -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    db.record_earthquakes([item])
    db.record_earthquakes([{**item, "jma_en_anm": blank}])

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT region FROM earthquakes").fetchone() == ("Region",)


@pytest.mark.parametrize("changed_field", ["jma_rdt", "jma_ctt", "source"])
def test_record_earthquakes_preserves_distinct_reports(changed_field: str) -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    db.record_earthquakes([item])
    item[changed_field] = "new-report"
    item["prefecture_maxi"] = 4
    item["max_intensity"] = 5
    db.record_earthquakes([item])

    with closing(db.get_connection()) as conn:
        rows = conn.execute(
            "SELECT intensity, max_intensity FROM prefecture_observations ORDER BY id"
        ).fetchall()
        parents = conn.execute("SELECT eid, max_intensity FROM earthquakes").fetchall()

    assert rows == [(1, 4), (4, 5)]
    assert parents == [("E1", 5)]


def test_record_earthquakes_deduplicates_missing_report_metadata() -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    for key in ("source", "jma_rdt"):
        item.pop(key)
    db.record_earthquakes([item, item])

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM prefecture_observations").fetchone() == (1,)


def test_record_earthquakes_rolls_back_invalid_batch() -> None:
    db.initialize()
    invalid = _item("Miyagi", "04", 2)
    invalid["prefecture_name"] = None

    with pytest.raises(sqlite3.IntegrityError):
        db.record_earthquakes([_item("Fukushima", "07", 1), invalid])

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM prefecture_observations").fetchone() == (0,)


def test_observations_require_existing_parent() -> None:
    db.initialize()
    with (
        closing(db.get_connection()) as conn,
        pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"),
    ):
        conn.execute(
            """
            INSERT INTO prefecture_observations
                (eid, prefecture, source, reported_at, report_marker)
            VALUES ('missing', 'Fukushima', 'test', '', '')
            """
        )


def test_coordinates_survive_missing_reports_and_accept_revisions() -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    db.record_earthquakes([item], latitude=37.2, longitude=136.7)
    db.record_earthquakes([item])
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT latitude, longitude FROM earthquakes").fetchone() == (
            37.2, 136.7
        )
    db.record_earthquakes([item], latitude=-12.3, longitude=-76.5)
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT latitude, longitude FROM earthquakes").fetchone() == (
            -12.3, -76.5
        )


def test_initialize_adds_coordinates_without_losing_linked_history() -> None:
    db.initialize()
    db.record_earthquakes([_item("Fukushima", "07", 1)])
    with closing(db.get_connection()) as conn, conn:
        conn.execute("ALTER TABLE earthquakes DROP COLUMN latitude")
        conn.execute("ALTER TABLE earthquakes DROP COLUMN longitude")
        conn.execute("ALTER TABLE earthquakes DROP COLUMN depth")

    db.initialize()
    db.initialize()

    with closing(db.get_connection()) as conn:
        assert conn.execute(
            "SELECT eid, latitude, longitude, depth FROM earthquakes"
        ).fetchall() == [("E1", None, None, None)]
        assert conn.execute(
            "SELECT eid, prefecture, intensity FROM prefecture_observations"
        ).fetchall() == [("E1", "Fukushima", 1)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_initialize_adds_depth_and_keeps_coordinates() -> None:
    db.initialize()
    item = _item("Fukushima", "07", 1)
    db.record_earthquakes([item], latitude=37.2, longitude=136.7)
    with closing(db.get_connection()) as conn, conn:
        conn.execute("ALTER TABLE earthquakes DROP COLUMN depth")

    db.initialize()
    db.record_earthquakes([item], depth=10.0)
    db.record_earthquakes([item])

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT latitude, longitude, depth FROM earthquakes").fetchone() == (
            37.2, 136.7, 10.0
        )


@pytest.mark.parametrize("per_prefecture", [False, True])
def test_initialize_discards_old_history_only_once(per_prefecture: bool) -> None:
    with closing(db.get_connection()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE earthquakes (
                eid TEXT PRIMARY KEY, max_intensity INTEGER, reported_at TEXT
            )
            """
        )
        conn.execute("INSERT INTO earthquakes VALUES ('E1', 4, '2026-01-01T00:03:00+09:00')")
        if per_prefecture:
            conn.execute("ALTER TABLE earthquakes ADD COLUMN prefecture TEXT")
            conn.execute("ALTER TABLE earthquakes ADD COLUMN intensity INTEGER")
            conn.execute("UPDATE earthquakes SET prefecture = 'Fukushima', intensity = 3")

    db.initialize()
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM prefecture_observations").fetchone() == (0,)

    db.record_earthquakes([_item("Miyagi", "04", 2)])
    db.initialize()

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT eid, max_intensity FROM earthquakes").fetchall() == [("E1", 4)]
        assert conn.execute(
            "SELECT prefecture, intensity FROM prefecture_observations"
        ).fetchall() == [("Miyagi", 2)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
