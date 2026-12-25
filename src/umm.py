from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from typing import Iterable
from xml.etree import ElementTree

import pytz
import requests
from bs4 import BeautifulSoup

STOCKHOLM_TZ = pytz.timezone("Europe/Stockholm")


@dataclass(frozen=True)
class UmmEvent:
    unit_label: str  # e.g. F1, F2, F3, R3, R4
    unit_suffix: str | None  # e.g. "G31" for Ringhals 3 generator 1, or None for the whole block
    start: datetime
    stop: datetime
    available_mw: float | None
    unavailable_mw: float | None
    status: str | None
    title: str | None
    link: str | None


_UNIT_NAME_PATTERNS: list[tuple[str, str]] = [
    ("F1", r"forsmark\s*block\s*1"),
    ("F2", r"forsmark\s*block\s*2"),
    ("F3", r"forsmark\s*block\s*3"),
    ("R3", r"ringhals\s*block\s*3"),
    ("R4", r"ringhals\s*block\s*4"),
    ("O3", r"oskarshamn\s*(?:block\s*)?3"),
]


def _parse_umm_datetime(value: str) -> datetime:
    """Parse UMM datetime strings like '27.04.2025 22:00'.

    Nord Pool UMM uses local time formatting in the HTML payload. We interpret it
    as Europe/Stockholm and return a tz-aware datetime.
    """

    dt = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M")
    return STOCKHOLM_TZ.localize(dt)


def _parse_mw(value: str) -> float | None:
    v = (value or "").strip()
    if not v:
        return None
    # Example: '1172 MW'
    v = v.replace("MW", "").strip()
    try:
        return float(v)
    except ValueError:
        return None


def _parse_api_datetime(value: str) -> datetime:
    value = (value or "").strip()
    if not value:
        raise ValueError("empty datetime")

    if value.endswith("Z"):
        value = value[:-1]
        if "." in value:
            head, frac = value.split(".", 1)
            frac = (frac[:6]).ljust(6, "0")
            value = f"{head}.{frac}"
        dt = datetime.fromisoformat(value).replace(tzinfo=pytz.UTC)
    else:
        dt = datetime.fromisoformat(value)

    return dt.astimezone(STOCKHOLM_TZ)


def _looks_cancelled(status: str | None) -> bool:
    if not status:
        return False
    s = status.strip().lower()
    return s in {"dismissed", "cancelled", "canceled"}


def _unit_label_from_unit_name(unit_name: str) -> str | None:
    name = (unit_name or "").strip().lower()
    for label, pattern in _UNIT_NAME_PATTERNS:
        if re.search(pattern, name):
            return label
    return None


def _extract_events_from_message_api(message: dict) -> list[UmmEvent]:
    status = "Outdated" if message.get("isOutdated") else "Active"
    events: list[UmmEvent] = []

    for generation_unit in message.get("generationUnits") or []:
        unit_name = generation_unit.get("productionUnitName") or ""
        unit_label = _unit_label_from_unit_name(unit_name)
        if not unit_label:
            continue

        unit_suffix = None
        name = (generation_unit.get("name") or "").strip()
        if name in {"G31", "G32", "G41", "G42"}:
            unit_suffix = name
        elif unit_label == "O3" and name == "G3":
            unit_suffix = name

        for time_period in generation_unit.get("timePeriods") or []:
            start_value = time_period.get("eventStart")
            stop_value = time_period.get("eventStop")
            if not start_value or not stop_value:
                continue

            events.append(
                UmmEvent(
                    unit_label=unit_label,
                    unit_suffix=unit_suffix,
                    start=_parse_api_datetime(start_value),
                    stop=_parse_api_datetime(stop_value),
                    available_mw=time_period.get("availableCapacity"),
                    unavailable_mw=time_period.get("unavailableCapacity"),
                    status=status,
                    title=None,
                    link=None,
                )
            )

    return events


