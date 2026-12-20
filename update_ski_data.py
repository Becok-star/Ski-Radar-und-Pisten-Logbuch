#!/usr/bin/env python3
"""Fetch ski-area feeds and Open-Meteo data into a static-site JSON file."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "resorts.json"
DEFAULT_OUTPUT = SCRIPT_DIR / "ski_data.json"
USER_AGENT = "SkiPlannerDataUpdater/1.0 (static-site data refresh)"
SKIGEBIETE_KEY = "SKIGEBIETE"
VALID_FIELDS = {
    "operating_status",
    "lifts_open",
    "lifts_total",
    "pistes_open_count",
    "pistes_total_count",
    "snow_depth_valley_cm",
    "snow_depth_mountain_cm",
    "snowfall_24h_cm",
    "weather_condition",
    "temperature_c",
    "wind_kmh",
    "visibility_m",
}
INTEGER_FIELDS = {
    "lifts_open",
    "lifts_total",
    "pistes_open_count",
    "pistes_total_count",
    "visibility_m",
}
FIELD_PATHS = {
    "operating_status": ("operating_status",),
    "lifts_open": ("lifts", "open"),
    "lifts_total": ("lifts", "total"),
    "pistes_open_count": ("pistes_count", "open"),
    "pistes_total_count": ("pistes_count", "total"),
    "snow_depth_valley_cm": ("snow_depth_cm", "valley"),
    "snow_depth_mountain_cm": ("snow_depth_cm", "mountain"),
    "snowfall_24h_cm": ("snowfall_24h_cm",),
    "weather_condition": ("weather", "condition"),
    "temperature_c": ("weather", "temperature_c"),
    "wind_kmh": ("weather", "wind_kmh"),
    "visibility_m": ("weather", "visibility_m"),
}
OUTPUT_FIELDS = {
    "operating_status": "status",
    "lifts_open": "lifts_open",
    "lifts_total": "lifts_total",
    "pistes_open_count": "pistes_open_count",
    "pistes_total_count": "pistes_total_count",
    "snow_depth_valley_cm": "snow_valley_cm",
    "snow_depth_mountain_cm": "snow_mountain_cm",
    "snowfall_24h_cm": "new_snow_cm",
    "weather_condition": "weather",
    "temperature_c": "temp_c",
    "wind_kmh": "wind",
}
AUSTRIAN_REGIONS = (
    "Oberösterreich",
    "Niederösterreich",
    "Steiermark",
    "Salzburg",
    "Tirol",
    "Kärnten",
    "Vorarlberg",
    "Wien",
    "Burgenland",
)
LOG = logging.getLogger("ski_data")
TRANSIENT_WEATHER_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
StatusParser = Callable[
    [str, dict[str, Any], float],
    tuple[dict[str, Any], list[str]],
]


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""
    return datetime.now(timezone.utc)


def format_timestamp(value: datetime) -> str:
    """Serialize timestamps consistently for the JSON consumer."""
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def project_path(value: str | Path) -> Path:
    """Resolve relative config/output paths beside this script."""
    path = Path(value)
    return path if path.is_absolute() else SCRIPT_DIR / path


def load_config(path: Path) -> dict[str, Any]:
    """Read and validate the user's resort list."""
    with path.open("r", encoding="utf-8") as file:
        config = json.load(file)

    if not isinstance(config, dict):
        raise ValueError("Die Konfiguration muss ein JSON-Objekt sein.")
    resorts = config.get(SKIGEBIETE_KEY, config.get("resorts"))
    if not isinstance(resorts, list):
        raise ValueError(
            f"Die Konfiguration muss eine {SKIGEBIETE_KEY}-Liste enthalten."
        )
    config["resorts"] = resorts

    timeout = config.get("request_timeout_seconds", 15)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise ValueError("request_timeout_seconds muss eine positive Zahl sein.")

    seen_ids: set[str] = set()
    for index, resort in enumerate(config["resorts"]):
        prefix = f"resorts[{index}]"
        if not isinstance(resort, dict):
            raise ValueError(f"{prefix} muss ein Objekt sein.")
        for key in ("id", "name", "region", "country"):
            if not isinstance(resort.get(key), str) or not resort[key].strip():
                raise ValueError(f"{prefix}.{key} muss eine nicht-leere Zeichenkette sein.")
        if resort["id"] in seen_ids:
            raise ValueError(f"Die Gebiets-ID {resort['id']!r} ist mehrfach vergeben.")
        seen_ids.add(resort["id"])

        active = resort.get("active", True)
        if not isinstance(active, bool):
            raise ValueError(f"{prefix}.active muss true oder false sein.")

        has_coordinates = "latitude" in resort or "longitude" in resort
        if has_coordinates:
            latitude = resort.get("latitude")
            longitude = resort.get("longitude")
            if (
                not isinstance(latitude, (int, float))
                or isinstance(latitude, bool)
                or not -90 <= latitude <= 90
                or not isinstance(longitude, (int, float))
                or isinstance(longitude, bool)
                or not -180 <= longitude <= 180
            ):
                raise ValueError(f"{prefix} benötigt gültige latitude- und longitude-Werte.")

        feed_url = resort.get("feed_url")
        if feed_url is not None and (
            not isinstance(feed_url, str)
            or urllib.parse.urlparse(feed_url).scheme != "https"
        ):
            raise ValueError(f"{prefix}.feed_url muss leer oder eine HTTPS-URL sein.")

        status_url = resort.get("status_url")
        if status_url is not None and (
            not isinstance(status_url, str)
            or urllib.parse.urlparse(status_url).scheme != "https"
            or not urllib.parse.urlparse(status_url).netloc
        ):
            raise ValueError(f"{prefix}.status_url muss leer oder eine vollständige HTTPS-URL sein.")
        for url_field in ("summary_url", "pistes_status_url"):
            source_url = resort.get(url_field)
            if source_url is not None and (
                not isinstance(source_url, str)
                or urllib.parse.urlparse(source_url).scheme != "https"
                or not urllib.parse.urlparse(source_url).netloc
            ):
                raise ValueError(
                    f"{prefix}.{url_field} muss leer oder eine vollständige HTTPS-URL sein."
                )
        status_note = resort.get("status_note")
        if status_note is not None and not isinstance(status_note, str):
            raise ValueError(f"{prefix}.status_note muss Text oder null sein.")
        discovery_quality = resort.get("discovery_quality")
        if discovery_quality is not None and discovery_quality not in {
            "live_html_or_embedded", "js_only", "no_machine_source",
            "region_only", "transport_error", "blocked",
        }:
            raise ValueError(f"{prefix}.discovery_quality ist ungültig.")
        website_url = resort.get("website_url")
        if website_url is not None and (
            not isinstance(website_url, str)
            or urllib.parse.urlparse(website_url).scheme != "https"
            or not urllib.parse.urlparse(website_url).netloc
        ):
            raise ValueError(f"{prefix}.website_url muss leer oder eine vollständige HTTPS-URL sein.")
        scraper = resort.get("scraper")
        if scraper is not None and (
            not isinstance(scraper, str) or scraper not in VALID_SCRAPERS
        ):
            raise ValueError(f"{prefix}.scraper muss einer der bekannten Parser sein.")
        if scraper and not status_url:
            raise ValueError(f"{prefix}.scraper benötigt eine status_url.")
        if not active and (status_url is not None or scraper is not None):
            raise ValueError(
                f"{prefix}: inaktive Gebiete müssen status_url und scraper auf null setzen."
            )

        field_map = resort.get("field_map", {})
        if not isinstance(field_map, dict):
            raise ValueError(f"{prefix}.field_map muss ein Objekt sein.")
        unknown_fields = set(field_map) - VALID_FIELDS
        if unknown_fields:
            raise ValueError(f"{prefix}.field_map enthält unbekannte Felder: {sorted(unknown_fields)}")
        if any(not isinstance(path, str) or not path for path in field_map.values()):
            raise ValueError(f"{prefix}.field_map-Pfade müssen nicht-leere Zeichenketten sein.")

    return config


def fetch_json(url: str, timeout: float) -> dict[str, Any]:
    """Fetch a JSON object with a timeout and a descriptive user agent."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Die Datenquelle hat kein JSON-Objekt zurückgegeben.")
    return payload


def fetch_html(
    url: str, timeout: float, extra_headers: dict[str, str] | None = None
) -> tuple[str, str]:
    """Fetch an official HTML page and return its text and final URL."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
    }
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        try:
            page = body.decode(charset, errors="replace")
        except LookupError:
            page = body.decode("utf-8", errors="replace")
        return page, response.geturl()


class VisibleTextParser(HTMLParser):
    """Collect readable page text while ignoring scripts and styles."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._ignored_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._ignored_tags and tag == self._ignored_tags[-1]:
            self._ignored_tags.pop()

    def handle_data(self, data: str) -> None:
        if not self._ignored_tags and data.strip():
            self.parts.append(data.strip())


class HTMXEndpointParser(HTMLParser):
    """Find the official lift and piste fragments embedded in HIWU pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.endpoints: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        endpoint = values.get("hx-get")
        if not endpoint:
            return
        layout = urllib.parse.parse_qs(urllib.parse.urlparse(endpoint).query).get(
            "outputlayout", [None]
        )[0]
        if layout in {"lifts", "slopes"}:
            self.endpoints[layout] = endpoint


