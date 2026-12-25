import http.client
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup
from influxdb_client.client.write.point import Point
from requests import Session

from influxdb import (
    get_datetime_of_extreme,
    write_all_influx_data_to_csv,
    write_to_influx,
)
from models.reactor import (
    REACTOR_OPERATING_DATA_BUCKET,
    REACTOR_OPERATING_DATA_MEASUREMENT,
)
from models.reactor_operating_data import PowerPlantData

from .every import every
from .oskarshamn_3_job import oskarshamn_3_job


def get_reactor_operating_data() -> list[PowerPlantData]:
    DATA_URL = "https://group.vattenfall.com/se/var-verksamhet/vara-energislag/karnkraft/aktuell-karnkraftsproduktion"
    headers = {
        "User-Agent": "Ekorre",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
    }

    session = Session()
    page = session.get(DATA_URL, headers=headers, timeout=(10, 30))
    print(
        f"Reactor source response: status={page.status_code}, "
        f"content_type={page.headers.get('Content-Type', 'unknown')}, bytes={len(page.content)}"
    )
    if not page.ok:
        request_header_names = (
            "User-Agent",
            "Accept",
            "Accept-Language",
            "Accept-Encoding",
            "Connection",
            "Upgrade-Insecure-Requests",
        )
        request_header_summary = ", ".join(
            f"{name}={page.request.headers.get(name, '<not set>')!r}"
            for name in request_header_names
        )
        response_header_names = (
            "Server",
            "CF-Ray",
            "CF-Mitigated",
            "Retry-After",
            "Date",
            "Content-Type",
        )
        response_header_summary = ", ".join(
            f"{name}={page.headers.get(name, '<not present>')!r}"
            for name in response_header_names
        )

        error_soup = BeautifulSoup(page.content, "html.parser")
        title = error_soup.title.get_text(" ", strip=True) if error_soup.title else "<no title>"
        for element in error_soup(["script", "style"]):
            element.decompose()
        body_excerpt = " ".join(error_soup.get_text(" ", strip=True).split())[:500]

        print(f"Reactor source request headers: {request_header_summary}")
        print(f"Reactor source error response headers: {response_header_summary}")
        print(f"Reactor source error page title: {title!r}")
        print(f"Reactor source error page text (first 500 chars): {body_excerpt!r}")
    page.raise_for_status()

    soup = BeautifulSoup(page.content, "html.parser")
    script_tags_with_json = soup.find_all("script", {"type": "application/json"})
    json_contents = [tag.get_text() for tag in script_tags_with_json]
    print(f"Reactor source: found {len(json_contents)} application/json script(s)")

    power_plant_data_list: list[PowerPlantData] = []
    for json_content in json_contents:
        if not json_content:
            continue

        parsed_json = json.loads(json_content)
        if isinstance(parsed_json, list):
            power_plant_data_list.extend(PowerPlantData.from_dict(item) for item in parsed_json)
        else:
            power_plant_data_list.append(PowerPlantData.from_dict(parsed_json))

    block_count = sum(
        len(power_plant_data.blockProductionDataList)
        for power_plant_data in power_plant_data_list
    )
    if block_count == 0:
        raise RuntimeError(
            "Reactor source response contained no production blocks "
            f"(parsed {len(power_plant_data_list)} plant record(s))"
        )

    source_timestamps = sorted({data.timestamp for data in power_plant_data_list})
    print(
        f"Reactor source parsed {len(power_plant_data_list)} plant record(s), "
        f"{block_count} production block(s); timestamp(s): {', '.join(source_timestamps)}"
    )

    return power_plant_data_list


