from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EARTHQUAKE_", extra="ignore")

    mqtt_host: str = Field("earthquake.mayberry.farm", validation_alias="MQTT_HOST")
    mqtt_port: int = Field(1883, validation_alias="MQTT_PORT")
    mqtt_username: str = Field("japan", validation_alias="MQTT_USERNAME")
    mqtt_password: str = Field("earthquake", validation_alias="MQTT_PASSWORD")

    database: str = Field("/data/earthquake.db", validation_alias="DATABASE")
    data_dir: str = Field("/data", validation_alias="DATA_DIR")
    sqlite_timeout: int = Field(20, validation_alias="SQLITE_TIMEOUT")

    send_mqtt: bool = Field(True, validation_alias="SEND_MQTT")
    load_file: bool = Field(False, validation_alias="LOAD_FILE")
    load_file_path: str = Field("test.json", validation_alias="LOAD_FILE_PATH")
    reset_every_run: bool = Field(False, validation_alias="RESET_EVERY_RUN")

    poll_interval_min: int = Field(30, validation_alias="POLL_INTERVAL_MIN")
    poll_interval_max: int = Field(60, validation_alias="POLL_INTERVAL_MAX")

    log_level: str = Field("INFO", validation_alias="LOG_LEVEL")

    mode: Literal["sender", "receiver"] = Field("sender", validation_alias="MODE")
    receiver_urls: str = Field("", validation_alias="RECEIVER_URLS")
    receiver_port: int = Field(8080, ge=1, le=65535, validation_alias="RECEIVER_PORT")

    @field_validator("receiver_urls")
    @classmethod
    def validate_receiver_urls(cls, value: str) -> str:
        for url in value.split(","):
            if not url.strip():
                continue
            parsed = urlsplit(url.strip())
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("RECEIVER_URLS must contain comma-separated HTTP(S) endpoint URLs")
            _ = parsed.port
        return value

    @property
    def receivers(self) -> list[str]:
        return list(dict.fromkeys(url.strip() for url in self.receiver_urls.split(",") if url.strip()))


settings = Settings()