def _extract_message_reference(link: str | None, guid: str | None) -> tuple[str | None, int | None]:
    candidates = [link or "", guid or ""]
    for candidate in candidates:
        match = re.search(r"messages/([0-9a-fA-F-]+)(?:/(\d+))?", candidate)
        if match:
            message_id = match.group(1)
            version = int(match.group(2)) if match.group(2) else None
            return message_id, version
    return None, None


def _extract_event_from_description_html(description_html: str) -> Iterable[UmmEvent]:
    """Extract one or more UmmEvent from the item description.

    Notes:
    - A single UMM message can list multiple production units.
    - We only care about the nuclear blocks (Forsmark Block1-3, Ringhals block 3-4).
    """

    soup = BeautifulSoup(description_html or "", "html.parser")

    # First table contains metadata incl. Status
    status: str | None = None
    first_table = soup.find("table")
    if first_table:
        for tr in first_table.find_all("tr"):
            th = tr.find("th")
            td = tr.find("td")
            if not th or not td:
                continue
            if th.get_text(strip=True).lower() == "status:":
                status = td.get_text(strip=True)

    if _looks_cancelled(status):
        return []

    # Find the "Production Units" table. The feed may insert another heading
    # (for example "Market participants") before the actual table, so look for
    # the first table after the heading whose header row contains "Unit Name".
    prod_h3 = soup.find(lambda tag: tag.name == "h3" and "production units" in tag.get_text(" ", strip=True).lower())
    prod_table = None
    if prod_h3:
        for table in prod_h3.find_all_next("table"):
            first_row = table.find("tr")
            if not first_row:
                continue
            header_cells = first_row.find_all(["th", "td"])
            header_texts = [cell.get_text(" ", strip=True).lower() for cell in header_cells]
            if "unit name" in header_texts:
                prod_table = table
                break

    if not prod_table:
        return []

    rows = prod_table.find_all("tr")
    if len(rows) < 2:
        return []

    # Header indices
    header = [th.get_text(" ", strip=True).lower() for th in rows[0].find_all(["th", "td"])]

    def idx(col: str) -> int | None:
        try:
            return header.index(col)
        except ValueError:
            return None

    i_unit = idx("unit name")
    i_avail = idx("available capacity")
    i_unavail = idx("unavailable capacity")
    i_from = idx("from")
    i_to = idx("to")

    if i_unit is None:
        return []

    events: list[UmmEvent] = []
    for r in rows[1:]:
        cols = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
        if len(cols) <= i_unit:
            continue

        unit_name = cols[i_unit]

        unit_suffix = None
        # Special case for generators of Ringhals 3 & 4
        if unit_name in ["G31", "G32"]:
            unit_suffix = unit_name
            unit_name = "Ringhals Block 3"
        elif unit_name in ["G41", "G42"]:
            unit_suffix = unit_name
            unit_name = "Ringhals Block 4"
        elif unit_name == "G3":
            unit_suffix = unit_name
            unit_name = "Oskarshamn 3"

        unit_label = _unit_label_from_unit_name(unit_name)

        if not unit_label:
            continue

        start = (
            _parse_umm_datetime(cols[i_from]) if (i_from is not None and len(cols) > i_from and cols[i_from]) else None
        )
        stop = _parse_umm_datetime(cols[i_to]) if (i_to is not None and len(cols) > i_to and cols[i_to]) else None
        available_mw = _parse_mw(cols[i_avail]) if (i_avail is not None and len(cols) > i_avail) else None
        unavailable_mw = _parse_mw(cols[i_unavail]) if (i_unavail is not None and len(cols) > i_unavail) else None

        if not start or not stop:
            continue

        events.append(
            UmmEvent(
                unit_label=unit_label,
                unit_suffix=unit_suffix,
                start=start,
                stop=stop,
                available_mw=available_mw,
                unavailable_mw=unavailable_mw,
                status=status,
                title=None,
                link=None,
            )
        )

    return events