def reactor_operating_data_job():
    print(
        "Fetching reactor operating data 🕒 "
        f"(pid={os.getpid()}, thread={threading.current_thread().name})"
    )
    try:
        power_plant_data_list = get_reactor_operating_data()

    except http.client.RemoteDisconnected as e:
        print(f"Datapoint not added 🔴")
        print(f"Error: {e}")
        return

    source_timestamps = sorted({data.timestamp for data in power_plant_data_list})
    points: list[Point] = []

    datetime_of_last = get_datetime_of_extreme(
        REACTOR_OPERATING_DATA_BUCKET,
        REACTOR_OPERATING_DATA_MEASUREMENT,
        "last",
    )
    if datetime_of_last is None:
        datetime_of_last = datetime.fromtimestamp(0)
    print(f"Latest data in InfluxDB: {datetime_of_last} (from '{REACTOR_OPERATING_DATA_BUCKET}')")

    for power_plant_data in power_plant_data_list:
        for block in power_plant_data.blockProductionDataList:
            point_datetime = datetime.fromisoformat(power_plant_data.timestamp)

            point = (
                Point("reactor_power")
                .tag("block", block.name)
                .field(block.unit, block.production)
                .field("percent", block.percent)
                .time(
                    point_datetime,
                    write_precision="s",
                )
            )

            # if datetime_of_last has no timezone, set it to the same as point_datetime
            if datetime_of_last.tzinfo is None:
                datetime_of_last = datetime_of_last.replace(tzinfo=point_datetime.tzinfo)
                print(f"Warning: datetime_of_last had no timezone, setting to {datetime_of_last.tzinfo}")

            # Check if the point already exists in InfluxDB
            if point_datetime.replace(microsecond=0) > datetime_of_last.replace(microsecond=0):
                points.append(point)
                print(
                    f"Adding datapoint 🟢 {block.name}: {power_plant_data.timestamp}, {block.production:.0f} {block.unit}, {block.percent:.1f} %"
                )
            else:
                print(
                    f"Datapoint not newer than latest data 🔵 {block.name}: {power_plant_data.timestamp}, {block.production:.0f} {block.unit}, {block.percent:.1f} %"
                )

    # Write the points to InfluxDB
    if len(points) == 0:
        print(
            f"No new data to write to InfluxDB 🔵 "
            f"(0 newer blocks; source timestamp(s): {', '.join(source_timestamps)}; "
            f"latest InfluxDB timestamp: {datetime_of_last})"
        )
        return
    print(f"Writing {len(points)} new datapoints to InfluxDB 🟢")
    write_to_influx(points, REACTOR_OPERATING_DATA_BUCKET)


def export_all_data_job():
    print("Export all data 🕒")

    filepath = Path("data_export/reactor_operating_data_export.csv")

    count = write_all_influx_data_to_csv(
        REACTOR_OPERATING_DATA_BUCKET, REACTOR_OPERATING_DATA_MEASUREMENT, "MW", filepath
    )

    print(f"Exported data {count} data points to file {filepath} 🟢")


# Check if the NO_FETCH_REACTOR_DATA=1 environment variable is set.
if os.getenv("NO_FETCH_REACTOR_DATA") == "1":
    print("Skipping reactor operating data fetch 🔴")
else:
    REFRESH_INTERVAL_FETCH_DATA = 3 * 60  # Every 3 minutes
    REFRESH_INTERVAL_OSKARSHAMN_3 = 60  # Every minute
    threading.Thread(
        target=lambda: every(REFRESH_INTERVAL_FETCH_DATA, reactor_operating_data_job),
        name="reactor-data-fetch",
        daemon=True,
    ).start()

    threading.Thread(
        target=lambda: every(REFRESH_INTERVAL_OSKARSHAMN_3, oskarshamn_3_job),
        name="oskarshamn-3-data-fetch",
        daemon=True,
    ).start()

    REFRESH_INTERVAL_EXPORT_DATA = 1 * 60 * 60  # Every 1 hour
    threading.Thread(
        target=lambda: every(REFRESH_INTERVAL_EXPORT_DATA, export_all_data_job),
        name="reactor-data-export",
        daemon=True,
    ).start()
