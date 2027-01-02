from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from earthquake_mqtt_fetcher import db
from earthquake_mqtt_fetcher.config import settings
from earthquake_mqtt_fetcher.logging import configure_logging, get_logger

log = get_logger("relay")
MAX_BODY_BYTES = 1024 * 1024


class Observation(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    jma_eid: str = Field(min_length=1)
    prefecture_name: str = Field(min_length=1)
    prefecture_code: str | None = None
    prefecture_maxi: int | None = Field(None, ge=0, le=7)
    max_intensity: int | None = Field(None, ge=0, le=7)
    jma_mag: str | None = None
    jma_en_anm: str | None = None
    source: str | None = None
    jma_at: str | None = None
    jma_rdt: str | None = None
    mqtt_timestamp: str | None = None
    jma_ctt: str | None = None


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[Observation] = Field(min_length=1)
    latitude: float | None = Field(None, ge=-90, le=90, allow_inf_nan=False)
    longitude: float | None = Field(None, ge=-180, le=180, allow_inf_nan=False)
    depth: float | None = Field(None, ge=0, le=1000, allow_inf_nan=False)


class ReceiverHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(10)

    def _respond(self, status: int, message: str) -> None:
        body = json.dumps({"message": message}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/earthquakes":
            self._respond(404, "Unknown endpoint")
            return
        try:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Content-Type must be application/json")
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Transfer-Encoding is not supported")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError(f"Content-Length must be between 1 and {MAX_BODY_BYTES}")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body")
            report = Report.model_validate_json(body)
        except (ValueError, ValidationError, OSError) as exc:
            log.warning("Rejected receiver request: %s", exc)
            self._respond(400, "Invalid earthquake report")
            return
        try:
            db.record_earthquakes(
                [item.model_dump() for item in report.items],
                latitude=report.latitude,
                longitude=report.longitude,
                depth=report.depth,
            )
        except sqlite3.Error:
            log.exception("Unable to persist received report")
            self._respond(500, "Database write failed")
            return
        self._respond(200, "Report stored")

    def log_message(self, format: str, *args: Any) -> None:
        log.info(format, *args)


def receive() -> None:
    configure_logging(settings.log_level)
    db.initialize()
    log.warning("Receiver has no authentication; expose it only on a trusted private network")
    # Container peers require this bind; the listener is private-network only.
    with HTTPServer(("0.0.0.0", settings.receiver_port), ReceiverHandler) as server:  # nosec B104
        log.info("Listening for earthquake reports on port %s", settings.receiver_port)
        server.serve_forever()


def deliver_pending() -> None:
    with closing(db.get_connection()) as conn:
        urls = conn.execute("SELECT DISTINCT receiver_url FROM receiver_outbox").fetchall()
        for (url,) in urls:
            rows = conn.execute(
                "SELECT id, payload FROM receiver_outbox "
                "WHERE receiver_url = ? ORDER BY id LIMIT 100",
                (url,),
            ).fetchall()
            for delivery_id, payload in rows:
                try:
                    with requests.post(
                        url,
                        data=payload.encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        timeout=10,
                        allow_redirects=False,
                    ) as response:
                        if not 200 <= response.status_code < 300:
                            raise requests.HTTPError(f"Receiver returned HTTP {response.status_code}")
                except requests.RequestException:
                    log.exception("Delivery to %s failed; retained for retry", url)
                    break
                with conn:
                    conn.execute("DELETE FROM receiver_outbox WHERE id = ?", (delivery_id,))


def send() -> None:
    configure_logging(settings.log_level)
    if settings.mode != "sender":
        log.info("Delivery worker disabled in receiver mode")
        return
    db.initialize()
    # Existing queued deliveries survive removal of RECEIVER_URLS.
    with closing(db.get_connection()) as conn:
        pending = conn.execute("SELECT 1 FROM receiver_outbox LIMIT 1").fetchone()
    if not settings.receivers and not pending:
        log.info("No receivers configured; delivery worker disabled")
        return
    while True:
        try:
            deliver_pending()
        except sqlite3.Error:
            log.exception("Delivery queue iteration failed")
        time.sleep(10)


if __name__ == "__main__":
    send()
