from __future__ import annotations

import os

from earthquake_mqtt_fetcher.config import settings


def main() -> None:
    if settings.mode == "receiver":
        from earthquake_mqtt_fetcher.relay import receive

        receive()
    else:
        # Fixed executable and arguments; no shell or user-provided command.
        os.execv(  # nosec B606
            "/usr/bin/supervisord",
            ["supervisord", "-c", "/app/supervisord.conf", "-n"],
        )


if __name__ == "__main__":
    main()
