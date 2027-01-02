from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from typing import Self

import pytest
import requests
from pydantic import ValidationError

from earthquake_mqtt_fetcher import __main__, db, relay
from earthquake_mqtt_fetcher.config import Settings, settings


def item(eid: str = "E1", intensity: int = 0) -> dict[str, object]:
    return {
        "jma_eid": eid,
        "prefecture_name": "Fukushima",
        "prefecture_code": "07",
        "prefecture_maxi": 0,
        "max_intensity": intensity,
        "jma_mag": "5.0",
        "jma_en_anm": "Region",
        "source": "test",
        "jma_at": "2026-01-01T00:00:00+09:00",
        "jma_rdt": "2026-01-01T00:03:00+09:00",
        "mqtt_timestamp": "2026-01-01T00:05:00+09:00",
        "jma_ctt": "report-1",
    }


@pytest.fixture(autouse=True)
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "mode", "sender")
    monkeypatch.setattr(settings, "receiver_urls", "")
    db.initialize()


@pytest.fixture
def endpoint() -> Iterator[str]:
    with HTTPServer(("127.0.0.1", 0), relay.ReceiverHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/earthquakes"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def queued() -> list[tuple[str, str]]:
    with closing(db.get_connection()) as conn:
        return conn.execute(
            "SELECT receiver_url, payload FROM receiver_outbox ORDER BY id"
        ).fetchall()


def test_forward_new_zero_and_positive_updates_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "receiver_urls", "http://one/earthquakes,http://two/earthquakes")
    first = item()
    db.record_earthquakes([first], latitude=37.2, longitude=136.7)
    db.record_earthquakes([first])
    assert len(queued()) == 2
    positive = {**first, "max_intensity": 2, "jma_ctt": "report-2"}
    db.record_earthquakes([positive])
    rows = queued()
    assert [url for url, _ in rows] == [
        "http://one/earthquakes", "http://two/earthquakes",
        "http://one/earthquakes", "http://two/earthquakes",
    ]
    assert json.loads(rows[0][1]) == {
        "items": [first], "latitude": 37.2, "longitude": 136.7, "depth": None
    }
    assert json.loads(rows[2][1])["items"][0]["prefecture_maxi"] == 0


@pytest.mark.parametrize("mode,urls", [
    ("sender", ""),
    ("receiver", "http://one/earthquakes"),
])
def test_no_forwarding_without_receivers_or_in_receiver_mode(
    mode: str, urls: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mode", mode)
    monkeypatch.setattr(settings, "receiver_urls", urls)
    db.record_earthquakes([item(intensity=2)])
    assert queued() == []


def test_invalid_local_write_rolls_back_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "receiver_urls", "http://one/earthquakes")
    with pytest.raises(sqlite3.IntegrityError):
        db.record_earthquakes([item(), {**item("E2"), "prefecture_name": None}])
    assert queued() == []
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone() == (0,)


