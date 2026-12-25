import math
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from influxdb_client.client.write.point import Point

from influxdb import write_to_influx
from models.reactor import REACTOR_OPERATING_DATA_BUCKET

OSKARSHAMN_3_DATA_URL = "https://okg.se/.netlify/functions/getReactorOutput"
OSKARSHAMN_3_RATED_POWER_MW = 1450
OSKARSHAMN_3_LABEL = "O3"


def parse_oskarshamn_3_output(payload: object) -> tuple[float, datetime]:
    if not isinstance(payload, dict):
        raise ValueError("Response is not a JSON object")

    value = payload.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid reactor output value: {value!r}")

    value_date = payload.get("valueDate")
    if not isinstance(value_date, str):
        raise ValueError(f"Invalid reactor output date: {value_date!r}")

    observed_at = datetime.fromisoformat(value_date)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=ZoneInfo("Europe/Stockholm"))

    return float(value), observed_at


def fetch_oskarshamn_3_output() -> tuple[float, datetime]:
    response = requests.get(OSKARSHAMN_3_DATA_URL, timeout=(10, 20))
    print(
        "Oskarshamn 3 source response: "
        f"status={response.status_code}, "
        f"content_type={response.headers.get('Content-Type', 'unknown')}, "
        f"bytes={len(response.content)}"
    )
    response.raise_for_status()
    return parse_oskarshamn_3_output(response.json())


def oskarshamn_3_job() -> None:
    print(
        "Fetching Oskarshamn 3 reactor operating data 🕒 "
        f"(pid={os.getpid()}, thread={threading.current_thread().name})"
    )
    try:
        production_mw, observed_at = fetch_oskarshamn_3_output()
        production_percent = production_mw / OSKARSHAMN_3_RATED_POWER_MW * 100
        print(
            "Oskarshamn 3 source parsed: "
            f"{observed_at.isoformat()}, {production_mw:.0f} MW, {production_percent:.1f} %"
        )
        point = (
            Point("reactor_power")
            .tag("block", OSKARSHAMN_3_LABEL)
            .field("MW", production_mw)
            .field("percent", production_percent)
            .time(observed_at, write_precision="s")
        )
        print(
            "Writing Oskarshamn 3 datapoint 🟢 "
            f"{observed_at.isoformat()}, {production_mw:.0f} MW, {production_percent:.1f} %"
        )
        write_to_influx(point, REACTOR_OPERATING_DATA_BUCKET)
    except Exception as error:
        print(f"Oskarshamn 3 optional data unavailable: {error}")
