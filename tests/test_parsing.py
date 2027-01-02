from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from earthquake_mqtt_fetcher import db, jma
from earthquake_mqtt_fetcher.config import settings
from earthquake_mqtt_fetcher.workers import atom_worker, json_worker

SAMPLE: list[dict[str, object]] = [
    {
        "ctt": "20260925084932",
        "eid": "20260925084652",
        "rdt": "2026-09-25T08:49:00+09:00",
        "at": "2026-09-25T08:46:00+09:00",
        "mag": "2.9",
        "maxi": "2",
        "en_anm": "Aizu, Fukushima Prefecture",
        "int": [
            {"code": "07", "maxi": "1", "city": [{"code": "0736800", "maxi": "1"}]},
            {"code": "04", "maxi": "2", "city": []},
        ],
    }
]


def test_parse_json_expands_every_prefecture() -> None:
    groups = jma.parse_json(SAMPLE, last_seen="20260101000000")
    assert len(groups) == 1
    names = {item["prefecture_name"] for item in groups[0]["items"]}
    assert names == {"Fukushima", "Miyagi"}


def test_parse_json_captures_intensity_and_magnitude() -> None:
    groups = jma.parse_json(SAMPLE, last_seen="0")
    fukushima = next(i for i in groups[0]["items"] if i["prefecture_name"] == "Fukushima")
    assert fukushima["prefecture_maxi"] == 1
    assert fukushima["max_intensity"] == 2
    assert fukushima["jma_mag"] == "2.9"
    assert fukushima["jma_en_anm"] == "Aizu, Fukushima Prefecture"


def test_parse_json_skips_already_seen() -> None:
    assert jma.parse_json(SAMPLE, last_seen="20260925084932") == []


def test_newest_json_marker() -> None:
    assert jma.newest_json_marker(SAMPLE) == "20260925084932"


def test_parse_intensity_handles_scale_suffixes() -> None:
    assert jma.parse_intensity("5+") == 5
    assert jma.parse_intensity("5-") == 5
    assert jma.parse_intensity("") is None
    assert jma.parse_intensity(None) is None


@pytest.mark.parametrize(
    ("coordinate", "expected"),
    [
        ("+37.2+136.7-10000/", (37.2, 136.7, 10.0)),
        ("-12.345-076.543+0/", (-12.345, -76.543, 0.0)),
        ("+00.0+000.0/", (0.0, 0.0, None)),
        ("+37.2+136.7+500/", (37.2, 136.7, None)),
        (None, (None, None, None)),
        ("", (None, None, None)),
        ("invalid", (None, None, None)),
        ("+91.0+181.0-10000/", (None, None, None)),
    ],
)
def test_json_epicenter_is_separate_from_mqtt_items(
    coordinate: str | None, expected: tuple[float | None, float | None, float | None]
) -> None:
    original = jma.parse_json(SAMPLE, "0")[0]
    group = jma.parse_json([{**SAMPLE[0], "cod": coordinate}], "0")[0]
    assert (group["latitude"], group["longitude"], group["depth"]) == expected
    for item, original_item in zip(group["items"], original["items"], strict=True):
        assert item.keys() == original_item.keys()
        assert "latitude" not in item
        assert "longitude" not in item
        assert "depth" not in item


@pytest.mark.parametrize(
    ("code", "expected"),
    [("743", "Amakusa and Ashikita Region,  Kumamoto Prefecture"), ("000", None)],
)
def test_atom_region_is_never_japanese(code: str, expected: str | None) -> None:
    items = jma.parse_atom_xml(f"""
        <Report><Body>
          <Earthquake><Hypocenter><Area>
            <Name>熊本県天草・芦北地方</Name><Code type="震央地名">{code}</Code>
          </Area></Hypocenter></Earthquake>
          <Intensity><Observation><Pref><Code>43</Code></Pref></Observation></Intensity>
        </Body></Report>
    """)
    assert [item["jma_en_anm"] for item in items] == [expected]


@pytest.mark.parametrize("worker", [json_worker, atom_worker])
def test_workers_store_epicenter_without_publishing_it(
    worker: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "send_mqtt", True)
    monkeypatch.setattr(settings, "receiver_urls", "http://receiver/earthquakes")
    monkeypatch.setattr(jma, "load_state", lambda name: {"last_seen": "0"})
    monkeypatch.setattr(jma, "save_state", lambda *args: None)
    monkeypatch.setattr(jma, "feed_modified", lambda *args: True)
    monkeypatch.setattr(jma, "fetch_json", lambda: [{**SAMPLE[0], "cod": "+37.2+136.7-10000/"}])
    feed = SimpleNamespace(
        entries=[{"title": "震源・震度に関する情報", "updated": "20260925084932", "id": "test"}]
    )
    monkeypatch.setattr(jma, "fetch_atom", lambda: feed)
    monkeypatch.setattr(jma, "fetch_atom_entry", lambda url: """
        <Report xmlns:jmx_eb="http://xml.kishou.go.jp/jmaxml1/elementBasis1/">
          <Head><EventID>E1</EventID></Head>
          <Body>
            <Earthquake><Hypocenter><Area>
              <jmx_eb:Coordinate description="epicenter">+37.2+136.7-10000/</jmx_eb:Coordinate>
            </Area></Hypocenter></Earthquake>
            <Intensity><Observation><MaxInt>2</MaxInt>
              <Pref><Code>07</Code><MaxInt>1</MaxInt></Pref>
            </Observation></Intensity>
          </Body>
        </Report>
    """)
    messages: list[jma.mqtt.Message] = []
    monkeypatch.setattr(jma.mqtt, "publish", messages.extend)
    db.initialize()

    if worker is json_worker:
        json_worker.run_once()
    else:
        atom_worker.run_once()

    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT latitude, longitude, depth FROM earthquakes").fetchall() == [
            (37.2, 136.7, 10.0)
        ]
        forwarded = conn.execute("SELECT payload FROM receiver_outbox").fetchall()
        assert len(forwarded) == 1
        assert json.loads(forwarded[0][0])["latitude"] == 37.2
        assert json.loads(forwarded[0][0])["longitude"] == 136.7
        assert json.loads(forwarded[0][0])["depth"] == 10.0
    payloads = [json.loads(payload) for topic, payload, _ in messages if topic.startswith("earthquake/")]
    assert payloads
    for payload in payloads:
        assert "latitude" not in payload
        assert "longitude" not in payload
        assert "depth" not in payload