def test_http_receiver_preserves_history_and_coordinates(
    endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mode", "receiver")
    first = item(intensity=2)
    report = {"items": [first], "latitude": 37.2, "longitude": 136.7, "depth": 10}
    for _ in range(2):
        assert requests.post(endpoint, json=report, timeout=5).status_code == 200
    revised = {**first, "max_intensity": 4, "jma_ctt": "report-2"}
    # Deliveries queued by an older sender have no depth.
    assert requests.post(endpoint, json={"items": [revised]}, timeout=5).status_code == 200
    with closing(db.get_connection()) as conn:
        assert conn.execute(
            "SELECT eid, max_intensity, latitude, longitude, depth, created_at FROM earthquakes"
        ).fetchall() == [("E1", 4, 37.2, 136.7, 10.0, first["mqtt_timestamp"])]
        assert conn.execute(
            "SELECT intensity, max_intensity, report_marker FROM prefecture_observations ORDER BY id"
        ).fetchall() == [(0, 2, "report-1"), (0, 4, "report-2")]
    assert queued() == []


@pytest.mark.parametrize("payload", [
    {"items": []},
    {"items": [item(), {**item("E2"), "jma_eid": None}]},
    {"items": [item()], "latitude": 91},
    {"items": [item()], "depth": -1},
    {"items": [{**item(), "max_intensity": "2"}]},
])
def test_http_receiver_rejects_invalid_batch_without_writes(
    endpoint: str, payload: object
) -> None:
    assert requests.post(endpoint, json=payload, timeout=5).status_code == 400
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM earthquakes").fetchone() == (0,)


def test_http_database_failure_is_not_acknowledged(
    endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(db, "record_earthquakes", fail)
    assert requests.post(endpoint, json={"items": [item()]}, timeout=5).status_code == 500


def test_retry_survives_restart_and_does_not_block_other_receivers(
    endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sender_db = settings.database
    offline = "http://offline/earthquakes"
    monkeypatch.setattr(settings, "receiver_urls", f"{offline},{endpoint}")
    db.record_earthquakes([item()])
    db.record_earthquakes([{**item(intensity=3), "jma_ctt": "report-2"}])
    db.initialize()
    calls: list[tuple[str, str]] = []

    class Response:
        status_code = 200

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def offline_post(url: str, **kwargs: object) -> Response:
        calls.append((url, str(kwargs["data"])))
        if url == offline:
            raise requests.ConnectionError("offline")
        return Response()

    real_post = requests.post
    monkeypatch.setattr(relay.requests, "post", offline_post)
    relay.deliver_pending()
    assert [url for url, _ in calls].count(offline) == 1
    assert [url for url, _ in calls].count(endpoint) == 2
    assert len(queued()) == 2

    receiver_db = str(tmp_path / "receiver.db")
    monkeypatch.setattr(settings, "database", receiver_db)
    monkeypatch.setattr(settings, "mode", "receiver")
    db.initialize()

    def recovered_post(url: str, **kwargs: object) -> requests.Response:
        monkeypatch.setattr(settings, "database", receiver_db)
        try:
            return real_post(endpoint, **kwargs)
        finally:
            monkeypatch.setattr(settings, "database", sender_db)

    monkeypatch.setattr(settings, "database", sender_db)
    monkeypatch.setattr(relay.requests, "post", recovered_post)
    relay.deliver_pending()
    assert queued() == []
    monkeypatch.setattr(settings, "database", receiver_db)
    with closing(db.get_connection()) as conn:
        assert conn.execute("SELECT max_intensity FROM earthquakes").fetchone() == (3,)
        assert conn.execute("SELECT COUNT(*) FROM prefecture_observations").fetchone() == (2,)


@pytest.mark.parametrize("mode", ["sender", "receiver"])
def test_entrypoint_starts_only_selected_role(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(settings, "mode", mode)
    monkeypatch.setattr(relay, "receive", lambda: calls.append("receiver"))
    monkeypatch.setattr(__main__.os, "execv", lambda *args: calls.append("sender"))
    __main__.main()
    assert calls == [mode]


def test_receiver_configuration_validates_urls() -> None:
    assert Settings(RECEIVER_URLS=" http://one/earthquakes,http://one/earthquakes ").receivers == [
        "http://one/earthquakes"
    ]
    with pytest.raises(ValidationError):
        Settings(RECEIVER_URLS="not-a-url")
    with pytest.raises(ValidationError):
        Settings(MODE="invalid")


def test_receiver_process_never_imports_feed_or_mqtt_or_connects_outbound(
    tmp_path: Path,
) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    script = """
import runpy
import socket
import sys

class NoSenderImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            "earthquake_mqtt_fetcher.jma",
            "earthquake_mqtt_fetcher.mqtt",
            "earthquake_mqtt_fetcher.discovery",
        }:
            raise AssertionError("Receiver imported sender code: " + fullname)

def no_connect(*args, **kwargs):
    raise AssertionError("Receiver attempted an outbound connection")

sys.meta_path.insert(0, NoSenderImports())
socket.socket.connect = no_connect
socket.socket.connect_ex = no_connect
runpy.run_module("earthquake_mqtt_fetcher", run_name="__main__")
"""
    env = {
        **os.environ,
        "MODE": "receiver",
        "RECEIVER_PORT": str(port),
        "DATABASE": str(tmp_path / "process.db"),
        "SEND_MQTT": "1",
        "RECEIVER_URLS": "http://unused/earthquakes",
        "PYTHONPATH": str(Path(db.__file__).parents[1]),
    }
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        url = f"http://127.0.0.1:{port}/earthquakes"
        for _ in range(100):
            if process.poll() is not None:
                pytest.fail(f"Receiver exited: {process.communicate()}")
            try:
                response = requests.post(url, json={"items": [item()]}, timeout=1)
                assert response.status_code == 200
                break
            except requests.ConnectionError:
                time.sleep(0.1)
        else:
            pytest.fail("Receiver did not become responsive")
        with sqlite3.connect(env["DATABASE"]) as conn:
            assert conn.execute("SELECT eid FROM earthquakes").fetchall() == [("E1",)]
            assert conn.execute("SELECT COUNT(*) FROM receiver_outbox").fetchone() == (0,)
    finally:
        process.terminate()
        process.communicate(timeout=5)