def build_umm_rss_url(*, event_stop_utc: datetime, limit: int = 10000) -> str:
    """Build Nord Pool UMM RSS URL.

    NOTE: Sigge requested eventStartDate to be hardcoded to the earliest date the
    site has data for (2024-04-09), and to keep that exact value (as in the
    example URL).
    """

    assert event_stop_utc.tzinfo is not None

    # Keep EXACT start date (as in the example URL): 2024-04-09T22:00:00.000Z
    event_start_encoded = "2024-04-09T22%3A00%3A00.000Z"

    dt_utc = event_stop_utc.astimezone(pytz.UTC)
    event_stop = dt_utc.strftime("%Y-%m-%dT%H:%M:%S") + ".999Z"
    event_stop_encoded = requests.utils.quote(event_stop, safe="")

    # Keep publicationStartDate exactly as in the example URL too
    publication_start_encoded = "1969-12-31T23%3A00%3A00.000Z"

    return (
        "https://ummrss.nordpoolgroup.com/messages/"
        "?areas=10Y1001A1001A46L"
        "&companies=N02101"
        "&companies=N01256"
        "&companies=N01488"
        "&fuelTypes=nuclear"
        "&status=active"
        f"&publicationStartDate={publication_start_encoded}"
        f"&eventStartDate={event_start_encoded}"
        f"&eventStopDate={event_stop_encoded}"
        f"&limit={limit}"
    )


def fetch_umm_events(
    *,
    event_stop_utc: datetime,
    limit: int = 2000,
) -> tuple[list[UmmEvent], str]:
    """Fetch Nord Pool UMM RSS feed and extract unavailability events.

    Returns: (events, rss_url_used)
    """

    url = build_umm_rss_url(event_stop_utc=event_stop_utc, limit=limit)

    resp = requests.get(url, timeout=20)
    resp.raise_for_status()

    root = ElementTree.fromstring(resp.content)

    events: list[UmmEvent] = []

    # Nord Pool UMM endpoint may return either Atom (<feed><entry>...) or
    # RSS (<rss><item>...) depending on parameters. Handle both formats.
    entries = []
    entries.extend(root.findall(".//{*}entry"))
    entries.extend(root.findall(".//{*}item"))

    for entry in entries:
        title = (entry.findtext("{*}title") or "").strip() or None
        guid = (entry.findtext("{*}guid") or "").strip() or None

        link = None
        # Atom: <link rel="alternate" href="..." /> (attribute)
        # RSS: <link>https://...</link> (text)
        # Try Atom-style first, then fallback to RSS-style text.
        for link_el in entry.findall("{*}link"):
            # Atom link element has href attribute
            href = (link_el.attrib.get("href") or "").strip()
            if href:
                rel = (link_el.attrib.get("rel") or "").strip().lower()
                if not rel or rel == "alternate":
                    link = href
                    break

        if not link:
            # RSS-style link as element text
            link = (entry.findtext("{*}link") or "").strip() or None

        # Atom uses <content>, RSS uses <description>
        content = entry.findtext("{*}content")
        if content is None:
            content = entry.findtext("{*}description") or ""

        # Content is HTML-escaped (e.g. &lt;table&gt;...), so unescape before parsing.
        content_html = unescape(content)

        extracted_events = list(_extract_event_from_description_html(content_html))

        if not extracted_events:
            message_id, version = _extract_message_reference(link, guid)
            if message_id:
                api_resp = requests.get(f"https://ummapi.nordpoolgroup.com/messages/{message_id}", timeout=20)
                api_resp.raise_for_status()
                for message in api_resp.json():
                    if version is not None and message.get("version") != version:
                        continue
                    extracted_events.extend(_extract_events_from_message_api(message))
                    if version is not None:
                        break

        for ev in extracted_events:
            events.append(
                UmmEvent(
                    unit_label=ev.unit_label,
                    unit_suffix=ev.unit_suffix,
                    start=ev.start,
                    stop=ev.stop,
                    available_mw=ev.available_mw,
                    unavailable_mw=ev.unavailable_mw,
                    status=ev.status,
                    title=title,
                    link=link,
                )
            )

    # Sort for stable output
    events.sort(key=lambda e: (e.unit_label, e.start))
    return events, url