class StatusRowsParser(HTMLParser):
    """Count rows marked open, closed, or under maintenance."""

    STATUS_CLASSES = {
        "item-status-open": "open",
        "item-status-closed": "closed",
        "item-status-maintenance": "maintenance",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.statuses: list[str] = []
        self._in_row = False
        self._row_status: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._in_row = True
            self._row_status = None
        elif tag == "td" and self._in_row:
            classes = (dict(attrs).get("class") or "").split()
            for class_name, status in self.STATUS_CLASSES.items():
                if class_name in classes:
                    self._row_status = status
                    break

    def handle_endtag(self, tag: str) -> None:
        if tag == "tr" and self._in_row:
            if self._row_status:
                self.statuses.append(self._row_status)
            self._in_row = False
            self._row_status = None


class AnchorCounterParser(HTMLParser):
    """Read live numeric counters from anchors linked to a known status page."""

    TARGETS = {
        "dachstein_lifts": "/pistenplan-geoeffnete-anlagen",
        "dachstein_pistes": "winter.intermaps.com/dachstein_west",
        "nassfeld_lifts": "/Skigebiet-Nassfeld/Anlagen",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.counters: dict[str, list[str]] = {}
        self._active_target: str | None = None
        self._active_text: list[str] = []
        self._ignored_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = (dict(attrs).get("href") or "").casefold()
            for target, marker in self.TARGETS.items():
                if marker.casefold() in href:
                    self._active_target = target
                    self._active_text = []
                    self._ignored_tags = []
                    break
            return
        if self._active_target and tag in {"svg", "style", "script"}:
            self._ignored_tags.append(tag)

    def handle_data(self, data: str) -> None:
        if self._active_target and not self._ignored_tags:
            self._active_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._active_target:
            return
        if self._ignored_tags and tag == self._ignored_tags[-1]:
            self._ignored_tags.pop()
            return
        if tag != "a":
            return
        self.counters.setdefault(self._active_target, []).append(
            " ".join(self._active_text)
        )
        self._active_target = None
        self._active_text = []
        self._ignored_tags = []


class NassfeldStatusParser(HTMLParser):
    """Count explicitly marked open entries from Nassfeld's status tables."""

    SECTIONS = {"allLift", "allSlopes"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open_counts = {"allLift": 0, "allSlopes": 0}
        self.status_counts = {"allLift": 0, "allSlopes": 0}
        self._section: str | None = None
        self._in_row = False
        self._row_is_open = False
        self._row_has_status = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "section" and values.get("id") in self.SECTIONS:
            self._section = values["id"]
        elif self._section and tag == "tr":
            self._in_row = True
            self._row_is_open = False
        elif self._section and self._in_row and tag in {"span", "i"}:
            classes = (values.get("class") or "").split()
            if "status-open" in classes or "status-closed" in classes:
                self._row_has_status = True
            if "status-open" in classes:
                self._row_is_open = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "tr" and self._section and self._in_row:
            if self._row_has_status:
                self.status_counts[self._section] += 1
            if self._row_is_open:
                self.open_counts[self._section] += 1
            self._in_row = False
            self._row_is_open = False
            self._row_has_status = False
        elif tag == "section" and self._section:
            self._section = None


class TurracherStatusRowsParser(HTMLParser):
    """Count Turracher lift and piste rows only when explicitly status-marked."""

    LIFT_TYPES = re.compile(
        r"\b(?:Skilift|Sesselbahn|Seilbahn|Kombibahn)\b", re.IGNORECASE
    )
    PISTE_TYPES = re.compile(r"\b(?:Skipiste|Skiroute|Nachtpiste)\b", re.IGNORECASE)
    OPEN = re.compile(r"\b(?:offen|geöffnet|open|opened)\b", re.IGNORECASE)
    CLOSED = re.compile(r"\b(?:geschlossen|closed)\b", re.IGNORECASE)

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.statuses: list[str] = []
        self.piste_statuses: list[str] = []
        self._cells: list[str] = []
        self._cell_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "tr":
            self._cells = []
        elif tag == "td":
            self._cell_parts = []
        elif tag == "img" and self._cell_parts is not None and values.get("alt"):
            self._cell_parts.append(values["alt"] or "")

    def handle_data(self, data: str) -> None:
        if self._cell_parts is not None and data.strip():
            self._cell_parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell_parts is not None:
            self._cells.append(" ".join(self._cell_parts))
            self._cell_parts = None
        elif tag == "tr" and self._cells:
            row = " ".join(self._cells)
            lift_type = " ".join(self._cells[1:])
            piste_type = self._cells[1] if len(self._cells) > 1 else ""
            if self.LIFT_TYPES.search(lift_type):
                if self.OPEN.search(row):
                    self.statuses.append("open")
                elif self.CLOSED.search(row):
                    self.statuses.append("closed")
            elif self.PISTE_TYPES.search(piste_type):
                if self.OPEN.search(row):
                    self.piste_statuses.append("open")
                elif self.CLOSED.search(row):
                    self.piste_statuses.append("closed")
            self._cells = []


class SkiGasteinStatusParser(HTMLParser):
    """Count explicitly marked lifts in Ski Gastein's per-resort tables."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.statuses: dict[str, list[str]] = {}
        self._area: str | None = None
        self._in_lift_table = False
        self._div_stack: list[tuple[str | None, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "div":
            return
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        self._div_stack.append((self._area, self._in_lift_table))
        area_match = re.search(r"(?:^|\s)resort-([A-Z]{2,3})(?:\s|$)", values.get("class") or "")
        if "liftresortwrap" in classes:
            self._area = area_match.group(1) if area_match else None
            self._in_lift_table = True
        elif "sloperesortwrap" in classes:
            self._area = area_match.group(1) if area_match else None
            self._in_lift_table = False
        if self._in_lift_table and self._area:
            if "openlifts" in classes:
                self.statuses.setdefault(self._area, []).append("open")
            elif "closedlifts" in classes:
                self.statuses.setdefault(self._area, []).append("closed")

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._div_stack:
            self._area, self._in_lift_table = self._div_stack.pop()


class NordketteStatusRowsParser(HTMLParser):
    """Count Nordkette list entries from their live open/closed icons."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[dict[str, Any]] = []
        self._section: dict[str, Any] | None = None
        self._div_markers: list[tuple[str | None, dict[str, Any] | None]] = []
        self._heading_parts: list[str] | None = None
        self._row_status: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = set((dict(attrs).get("class") or "").split())
        if tag == "div":
            marker: str | None = None
            previous_section = self._section
            if "livedata-item" in classes:
                self._section = {"heading": "", "statuses": []}
                marker = "section"
            elif self._section is not None and "livedata-headline" in classes:
                self._heading_parts = []
                marker = "heading"
            elif self._section is not None and "livedata-list-item" in classes:
                self._row_status = None
                marker = "row"
            self._div_markers.append((marker, previous_section))
        if self._section is not None:
            if "open" in classes:
                self._row_status = "open"
            elif "closed" in classes:
                self._row_status = "closed"

    def handle_data(self, data: str) -> None:
        if self._heading_parts is not None and data.strip():
            self._heading_parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag != "div" or not self._div_markers:
            return
        marker, previous_section = self._div_markers.pop()
        if marker == "heading" and self._section is not None:
            self._section["heading"] = " ".join(self._heading_parts or [])
            self._heading_parts = None
        elif marker == "row" and self._section is not None:
            if self._row_status:
                self._section["statuses"].append(self._row_status)
            self._row_status = None
        elif marker == "section" and self._section is not None:
            self.sections.append(self._section)
            self._section = previous_section


class LabelValueParser(HTMLParser):
    """Collect adjacent labelled values from status cards without crossing cards."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, list[str]] = {}
        self._pending_label: str | None = None
        self._target: str | None = None
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "p":
            return
        classes = set((dict(attrs).get("class") or "").split())
        if "label" in classes:
            self._target = "label"
            self._parts = []
        elif "value" in classes and self._pending_label:
            self._target = "value"
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._target and data.strip():
            self._parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag != "p" or not self._target:
            return
        value = " ".join(self._parts)
        if self._target == "label":
            self._pending_label = value
        elif self._pending_label:
            self.values.setdefault(self._pending_label, []).append(value)
            self._pending_label = None
        self._target = None
        self._parts = []


def html_text(page: str) -> str:
    """Return normalized visible text from an official status page."""
    parser = VisibleTextParser()
    parser.feed(page)
    return " ".join(parser.parts)


def status_from_counts(counts: list[tuple[int, int]]) -> str | None:
    """Derive a single operating status from available open/total pairs."""
    total_open = sum(open_count for open_count, _ in counts)
    total_count = sum(total_count for _, total_count in counts)
    if total_count == 0:
        return None
    if total_open == 0:
        return "closed"
    if total_open == total_count:
        return "open"
    return "partial"


def _read_pair(text: str, pattern: str) -> tuple[int, int] | None:
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def has_status_timestamp(text: str) -> bool:
    """Require a date directly associated with a status-update label."""
    return re.search(
        r"\b(?:letztes update|last update|aktualisiert am|updated at)\b"
        r"\s*:?\s*\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?",
        text,
        re.I,
    ) is not None


def parse_tauplitz_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Tauplitz's published lift, piste-count, and snow-range figures."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"(\d+)\s+von\s+(\d+)\s+Anlagen")
    pistes = _read_pair(text, r"(\d+)\s+von\s+(\d+)\s+Pisten")
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
    else:
        warnings.append("Liftzahlen fehlen auf der offiziellen Tauplitz-Seite.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
    else:
        warnings.append("Pistenzahlen fehlen auf der offiziellen Tauplitz-Seite.")

    snow = re.search(
        r"(\d+(?:[,.]\d+)?)\s*[-–]\s*(\d+(?:[,.]\d+)?)\s*cm\s+Schneehöhe",
        text,
        re.IGNORECASE,
    )
    if snow:
        fields["snow_depth_valley_cm"] = float(snow.group(1).replace(",", "."))
        fields["snow_depth_mountain_cm"] = float(snow.group(2).replace(",", "."))
        warnings.append(
            "Die Quelle veröffentlicht nur einen Schneehöhenbereich; "
            "dessen untere/obere Grenze wird als Tal/Berg angenähert."
        )
    else:
        warnings.append("Schneehöhen fehlen auf der offiziellen Tauplitz-Seite.")

    counts = [pair for pair in (lifts, pistes) if pair]
    status = status_from_counts(counts)
    if status:
        fields["operating_status"] = status
    return fields, warnings


def parse_hiwu_status_page(
    page: str, resort: dict[str, Any], timeout: float
) -> tuple[dict[str, Any], list[str]]:
    """Load and parse HIWU's official HTMX lift and piste status fragments."""
    endpoint_parser = HTMXEndpointParser()
    endpoint_parser.feed(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    base_url = resort["status_url"]
    base_host = urllib.parse.urlparse(base_url).netloc
    pairs: list[tuple[int, int]] = []

    for layout, open_field, total_field in (
        ("lifts", "lifts_open", "lifts_total"),
        ("slopes", "pistes_open_count", "pistes_total_count"),
    ):
        endpoint = endpoint_parser.endpoints.get(layout)
        if not endpoint:
            warnings.append(f"Die offizielle HIWU-Seite enthält keinen {layout}-Status.")
            continue
        fragment_url = urllib.parse.urljoin(base_url, endpoint)
        parsed_url = urllib.parse.urlparse(fragment_url)
        if parsed_url.scheme != "https" or parsed_url.netloc != base_host:
            warnings.append(f"Der {layout}-Status verweist auf eine unerwartete Quelle.")
            continue
        fragment, _ = fetch_html(
            fragment_url, timeout, {"HX-Request": "true"}
        )
        rows = StatusRowsParser()
        rows.feed(fragment)
        total = len(rows.statuses)
        opened = rows.statuses.count("open")
        if not total:
            warnings.append(f"Keine verwertbaren {layout}-Statuszeilen gefunden.")
            continue
        fields[open_field] = opened
        fields[total_field] = total
        pairs.append((opened, total))

    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.append("Auf der HIWU-Statusseite sind keine Schneehöhen angegeben.")
    return fields, warnings


def parse_schladming_dachstein_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse lift and piste counts from Schladming-Dachstein's live status."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    resort_id = resort["id"]

    if resort_id == "riesneralm":
        lifts = _read_pair(text, r"facilities\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)")
        pistes = _read_pair(text, r"slopes\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)")
    else:
        label = "4-Mountain Ski Area Schladming" if resort_id == "planai-hochwurzen" else resort["name"]
        lifts = None
        pistes = None
        for match in re.finditer(re.escape(label), text, re.IGNORECASE):
            section = text[match.end():match.end() + 1800]
            section_lifts = _read_pair(
                section, r"facilities\s+(\d+)\s+of\s+(\d+)"
            )
            section_pistes = _read_pair(
                section, r"slopes\s+(\d+)\s+of\s+(\d+)"
            )
            if section_lifts or section_pistes:
                lifts, pistes = section_lifts, section_pistes
                break

    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Liftzahlen fehlen auf der Schladming-Dachstein-Seite.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.append(pistes)
    else:
        warnings.append("Pistenzahlen fehlen auf der Schladming-Dachstein-Seite.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.append("Auf dieser Statusseite sind keine Schneehöhen angegeben.")
    return fields, warnings


def _anchor_counter_text(page: str, target: str) -> str | None:
    parser = AnchorCounterParser()
    parser.feed(page)
    for text in parser.counters.get(target, []):
        if re.search(r"\d", text):
            return text
    return None


def parse_dachstein_west_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Read Dachstein West's official live open-count badges."""
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    for target, field, pattern, label in (
        ("dachstein_lifts", "lifts_open", r"\b(\d+)\b", "Lift"),
        ("dachstein_pistes", "pistes_open_count", r"\b(\d+)\b", "Pisten"),
    ):
        counter_text = _anchor_counter_text(page, target)
        match = re.search(pattern, counter_text) if counter_text else None
        if match:
            fields[field] = int(match.group(1))
        else:
            warnings.append(f"Der aktuelle {label}-Zähler fehlt.")
    warnings.extend(
        [
            "Die Statusseite veröffentlicht offene Lifte und Pisten, aber keine Gesamtzahlen.",
            "Auf der Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_bergbericht_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse explicit lift and piste counts from the official 4-mountain report."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    resort_id = resort["id"]
    expected_name = {
        "hauser-kaibling": "Hauser Kaibling",
        "reiteralm-fageralm": "Reiteralm",
        "galsterberg": "Galsterberg",
        "ramsau-rittisberg": "Rittisberg",
    }.get(resort_id)
    if expected_name and expected_name.casefold() not in text.casefold():
        return {}, [f"Der Bergbericht enthält nicht den erwarteten Abschnitt {expected_name!r}."]

    lifts = _read_pair(text, r"Anlagen\s*\(?(\d+)\s*/\s*(\d+)\)?")
    if not lifts:
        lifts = _read_pair(text, r"(\d+)\s*/\s*(\d+)\s*Facilities")
    pistes = _read_pair(text, r"Pisten\s*\(?(\d+)\s*/\s*(\d+)\)?")
    if not pistes:
        pistes = _read_pair(text, r"(\d+)\s*/\s*(\d+)\s*Slopes")
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Liftzahlen fehlen im offiziellen Bergbericht.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.append(pistes)
    else:
        warnings.append("Pistenzahlen fehlen im offiziellen Bergbericht.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf dieser Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_nassfeld_page(
    page: str, resort: dict[str, Any], timeout: float
) -> tuple[dict[str, Any], list[str]]:
    """Combine Nassfeld's live lift table and its official area-summary figures."""
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    status_table = NassfeldStatusParser()
    status_table.feed(page)
    table_open_lifts = status_table.open_counts["allLift"]

    summary_url = resort.get("summary_url")
    if not summary_url:
        warnings.append("Keine offizielle Nassfeld-Übersichtsseite für den Liftzähler konfiguriert.")
    else:
        summary_page, _ = fetch_html(summary_url, timeout)
        lift_text = _anchor_counter_text(summary_page, "nassfeld_lifts")
        lifts = _read_pair(lift_text or "", r"(\d+)\s*/\s*(\d+)")
        if lifts:
            fields["lifts_open"], fields["lifts_total"] = lifts
            fields["operating_status"] = status_from_counts([lifts])
            if status_table.status_counts["allLift"] == 0:
                warnings.append("Die Nassfeld-Liftliste enthält keine erkennbaren Statusmarkierungen.")
            elif table_open_lifts != lifts[0]:
                warnings.append(
                    "Der Liftzähler auf der Übersichtsseite weicht von den offenen "
                    "Einträgen der Statusliste ab."
                )
        else:
            warnings.append("Der aktuelle Nassfeld-Liftzähler fehlt auf der Übersichtsseite.")

    pistes_url = resort.get("pistes_status_url")
    if pistes_url:
        pistes_page, _ = fetch_html(pistes_url, timeout)
        piste_table = NassfeldStatusParser()
        piste_table.feed(pistes_page)
        if piste_table.status_counts["allSlopes"]:
            fields["pistes_open_count"] = piste_table.open_counts["allSlopes"]
        else:
            warnings.append("In der Nassfeld-Pistenliste sind keine offenen Einträge markiert.")
    else:
        warnings.append("Keine offizielle Nassfeld-Pistenstatusseite konfiguriert.")

    warnings.extend(
        [
            "Auf den Statusseiten sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def _mski_component_items(
    page: str, component: str, warnings: list[str]
) -> list[dict[str, Any]] | None:
    component_match = re.search(
        rf"<mski-core-{component}\b[^>]*>(.*?)</mski-core-{component}\s*>",
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if not component_match:
        warnings.append(f"Der offizielle {component}-Status-Widget fehlt.")
        return None
    data_template = re.search(
        r"<template\b[^>]*\bis=[\"']component-data[\"'][^>]*>(.*?)</template>",
        component_match.group(1),
        re.IGNORECASE | re.DOTALL,
    )
    json_script = (
        re.search(
            r"<script\b[^>]*\btype=[\"']application/json[\"'][^>]*>(.*?)</script>",
            data_template.group(1),
            re.IGNORECASE | re.DOTALL,
        )
        if data_template
        else None
    )
    if not json_script:
        warnings.append(f"Der {component}-Status enthält kein eingebettetes JSON.")
        return None
    try:
        payload = json.loads(json_script.group(1))
    except json.JSONDecodeError:
        warnings.append(f"Das eingebettete {component}-Status-JSON ist ungültig.")
        return None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        warnings.append(f"Das {component}-Status-JSON enthält keine Eintragsliste.")
        return None
    return [item for item in items if isinstance(item, dict)]


def parse_mski_widget_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Filzmoos' embedded MSki widget data; state 1 is explicitly open."""
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    pairs: list[tuple[int, int]] = []
    for component, open_field, total_field in (
        ("liftstate", "lifts_open", "lifts_total"),
        ("piststate", "pistes_open_count", "pistes_total_count"),
    ):
        items = _mski_component_items(page, component, warnings)
        if items is None:
            continue
        known_items = [item for item in items if item.get("state") is not None]
        if len(known_items) != len(items):
            warnings.append(f"Einträge ohne Status im {component}-Widget wurden ausgelassen.")
        if not known_items:
            warnings.append(f"Keine verwertbaren Einträge im {component}-Widget.")
            continue
        opened = sum(str(item["state"]) == "1" for item in known_items)
        pair = (opened, len(known_items))
        fields[open_field], fields[total_field] = pair
        pairs.append(pair)
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Im Status-Widget sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_hochkoenig_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Read Hochkönig's open totals and explicitly labelled valley/mountain snow."""
    labels = LabelValueParser()
    labels.feed(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    for label, field in (
        ("Geöffnete Lifte", "lifts_open"),
        ("Geöffnete Pisten", "pistes_open_count"),
    ):
        value_list = labels.values.get(label, [])
        match = re.fullmatch(r"\s*(\d+)\s*", value_list[0]) if value_list else None
        if match:
            fields[field] = int(match.group(1))
        else:
            readable_label = "Lifte" if field == "lifts_open" else "Pisten"
            warnings.append(f"Der aktuelle Hochkönig-Zähler für {readable_label.lower()} fehlt.")
    for label, field in (
        ("Schnee Piste Berg", "snow_depth_mountain_cm"),
        ("Schnee Piste Tal", "snow_depth_valley_cm"),
    ):
        value_list = labels.values.get(label, [])
        depth = re.fullmatch(r"\s*(\d+(?:[,.]\d+)?)\s*cm\s*", value_list[0]) if value_list else None
        if depth:
            fields[field] = float(depth.group(1).replace(",", "."))
        else:
            location = "Berg" if field == "snow_depth_mountain_cm" else "Tal"
            warnings.append(f"Die Hochkönig-Schneehöhe {location.lower()} fehlt.")
    warnings.extend(
        [
            "Die Statusseite liefert offene Zähler ohne Gesamtzahlen.",
        ]
    )
    return fields, warnings


def parse_hochzillertal_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Hochzillertal's explicitly labelled live lift and piste ratios."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"(\d+)\s*/\s*(\d+)\s*Lifte\b")
    pistes = _read_pair(text, r"(\d+)\s*/\s*(\d+)\s*Pisten\b")
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
    else:
        warnings.append("Der beschriftete Live-Zähler für Lifte fehlt.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
    else:
        warnings.append("Der beschriftete Live-Zähler für Pisten fehlt.")
    pairs = [pair for pair in (lifts, pistes) if pair]
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf der Statusseite sind keine Tal-/Berg-Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_nordkette_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Nordkette's timestamped lift and piste lists by section heading."""
    parser = NordketteStatusRowsParser()
    parser.feed(page)
    statuses = {
        str(section.get("heading", "")).strip().casefold(): section.get("statuses", [])
        for section in parser.sections
    }
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    pairs: list[tuple[int, int]] = []
    for label, section_name, open_field, total_field in (
        ("Lift", "lifte", "lifts_open", "lifts_total"),
        ("Pisten", "pisten", "pistes_open_count", "pistes_total_count"),
    ):
        section_statuses = statuses.get(section_name, [])
        if section_statuses:
            pair = (section_statuses.count("open"), len(section_statuses))
            fields[open_field], fields[total_field] = pair
            pairs.append(pair)
        else:
            warnings.append(f"Keine eindeutig markierten Nordkette-Statuszeilen für {label.lower()} gefunden.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Die Statusseite weist Schneehöhen für einzelne Stationen, aber keine eindeutigen Tal-/Bergwerte aus.",
        ]
    )
    return fields, warnings


def parse_skigastein_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse lift rows from the shared Ski Gastein tables for the selected area."""
    area_codes = {
        "gastein-schlossalm-angertal-stubnerkogel": ("SAS",),
        "sportgastein": ("SG",),
        "graukogel": ("GK",),
        "dorfgastein-grossarltal": ("DG",),
    }
    codes = area_codes.get(resort.get("id"), ())
    parser = SkiGasteinStatusParser()
    parser.feed(page)
    statuses = [
        state for code in codes for state in parser.statuses.get(code, [])
    ]
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    if statuses:
        lifts = (statuses.count("open"), len(statuses))
        fields["lifts_open"], fields["lifts_total"] = lifts
        fields["operating_status"] = status_from_counts([lifts])
    else:
        warnings.append("Keine eindeutig markierten Liftzeilen für diesen Gastein-Bereich gefunden.")
    warnings.extend(
        [
            "Auf der Statusseite sind keine Tal-/Berg-Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_ski_arlberg_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Ski Arlberg's open lift badge and mountain snow depth."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(
        text,
        r"(?:Lift facilities|Liftanlagen|Lifts?)\s*:?\s*(\d+)\s*/\s*(\d+)"
        r"(?:\s*open)?",
    )
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        fields["operating_status"] = status_from_counts([lifts])
    else:
        warnings.append("Der Live-Zähler für Ski-Arlberg-Lifte fehlt.")
    snow = re.search(
        r"(?:Snow(?: depth)?\s*(\d+(?:[,.]\d+)?)\s*cm\s*(?:on|at)\s+the\s+mountain"
        r"|(\d+(?:[,.]\d+)?)\s*cm\s+snow\s*(?:on|at)\s+the\s+mountain"
        r"|snow\s+mountain\s*:?\s*(\d+(?:[,.]\d+)?)\s*cm)",
        text,
        re.IGNORECASE,
    )
    if snow:
        fields["snow_depth_mountain_cm"] = float(
            next(group for group in snow.groups() if group).replace(",", ".")
        )
    warnings.append("Auf der Statusseite ist keine Tal-Schneehöhe angegeben.")
    return fields, warnings


def parse_nauders_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse the open/total facilities badge on Nauders' winter panorama."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    match = re.search(r"(\d+)\s*/\s*(\d+)\s*open\s+Facilities\b", text, re.IGNORECASE)
    if match:
        lifts = (int(match.group(1)), int(match.group(2)))
        fields["lifts_open"], fields["lifts_total"] = lifts
        fields["operating_status"] = status_from_counts([lifts])
    else:
        warnings.append("Der aktuelle Nauders-Zähler für geöffnete Bahnanlagen fehlt.")
    warnings.extend(
        [
            "Der Zähler stammt aus dem Winter-Panorama der Bergbahnen; Pistenstatus wird dort nicht ausgewiesen.",
            "Auf der Statusseite sind keine eindeutig bezeichneten Tal-/Berg-Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_dachstein_salzkammergut_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Read the explicit open-lift/piste badges shared by Feuerkogel and Krippenstein."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    for label, field, pattern in (
        ("Lift", "lifts_open", r"\b(\d+)\s+Lifte\s+offen\b"),
        ("Pisten", "pistes_open_count", r"\b(\d+)\s+Pisten\s+offen\b"),
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            fields[field] = int(match.group(1))
        else:
            warnings.append(f"Der aktuelle {label}-Zähler fehlt auf der Statusseite.")
    warnings.extend(
        [
            "Die Statusseite nennt offene Zähler, aber keine Gesamtzahlen.",
            "Auf der Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_turracher_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Count only Turracher lift rows with explicit open/closed labels."""
    rows = TurracherStatusRowsParser()
    rows.feed(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    if rows.statuses:
        lifts = (rows.statuses.count("open"), len(rows.statuses))
        fields["lifts_open"], fields["lifts_total"] = lifts
    else:
        warnings.append("Keine eindeutig markierten Liftstatuszeilen gefunden.")
        lifts = None
    counts = [lifts] if lifts else []
    if rows.piste_statuses:
        pistes = (rows.piste_statuses.count("open"), len(rows.piste_statuses))
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        counts.append(pistes)
    else:
        warnings.append("Keine eindeutig markierten Pistenstatuszeilen gefunden.")
    status = status_from_counts(counts)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf der Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_bad_kleinkirchheim_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Bad Kleinkirchheim's labelled lift/piste counts and snow depths."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    match = re.search(
        r"\bLifte\s*(\d+)\s*/\s*(\d+)\s*(\d+)\s*/\s*(\d+)\s*(?:X\s*)?Pisten\b",
        text,
        re.IGNORECASE,
    )
    pairs: list[tuple[int, int]] = []
    if match:
        lifts = (int(match.group(1)), int(match.group(2)))
        pistes = (int(match.group(3)), int(match.group(4)))
        fields["lifts_open"], fields["lifts_total"] = lifts
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.extend((lifts, pistes))
    else:
        warnings.append("Die beschrifteten Live-Zähler für Lifte und Pisten fehlen.")

    for label, field in (
        ("Berg", "snow_depth_mountain_cm"),
        ("Tal", "snow_depth_valley_cm"),
    ):
        depth = re.search(
            rf"Schneehöhe\s+{label}\s*:\s*(\d+(?:[,.]\d+)?)\s*cm",
            text,
            re.IGNORECASE,
        )
        if depth:
            fields[field] = float(depth.group(1).replace(",", "."))
        else:
            warnings.append(f"Die Schneehöhe {label.lower()} fehlt.")

    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
        ]
    )
    return fields, warnings


def parse_stubaier_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse the Stubai page's separately labelled open runs and facilities."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(
        text, r"Geöffnete Anlagen\s*(\d+)\s*/\s*(\d+)"
    )
    pistes = _read_pair(
        text, r"Geöffnete Abfahrten\s*(\d+)\s*/\s*(\d+)"
    )
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Der Live-Zähler für geöffnete Anlagen fehlt.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.append(pistes)
    else:
        warnings.append("Der Live-Zähler für geöffnete Abfahrten fehlt.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf der Statusseite sind keine Tal-/Berg-Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_skijuwel_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Ski Juwel live lift and piste counts."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"\bLifte\s*(\d+)\s*/\s*(\d+)\s*geöffnet")
    pistes = _read_pair(text, r"\bPisten\s*(\d+)\s*/\s*(\d+)\s*geöffnet")
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Der Live-Zähler für Lifte fehlt.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.append(pistes)
    else:
        warnings.append("Der Live-Zähler für Pisten fehlt.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf der Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def parse_zillertal_arena_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse the Arena's explicit lift counts."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(
        text, r"Geöffnete Anlagen\s+Gesamt:\s*(\d+)\s*/\s*(\d+)"
    )
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Der Live-Zähler für geöffnete Anlagen fehlt.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.append("Auf der Statusseite sind keine Tal-/Berg-Schneehöhen angegeben.")
    return fields, warnings


def parse_hochkar_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Hochkar's explicit lift ratio."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"offene Lifte\s*(\d+)\s*/\s*(\d+)")
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Der Live-Zähler für offene Lifte fehlt.")
    if not has_status_timestamp(text):
        warnings.append("Die Statusseite veröffentlicht keinen Zeitstempel für den Liftstatus.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.append("Auf der Statusseite sind keine Tal-/Berg-Schneehöhen angegeben.")
    return fields, warnings


def parse_bergfex_status_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Read an explicitly labelled lift ratio from a resort's Bergfex summary."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"(?:offene Lifte|Lifte in Betrieb)\s*(\d+)\s*/\s*(\d+)")
    if lifts and lifts[1] > 0 and lifts[0] <= lifts[1]:
        fields["lifts_open"], fields["lifts_total"] = lifts
        status = status_from_counts([lifts])
        if status:
            fields["operating_status"] = status
    elif lifts and lifts[1] == 0:
        warnings.append("Der Liftzähler 0/0 enthält keine auswertbare Gesamtzahl.")
    else:
        warnings.append("Kein eindeutig beschrifteter Bergfex-Liftzähler gefunden.")
    if not has_status_timestamp(text):
        warnings.append("Die Statusanzeige veröffentlicht keinen Zeitstempel für den Liftstatus.")
    warnings.append("Auf der Statusanzeige sind keine Pistenanzahlen veröffentlicht.")
    return fields, warnings


def parse_berwang_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse Berwang's named lift and piste count badges."""
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    lifts = _read_pair(text, r"\bLifte\s*(\d+)\s*/\s*(\d+)")
    pistes = _read_pair(text, r"\bPisten\s*(\d+)\s*/\s*(\d+)")
    pairs: list[tuple[int, int]] = []
    if lifts:
        fields["lifts_open"], fields["lifts_total"] = lifts
        pairs.append(lifts)
    else:
        warnings.append("Der Live-Zähler für Lifte fehlt.")
    if pistes:
        fields["pistes_open_count"], fields["pistes_total_count"] = pistes
        pairs.append(pistes)
    else:
        warnings.append("Der Live-Zähler für Pisten fehlt.")
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    warnings.extend(
        [
            "Auf der Statusseite sind keine Schneehöhen angegeben.",
        ]
    )
    return fields, warnings


def _extract_embedded_counts(page: str) -> dict[str, tuple[int, int]]:
    """Extract lift/piste open/total pairs from embedded JSON or JSON-LD scripts."""
    found: dict[str, tuple[int, int]] = {}
    scripts = re.findall(
        r'<script[^>]+type=["\']application/(?:ld\+)?json["\'][^>]*>(.*?)</script>',
        page,
        re.IGNORECASE | re.DOTALL,
    )
    for raw in scripts:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        stack: list[Any] = [payload]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                for key, pair_keys in (
                    ("lifts", ("open", "total")),
                    ("pistes", ("open", "total")),
                ):
                    sub = cur.get(key)
                    if isinstance(sub, dict):
                        opened, total = sub.get(pair_keys[0]), sub.get(pair_keys[1])
                        if (
                            isinstance(opened, int)
                            and not isinstance(opened, bool)
                            and isinstance(total, int)
                            and not isinstance(total, bool)
                            and 0 <= opened <= total
                            and total > 0
                        ):
                            found.setdefault(key, (opened, total))
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    return found


def _parse_generic_status_page(
    page: str, source_type: str
) -> tuple[dict[str, Any], list[str]]:
    text = html_text(page)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    embedded = _extract_embedded_counts(page)
    count_patterns = {
        "lifts": (
            r"(\d+)\s*(?:/|von|of)\s*(\d+)\s*(?:Lifte?|Anlagen|Bahnen)"
            r"\s*(?:offen|geöffnet|in Betrieb|open)",
            r"(?:Lifte?|Anlagen|Bahnen)\s*(\d+)\s*/\s*(\d+)"
            r"\s*(?:offen|geöffnet|in Betrieb|open)",
        ),
        "pistes": (
            r"(\d+)\s*(?:/|von|of)\s*(\d+)\s*(?:Pisten|Abfahrten|Ski runs?)"
            r"\s*(?:offen|geöffnet|open)",
            r"(?:Pisten|Abfahrten|Ski runs?)\s*(\d+)\s*/\s*(\d+)"
            r"\s*(?:offen|geöffnet|open)",
        ),
    }
    pairs: list[tuple[int, int]] = []
    for label, patterns in count_patterns.items():
        pair = embedded.get(label)
        if not pair:
            match = next(
                (
                    match
                    for pattern in patterns
                    if (match := re.search(pattern, text, re.IGNORECASE))
                ),
                None,
            )
            if not match:
                warnings.append(
                    f"Kein expliziter Live-Zähler für {label} im {source_type}-HTML."
                )
                continue
            pair = int(match.group(1)), int(match.group(2))
        if pair[0] > pair[1]:
            warnings.append(
                f"Ungültiger Live-Zähler für {label}; Werte werden verworfen."
            )
            continue
        if label == "lifts":
            fields["lifts_open"], fields["lifts_total"] = pair
        else:
            fields["pistes_open_count"], fields["pistes_total_count"] = pair
        pairs.append(pair)
    status = status_from_counts(pairs)
    if status:
        fields["operating_status"] = status
    else:
        warnings.append("Kein auswertbarer allgemeiner Betriebsstatus im Quell-HTML.")
    return fields, warnings


def parse_generic_status_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Parse only explicitly labelled open/total counters from ordinary HTML."""
    return _parse_generic_status_page(page, "allgemeinen")


def parse_wordpress_status_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Use conservative labelled-count parsing for WordPress-based resort pages."""
    return _parse_generic_status_page(page, "WordPress")


def parse_typo3_status_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Use conservative labelled-count parsing for TYPO3 resort pages."""
    return _parse_generic_status_page(page, "TYPO3")


def parse_js_widget_status_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Read labelled counts present in HTML; leave JavaScript-only widgets unset."""
    return _parse_generic_status_page(page, "Widget-/JS")


def parse_regional_directory_page(
    page: str, resort: dict[str, Any], timeout: float = 15
) -> tuple[dict[str, Any], list[str]]:
    """Avoid assigning regional directory information as resort live status."""
    return {}, [
        "Regionale Tourismus-Seite statt gebietsspezifischer Statusquelle; "
        "Lift- und Pistenwerte bleiben null."
    ]


STATUS_PARSERS: dict[str, StatusParser] = {
    "parse_tauplitz_page": parse_tauplitz_page,
    "parse_hiwu_status_page": parse_hiwu_status_page,
    "parse_schladming_dachstein_page": parse_schladming_dachstein_page,
    "parse_dachstein_west_page": parse_dachstein_west_page,
    "parse_bergbericht_page": parse_bergbericht_page,
    "parse_nassfeld_page": parse_nassfeld_page,
    "parse_dachstein_salzkammergut_page": parse_dachstein_salzkammergut_page,
    "parse_turracher_page": parse_turracher_page,
    "parse_bad_kleinkirchheim_page": parse_bad_kleinkirchheim_page,
    "parse_stubaier_page": parse_stubaier_page,
    "parse_skijuwel_page": parse_skijuwel_page,
    "parse_zillertal_arena_page": parse_zillertal_arena_page,
    "parse_hochkar_page": parse_hochkar_page,
    "parse_bergfex_status_page": parse_bergfex_status_page,
    "parse_berwang_page": parse_berwang_page,
    "parse_mski_widget_page": parse_mski_widget_page,
    "parse_hochkoenig_page": parse_hochkoenig_page,
    "parse_hochzillertal_page": parse_hochzillertal_page,
    "parse_nordkette_page": parse_nordkette_page,
    "parse_skigastein_page": parse_skigastein_page,
    "parse_ski_arlberg_page": parse_ski_arlberg_page,
    "parse_nauders_page": parse_nauders_page,
    "parse_generic_status_page": parse_generic_status_page,
    "parse_wordpress_status_page": parse_wordpress_status_page,
    "parse_typo3_status_page": parse_typo3_status_page,
    "parse_js_widget_status_page": parse_js_widget_status_page,
    "parse_regional_directory_page": parse_regional_directory_page,
}
VALID_SCRAPERS = frozenset(STATUS_PARSERS)


def fetch_resort_status(
    resort: dict[str, Any], timeout: float
) -> tuple[dict[str, Any], str | None, list[str]]:
    """Fetch and parse the configured official HTML status page, if any."""
    status_url = resort.get("status_url")
    scraper = resort.get("scraper")
    if not status_url:
        if resort.get("active", True) is False:
            return {}, None, ["Gebiet ist inaktiv; Live-Status wird nicht abgerufen."]
        return {}, None, [
            "Keine status_url konfiguriert; Lift- und Pistenstatus nicht abgerufen."
        ]
    if not scraper:
        note = resort.get("status_note")
        if note:
            return {}, status_url, [note]
        return {}, status_url, ["Statusseite ist verlinkt, aber kein Parser konfiguriert."]

    page, final_url = fetch_html(status_url, timeout)
    parser = STATUS_PARSERS.get(scraper)
    if not parser:
        return {}, final_url, [f"Kein unterstützter Parser für {scraper!r}."]
    fields, warnings = parser(page, {**resort, "status_url": final_url}, timeout)
    return fields, final_url, warnings


def value_at_path(payload: Any, path: str) -> Any:
    """Read a dot path such as 'lifts.open' or 'pistes[0].open'."""
    current = payload
    for part in path.replace("[", ".").replace("]", "").split("."):
        if not part:
            continue
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            if index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current


def normalize_field(field: str, value: Any) -> Any:
    """Convert provider values to the app's small, predictable field set."""
    if value is None:
        return None
    if field == "operating_status":
        if not isinstance(value, str):
            raise ValueError("Betriebsstatus muss Text sein.")
        normalized = value.strip().casefold()
        statuses = {
            "open": "open",
            "opened": "open",
            "geöffnet": "open",
            "offen": "open",
            "closed": "closed",
            "geschlossen": "closed",
            "partially open": "partial",
            "partly open": "partial",
            "partial": "partial",
            "teilweise geöffnet": "partial",
            "teilweise offen": "partial",
        }
        if normalized not in statuses:
            raise ValueError(f"Unbekannter Betriebsstatus: {value!r}.")
        return statuses[normalized]
    if field == "weather_condition":
        if not isinstance(value, str):
            raise ValueError("Wetterbeschreibung muss Text sein.")
        return value.strip() or None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Wert muss eine Zahl sein.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Wert muss eine endliche Zahl sein.")
    if number < 0 and field != "temperature_c":
        raise ValueError("Wert muss nicht-negativ sein.")
    if field in INTEGER_FIELDS:
        if not number.is_integer():
            raise ValueError("Wert muss ganzzahlig sein.")
        return int(number)
    return round(number, 1)


def fetch_resort_feed(
    resort: dict[str, Any], timeout: float
) -> tuple[dict[str, Any], str | None, list[str]]:
    """Fetch and normalize a resort's optional JSON status feed."""
    feed_url = resort.get("feed_url")
    field_map = resort.get("field_map", {})
    if not feed_url:
        warnings = [] if resort.get("status_url") else [
            "Kein Gebiets-Feed oder offizieller Status-Scraper konfiguriert."
        ]
        return {}, None, warnings
    if not field_map:
        warnings = [] if resort.get("scraper") else [
            "Für den Gebiets-Feed sind keine Feldzuordnungen konfiguriert."
        ]
        return {}, feed_url, warnings

    payload = fetch_json(feed_url, timeout)
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    for field, path in field_map.items():
        raw_value = value_at_path(payload, path)
        if raw_value is None:
            warnings.append(f"Feed-Feld {path!r} für {field!r} fehlt.")
            continue
        try:
            fields[field] = normalize_field(field, raw_value)
        except ValueError as error:
            warnings.append(f"Feed-Feld {field!r} ignoriert: {error}")
    return fields, feed_url, warnings


def weather_description(code: Any) -> str | None:
    """Translate Open-Meteo's WMO weather code into a short German label."""
    if not isinstance(code, int) or isinstance(code, bool):
        return None
    labels = {
        0: "Klar",
        1: "Überwiegend klar",
        2: "Teilweise bewölkt",
        3: "Bewölkt",
        45: "Nebel",
        48: "Gefrierender Nebel",
        51: "Leichter Nieselregen",
        53: "Nieselregen",
        55: "Starker Nieselregen",
        56: "Gefrierender Nieselregen",
        57: "Starker gefrierender Nieselregen",
        61: "Leichter Regen",
        63: "Regen",
        65: "Starker Regen",
        66: "Gefrierender Regen",
        67: "Starker gefrierender Regen",
        71: "Leichter Schneefall",
        73: "Schneefall",
        75: "Starker Schneefall",
        77: "Schneegriesel",
        80: "Leichte Regenschauer",
        81: "Regenschauer",
        82: "Starke Regenschauer",
        85: "Leichte Schneeschauer",
        86: "Starke Schneeschauer",
        95: "Gewitter",
        96: "Gewitter mit leichtem Hagel",
        99: "Gewitter mit starkem Hagel",
    }
    return labels.get(code, f"Wettercode {code}")


def nearest_hourly_value(
    hourly: Any, field: str, current_time: datetime
) -> Any:
    """Find the hourly observation closest to now, if it is within 90 minutes."""
    if not isinstance(hourly, dict):
        return None
    times = hourly.get("time")
    values = hourly.get(field)
    if not isinstance(times, list) or not isinstance(values, list):
        return None

    nearest_value = None
    nearest_distance: timedelta | None = None
    for timestamp, value in zip(times, values):
        if not isinstance(timestamp, str) or value is None:
            continue
        try:
            hour = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        distance = abs(hour - current_time)
        if nearest_distance is None or distance < nearest_distance:
            nearest_value = value
            nearest_distance = distance
    if nearest_distance is None or nearest_distance > timedelta(minutes=90):
        return None
    return nearest_value


def sum_hourly_values(
    hourly: Any, field: str, current_time: datetime, hours: int
) -> float | None:
    """Sum a recent hourly series only when it has enough observations."""
    if not isinstance(hourly, dict):
        return None
    times = hourly.get("time")
    values = hourly.get(field)
    if not isinstance(times, list) or not isinstance(values, list):
        return None

    start_time = current_time - timedelta(hours=hours)
    recent_values: list[float] = []
    for timestamp, value in zip(times, values):
        if not isinstance(timestamp, str) or isinstance(value, bool):
            continue
        try:
            hour = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
            numeric_value = float(value)
        except (ValueError, TypeError):
            continue
        if start_time <= hour <= current_time and math.isfinite(numeric_value) and numeric_value >= 0:
            recent_values.append(numeric_value)

    if len(recent_values) < hours - 4:
        return None
    return round(sum(recent_values), 1)


def fetch_weather(
    resort: dict[str, Any], timeout: float, current_time: datetime
) -> tuple[dict[str, Any], str | None]:
    """Fetch current weather and the closest hourly visibility from Open-Meteo."""
    if "latitude" not in resort or "longitude" not in resort:
        return {}, None

    query = urllib.parse.urlencode(
        {
            "latitude": resort["latitude"],
            "longitude": resort["longitude"],
            "current": "temperature_2m,wind_speed_10m,weather_code",
            "hourly": "visibility,snowfall",
            "past_days": 2,
            "forecast_days": 1,
            "timezone": "UTC",
        }
    )
    url = f"https://api.open-meteo.com/v1/forecast?{query}"
    for attempt in range(3):
        try:
            payload = fetch_json(url, timeout)
            break
        except urllib.error.HTTPError as error:
            if error.code not in TRANSIENT_WEATHER_HTTP_CODES or attempt == 2:
                raise
            delay = 0.5 * (2 ** attempt)
            LOG.warning(
                "%s: Wetterquelle antwortete mit HTTP %s; erneuter Versuch in %.1f s (%s/3).",
                resort["id"],
                error.code,
                delay,
                attempt + 1,
            )
            time.sleep(delay)
    current = payload.get("current", {})
    if not isinstance(current, dict):
        raise ValueError("Open-Meteo-Antwort enthält kein gültiges current-Objekt.")

    fields: dict[str, Any] = {}
    code = current.get("weather_code")
    condition = weather_description(code)
    if condition:
        fields["weather_condition"] = condition
    for source_name, target_name in (
        ("temperature_2m", "temperature_c"),
        ("wind_speed_10m", "wind_kmh"),
    ):
        raw_value = current.get(source_name)
        if raw_value is not None:
            try:
                fields[target_name] = normalize_field(target_name, raw_value)
            except ValueError as error:
                LOG.warning("%s: Open-Meteo-Feld %s ignoriert: %s", resort["id"], source_name, error)

    hourly = payload.get("hourly")
    visibility = nearest_hourly_value(hourly, "visibility", current_time)
    if visibility is not None:
        try:
            fields["visibility_m"] = normalize_field("visibility_m", visibility)
        except ValueError as error:
            LOG.warning("%s: Open-Meteo-Sicht ignoriert: %s", resort["id"], error)
    snowfall = sum_hourly_values(hourly, "snowfall", current_time, 24)
    if snowfall is not None:
        fields["snowfall_24h_cm"] = snowfall
    if not fields:
        raise ValueError("Open-Meteo-Antwort enthält keine verwertbaren Wetterwerte.")
    return fields, url


def get_nested_value(payload: dict[str, Any], path: tuple[str, ...]) -> Any:
    """Read one canonical field from a previous output record."""
    value: Any = payload
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def canonical_region(value: str) -> str:
    """Extract consistent Austrian state names from the configured location."""
    matches = [region for region in AUSTRIAN_REGIONS if region.casefold() in value.casefold()]
    return " / ".join(matches) if matches else value


def previous_field_value(previous: dict[str, Any] | None, field: str) -> Any:
    """Read both the flat current schema and the earlier nested cache format."""
    if not isinstance(previous, dict):
        return None

    output_field = OUTPUT_FIELDS.get(field)
    if output_field and output_field in previous:
        value = previous[output_field]
        if field == "weather_condition" and isinstance(value, dict):
            return get_nested_value(previous, FIELD_PATHS[field])
        if field == "operating_status" and isinstance(value, str):
            try:
                return normalize_field("operating_status", value)
            except ValueError:
                return None
        return value
    return get_nested_value(previous, FIELD_PATHS[field])


def set_nested_value(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    """Set one canonical field in the output record."""
    target = payload
    for key in path[:-1]:
        target = target.setdefault(key, {})
    target[path[-1]] = value


def previous_record_map(previous_data: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index prior output records by resort id for safe field-level fallback."""
    if not isinstance(previous_data, dict) or not isinstance(previous_data.get("resorts"), list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for record in previous_data["resorts"]:
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            result[record["id"]] = record
    return result


def classify_coverage_tier(
    *,
    active: bool,
    status: str | None,
    lifts_open: int | None,
    lifts_total: int | None,
    pistes_open_count: int | None,
    pistes_total_count: int | None,
    stale_fields: list[str] | tuple[str, ...] = (),
) -> str:
    """Classify coverage from fresh operating values, not the source-quality label."""
    if not active:
        return "inactive"

    stale = set(stale_fields)

    def is_fresh(field: str, value: Any) -> bool:
        return value is not None and field not in stale

    lifts_complete = (
        is_fresh("lifts_open", lifts_open)
        and is_fresh("lifts_total", lifts_total)
    )
    pistes_complete = (
        is_fresh("pistes_open_count", pistes_open_count)
        and is_fresh("pistes_total_count", pistes_total_count)
    )
    if lifts_complete and pistes_complete:
        return "live_full"
    if any(
        is_fresh(field, value)
        for field, value in (
            ("status", status),
            ("lifts_open", lifts_open),
            ("lifts_total", lifts_total),
            ("pistes_open_count", pistes_open_count),
            ("pistes_total_count", pistes_total_count),
        )
    ):
        return "live_partial"
    return "weather_only"


def update_resort(
    resort: dict[str, Any],
    previous: dict[str, Any] | None,
    timeout: float,
    attempted_at: datetime,
) -> dict[str, Any]:
    """Fetch one resort, retaining cached values where fresh fields are missing."""
    if resort.get("active", True) is False:
        return {
            "id": resort["id"],
            "name": resort["name"],
            "region": canonical_region(resort["region"]),
            "location": resort["region"],
            "country": resort["country"],
            "active": False,
            "status_url": None,
            "website_url": resort.get("website_url"),
            "status": None,
            "lifts_open": None,
            "lifts_total": None,
            "pistes_open_count": None,
            "pistes_total_count": None,
            "snow_valley_cm": None,
            "snow_mountain_cm": None,
            "new_snow_cm": None,
            "weather": None,
            "temp_c": None,
            "wind": None,
            "updated_at": None,
            "source_status": "partial",
            "data_quality": "inactive",
            "coverage_tier": "inactive",
            "status_error": None,
            "weather_error": None,
            "last_attempt_at": format_timestamp(attempted_at),
            "sources": {"resort_feed": None, "status_page": None, "weather": None},
            "stale_fields": [],
            "warnings": [
                "Kein aktiver Liftbetrieb; keine Live-Daten abgerufen. Infoseite dient ggf. als Archiv-Link."
            ],
        }

    fields: dict[str, Any] = {}
    warnings: list[str] = []
    status_error: str | None = None
    status_error_quality: str | None = None
    weather_error: str | None = None
    sources: dict[str, str | None] = {
        "resort_feed": None,
        "status_page": None,
        "weather": None,
    }

    try:
        feed_fields, feed_source, feed_warnings = fetch_resort_feed(resort, timeout)
        fields.update(feed_fields)
        sources["resort_feed"] = feed_source
        warnings.extend(feed_warnings)
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as error:
        warnings.append(f"Gebiets-Feed fehlgeschlagen: {error}")

    try:
        status_fields, status_source, status_warnings = fetch_resort_status(
            resort, timeout
        )
        fields.update(status_fields)
        sources["status_page"] = status_source
        has_feed_operating_values = any(
            fields.get(field) is not None
            for field in (
                "operating_status",
                "lifts_open",
                "lifts_total",
                "pistes_open_count",
                "pistes_total_count",
            )
        )
        warnings.extend(
            warning
            for warning in status_warnings
            if not (
                not resort.get("status_url")
                and has_feed_operating_values
                and warning.startswith("Keine status_url konfiguriert")
            )
        )
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as error:
        status_error = f"{type(error).__name__}: {error}"
        if isinstance(error, urllib.error.HTTPError) and error.code in {401, 403, 429}:
            status_error_quality = "blocked"
        elif isinstance(error, urllib.error.HTTPError) and error.code == 404:
            status_error_quality = "no_machine_source"
        else:
            status_error_quality = "transport_error"
        LOG.error("%s: Statusquellenfehler (%s): %s", resort["id"], status_error_quality, error)
        warnings.append(f"Statusquellenfehler ({status_error_quality}): {error}")

    try:
        weather_fields, weather_source = fetch_weather(resort, timeout, attempted_at)
        fields.update(weather_fields)
        sources["weather"] = weather_source
        if not weather_source:
            warnings.append("Keine Wetter-Koordinaten konfiguriert.")
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as error:
        weather_error = f"{type(error).__name__}: {error}"
        LOG.error("%s: Wetterabruf fehlgeschlagen: %s", resort["id"], error)

    merged = {
        "id": resort["id"],
        "name": resort["name"],
        "region": resort["region"],
        "country": resort["country"],
        "operating_status": "unknown",
        "lifts": {"open": None, "total": None},
        "pistes_count": {"open": None, "total": None},
        "snow_depth_cm": {"valley": None, "mountain": None},
        "snowfall_24h_cm": None,
        "weather": {
            "condition": None,
            "temperature_c": None,
            "wind_kmh": None,
            "visibility_m": None,
        },
    }
    stale_fields: list[str] = []
    for field, path in FIELD_PATHS.items():
        fresh_value = fields.get(field)
        old_value = previous_field_value(previous, field)
        if fresh_value is not None:
            set_nested_value(merged, path, fresh_value)
        elif old_value is not None:
            set_nested_value(merged, path, old_value)
            stale_fields.append(field)

    source_status = (
        "ok" if fields and not warnings and not weather_error
        else "partial" if fields
        else "error"
    )
    operational_fields = {
        "operating_status",
        "lifts_open",
        "lifts_total",
        "pistes_open_count",
        "pistes_total_count",
    }
    fresh_operational_values = any(fields.get(field) is not None for field in operational_fields)
    has_complete_live_pair = (
        fields.get("lifts_open") is not None and fields.get("lifts_total") is not None
    ) or (
        fields.get("pistes_open_count") is not None
        and fields.get("pistes_total_count") is not None
    )
    if fields.get("operating_status") is not None or has_complete_live_pair:
        data_quality = "live"
    elif fresh_operational_values:
        data_quality = "partial"
    elif status_error:
        data_quality = status_error_quality or "transport_error"
    else:
        data_quality = resort.get("discovery_quality", "no_machine_source")
        if data_quality == "live_html_or_embedded":
            data_quality = "partial"
        elif data_quality in {"blocked", "transport_error"} and sources["status_page"]:
            data_quality = "no_machine_source"
        if data_quality not in {
            "partial", "js_only", "no_machine_source", "region_only",
            "transport_error", "blocked",
        }:
            data_quality = "no_machine_source"
    if not fresh_operational_values and not any(
        warning.startswith("source_quality:") for warning in warnings
    ):
        warnings.append(f"source_quality: {data_quality}")
    status_labels = {"open": "offen", "closed": "geschlossen", "partial": "teilweise"}
    output_status = status_labels.get(merged["operating_status"])
    output_stale_fields = [
        OUTPUT_FIELDS.get(field, field) for field in stale_fields
    ]
    coverage_tier = classify_coverage_tier(
        active=True,
        status=output_status,
        lifts_open=merged["lifts"]["open"],
        lifts_total=merged["lifts"]["total"],
        pistes_open_count=merged["pistes_count"]["open"],
        pistes_total_count=merged["pistes_count"]["total"],
        stale_fields=output_stale_fields,
    )
    return {
        "id": resort["id"],
        "name": resort["name"],
        "region": canonical_region(resort["region"]),
        "location": resort["region"],
        "country": resort["country"],
        "active": True,
        "status_url": resort.get("status_url"),
        "website_url": resort.get("website_url"),
        "status": output_status,
        "lifts_open": merged["lifts"]["open"],
        "lifts_total": merged["lifts"]["total"],
        "pistes_open_count": merged["pistes_count"]["open"],
        "pistes_total_count": merged["pistes_count"]["total"],
        "snow_valley_cm": merged["snow_depth_cm"]["valley"],
        "snow_mountain_cm": merged["snow_depth_cm"]["mountain"],
        "new_snow_cm": merged["snowfall_24h_cm"],
        "weather": merged["weather"]["condition"],
        "temp_c": merged["weather"]["temperature_c"],
        "wind": merged["weather"]["wind_kmh"],
        "updated_at": format_timestamp(attempted_at) if fields else (previous or {}).get("updated_at"),
        "source_status": source_status,
        "data_quality": data_quality,
        "coverage_tier": coverage_tier,
        "status_error": status_error,
        "weather_error": weather_error,
        "last_attempt_at": format_timestamp(attempted_at),
        "sources": sources,
        "stale_fields": output_stale_fields,
        "warnings": list(dict.fromkeys(warnings)),
    }


def validate_output(payload: dict[str, Any]) -> None:
    """Reject malformed output before replacing the last good JSON file."""
    if (
        payload.get("schema_version") != 1
        or not isinstance(payload.get("generated_at"), str)
        or not isinstance(payload.get("resorts"), list)
        or payload.get("count_total") != len(payload["resorts"])
        or not isinstance(payload.get("count_ok"), int)
    ):
        raise ValueError("Interner Fehler: Ausgabedaten haben ein ungültiges Format.")
    required_fields = {
        "id", "name", "region", "status", "lifts_open", "lifts_total",
        "snow_valley_cm",
        "pistes_open_count", "pistes_total_count", "snow_mountain_cm",
        "new_snow_cm", "weather", "temp_c", "wind", "updated_at",
        "source_status", "status_url", "website_url", "active",
        "data_quality", "status_error", "weather_error",
    }
    ids: set[str] = set()
    for resort in payload["resorts"]:
        if (
            not isinstance(resort, dict)
            or not isinstance(resort.get("id"), str)
            or not required_fields.issubset(resort)
        ):
            raise ValueError("Interner Fehler: Skigebiet in der Ausgabe ist ungültig.")
        if resort["id"] in ids:
            raise ValueError(f"Interner Fehler: doppelte Gebiets-ID {resort['id']!r}.")
        ids.add(resort["id"])
        if resort.get("source_status") not in {"ok", "partial", "error"}:
            raise ValueError(f"Interner Fehler: ungültiger Datenstatus für {resort['id']}.")
        if not isinstance(resort.get("active"), bool):
            raise ValueError(f"Interner Fehler: ungültiger Aktivstatus für {resort['id']}.")
        if not resort["active"] and (
            resort["status"] is not None
            or any(
                resort[field] is not None
                for field in (
                    "lifts_open", "lifts_total", "pistes_open_count",
                    "pistes_total_count",
                )
            )
        ):
            raise ValueError(f"Inaktives Gebiet {resort['id']} enthält Live-Betriebswerte.")


def write_json_atomically(path: Path, payload: dict[str, Any]) -> None:
    """Write UTF-8 JSON through a temporary file so failed writes preserve old data."""
    validate_output(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(payload, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary_path, path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def load_previous_output(path: Path) -> dict[str, Any] | None:
    """Load prior valid data for fallback; a broken cache is logged and ignored."""
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as file:
            previous = json.load(file)
        if not isinstance(previous, dict) or not isinstance(previous.get("resorts"), list):
            raise ValueError("Vorhandene Datei enthält keine resorts-Liste.")
        return previous
    except (OSError, json.JSONDecodeError, ValueError) as error:
        LOG.error("Vorhandene Daten konnten nicht als Fallback geladen werden: %s", error)
        return None


def build_payload(
    config: dict[str, Any], output_path: Path, now: datetime
) -> dict[str, Any]:
    """Fetch all configured areas and assemble the versioned static-site payload."""
    previous = load_previous_output(output_path)
    previous_by_id = previous_record_map(previous)
    timeout = float(config.get("request_timeout_seconds", 15))
    resorts = [
        update_resort(resort, previous_by_id.get(resort["id"]), timeout, now)
        for resort in config["resorts"]
    ]
    counts = {
        status: sum(1 for resort in resorts if resort["source_status"] == status)
        for status in ("ok", "partial", "error")
    }
    return {
        "schema_version": 1,
        "generated_at": format_timestamp(now),
        "count_total": len(resorts),
        "count_ok": sum(1 for resort in resorts if resort["source_status"] == "ok"),
        "counts": {"total": len(resorts), **counts},
        "resorts": resorts,
    }


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Define optional paths while keeping the default command simple."""
    parser = argparse.ArgumentParser(
        description="Aktuelle Skigebiets- und Wetterdaten in ski_data.json aktualisieren."
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Pfad zur resorts.json")
    parser.add_argument("--output", default=None, help="Zielpfad (überschreibt output_file)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the refresh, save one complete JSON file, and print a concise summary."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = parse_arguments(argv)
    config_path = project_path(args.config)
    try:
        config = load_config(config_path)
        configured_output = args.output or config.get("output_file", str(DEFAULT_OUTPUT))
        output_path = project_path(configured_output)
        payload = build_payload(config, output_path, utc_now())
        write_json_atomically(output_path, payload)
    except (OSError, urllib.error.URLError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        LOG.error("%s", error)
        return 1

    for resort in payload["resorts"]:
        LOG.info(
            "%s: %s%s",
            resort["name"],
            resort["source_status"],
            f" ({'; '.join(resort['warnings'])})" if resort["warnings"] else "",
        )
    counts = payload["counts"]
    print(
        f"JSON aktualisiert: {output_path} | "
        f"{counts['ok']} ok, {counts['partial']} teilweise, {counts['error']} Fehler"
    )
    return 0 if counts["error"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())