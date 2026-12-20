#!/usr/bin/env python3
"""Polite discovery scan for public, machine-readable ski-status sources."""

from __future__ import annotations

import concurrent.futures
import http.client
import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
INPUT_DATA = ROOT / "ski_data.json"
OUTPUT = ROOT / "discovery_report.json"
WORKERS = 15
TIMEOUT = 6
MIN_HOST_INTERVAL = 0.25
MAX_BODY_BYTES = 1_500_000
MAX_ASSETS_PER_RESORT = 6
MAX_ENDPOINTS_PER_RESORT = 8
USER_AGENT = "SkiPlannerSourceDiscovery/1.0 (polite public-source audit)"
REGIONAL_DOMAINS = {
    "niederoesterreich.at",
    "kaernten.at",
    "steiermark.com",
    "steiermark.at",
    "oberoesterreich.at",
    "salzburgerland.com",
}


class RateLimiter:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_request: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        with self.lock:
            now = time.monotonic()
            scheduled = max(now, self.last_request.get(host, now))
            self.last_request[host] = scheduled + MIN_HOST_INTERVAL
        delay = scheduled - now
        if delay > 0:
            time.sleep(delay)


RATE_LIMITER = RateLimiter()

STATUS_TERMS = re.compile(
    r"(?:status|live|lift|piste|slope|ski[-_ ]?run|anlagen|bahn|"
    r"operating|betriebs|resort|mountain|cable[-_ ]?car|facility|"
    r"condition|winter|open[-_ ]?data)",
    re.I,
)
IRRELEVANT_TERMS = re.compile(
    r"(?:favorite|wishlist|consent|cookie|analytics|tracking|weather|"
    r"forecast|booking|ticket|skipass|map|maps|webcam|newsletter|"
    r"login|logout|auth|search|share|social|captcha)",
    re.I,
)
GENERIC_ASSET_NAMES = re.compile(
    r"(?:jquery|slick|swiper|splide|cookie|consent|analytics|"
    r"tracking|polyfill|email-decode|skip-link|maps?\.js|"
    r"font|captcha|wordlift|share|social)",
    re.I,
)


def clean_url(value: str, base_url: str | None = None) -> str | None:
    """Normalize encoded URLs before probing and reject unsafe/non-web targets."""
    value = html.unescape(value).strip().strip("\"'`")
    value = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda match: chr(int(match.group(1), 16)),
        value,
    )
    value = re.sub(
        r"\\x([0-9a-fA-F]{2})",
        lambda match: chr(int(match.group(1), 16)),
        value,
    )
    value = value.replace("\\/", "/").rstrip("\\")
    value = re.sub(r"[\x00-\x20\x7f]", "", value)
    if not value:
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif base_url:
        try:
            value = urllib.parse.urljoin(base_url, value)
        except ValueError:
            return None
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return urllib.parse.urlunsplit(
        ("https", parsed.netloc, parsed.path, parsed.query, "")
    )


def is_status_endpoint(url: str) -> bool:
    """Keep likely operating-data endpoints and discard generic APIs/assets."""
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.lower()
    query = parsed.query.lower()
    if IRRELEVANT_TERMS.search(path) or "4-berge-skischaukel" in path:
        return False
    if re.search(
        r"\.(?:css|png|jpe?g|gif|svg|ico|woff2?|ttf|eot|map|mp4|webm)$",
        path,
    ):
        return False
    return bool(STATUS_TERMS.search(path) or STATUS_TERMS.search(query))


def is_probeable_script(url: str, page_host: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != page_host:
        return False
    if not parsed.path.lower().endswith(".js") or GENERIC_ASSET_NAMES.search(parsed.path):
        return False
    return bool(
        STATUS_TERMS.search(parsed.path)
        or re.search(r"/(?:_next|_nuxt|assets?)/.*(?:chunk|app|main|page)", parsed.path, re.I)
        or re.search(r"/(?:build|static)/", parsed.path, re.I)
    )


class DiscoveryHTML(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.visible: list[str] = []
        self.scripts: list[str] = []
        self.embedded_json: list[str] = []
        self.endpoints: list[str] = []
        self._ignored = 0
        self._json_script = False
        self._json_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in {"script", "style", "noscript"}:
            self._ignored += 1
        if tag == "script":
            src = values.get("src")
            if src:
                self.scripts.append(urllib.parse.urljoin(self.base_url, src))
            self._json_script = values.get("type", "").lower() == "application/json"
            self._json_parts = []
        for key in ("href", "src", "data-url", "data-endpoint", "hx-get"):
            value = values.get(key)
            resolved = clean_url(value, self.base_url) if value else None
            if resolved and is_status_endpoint(resolved):
                self.endpoints.append(resolved)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._ignored:
            self._ignored -= 1
        if tag == "script" and self._json_script and self._json_parts:
            self.embedded_json.append("".join(self._json_parts))
            self._json_script = False

    def handle_data(self, data: str) -> None:
        if not self._ignored:
            self.visible.append(data)
        if self._json_script:
            self._json_parts.append(data)


def fetch(url: str, accept: str = "text/html,application/json,*/*") -> dict[str, Any]:
    url = clean_url(url) or url
    RATE_LIMITER.wait(url)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": accept},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body = response.read(MAX_BODY_BYTES)
            charset = response.headers.get_content_charset() or "utf-8"
            return {
                "url": url,
                "final_url": response.geturl(),
                "http_status": response.status,
                "content_type": response.headers.get("Content-Type"),
                "body": body.decode(charset, errors="replace"),
                "error": None,
            }
    except urllib.error.HTTPError as error:
        return {
            "url": url,
            "final_url": error.geturl(),
            "http_status": error.code,
            "content_type": error.headers.get("Content-Type") if error.headers else None,
            "body": "",
            "error": f"http_{error.code}",
        }
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        ValueError,
        http.client.HTTPException,
    ) as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, OSError) and getattr(reason, "errno", None) in {11001, 10060}:
            reason_code = "timeout"
        elif "CERTIFICATE_VERIFY_FAILED" in str(reason):
            reason_code = "tls_certificate_error"
        elif isinstance(error, (TimeoutError,)):
            reason_code = "timeout"
        else:
            reason_code = "network_error"
        return {
            "url": url,
            "final_url": None,
            "http_status": None,
            "content_type": None,
            "body": "",
            "error": f"{reason_code}: {reason}",
        }


def _json_metrics(value: Any) -> dict[str, Any]:
    found: dict[str, Any] = {}
    aliases = {
        "lifts_open": {"liftsopen", "openlifts", "openliftcount"},
        "lifts_total": {"liftstotal", "totallifts", "liftcount"},
        "pistes_open_count": {
            "pistesopencount", "openpistes", "openslopes", "openskiruns", "openruns",
        },
        "pistes_total_count": {
            "pistestotalcount", "totalpistes", "totalslopes", "totalskiruns", "totalruns",
        },
        "operating_status": {"operatingstatus", "liftstatus", "resortstatus"},
    }

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            for key, nested in item.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
                for field, names in aliases.items():
                    if normalized in names and isinstance(nested, (str, int, float)):
                        if field == "operating_status" and str(nested).strip().lower() not in {
                            "open", "opened", "offen", "geöffnet", "closed", "geschlossen",
                            "partial", "partially open", "teilweise geöffnet",
                        }:
                            continue
                        found.setdefault(field, nested)
                if normalized in {"lifts", "liftstatus", "facilities"} and isinstance(nested, dict):
                    for child in ("open", "opened", "total", "count"):
                        if child in nested and isinstance(nested[child], (str, int, float)):
                            if child in {"open", "opened"}:
                                found.setdefault("lifts_open", nested[child])
                            elif child in {"total", "count"}:
                                found.setdefault("lifts_total", nested[child])
                if normalized in {"pistes", "slopes", "pistestatus", "runs"} and isinstance(nested, dict):
                    for child in ("open", "opened", "total", "count"):
                        if child in nested and isinstance(nested[child], (str, int, float)):
                            if child in {"open", "opened"}:
                                found.setdefault("pistes_open_count", nested[child])
                            elif child in {"total", "count"}:
                                found.setdefault("pistes_total_count", nested[child])
                visit(nested)
        elif isinstance(item, list):
            for nested in item:
                visit(nested)

    visit(value)
    return found


def _html_metrics(text: str) -> dict[str, Any]:
    patterns = {
        "lifts": (
            r"(\d+)\s*(?:/|von|of)\s*(\d+)\s*(?:Lifte?|Anlagen|Bahnen)\s*"
            r"(?:offen|geöffnet|in Betrieb|open)",
            r"(?:Lifte?|Anlagen|Bahnen)\s*(\d+)\s*/\s*(\d+)\s*"
            r"(?:offen|geöffnet|in Betrieb|open)",
        ),
        "pistes": (
            r"(\d+)\s*(?:/|von|of)\s*(\d+)\s*(?:Pisten|Abfahrten|Ski runs?)\s*"
            r"(?:offen|geöffnet|open)",
            r"(?:Pisten|Abfahrten|Ski runs?)\s*(\d+)\s*/\s*(\d+)\s*"
            r"(?:offen|geöffnet|open)",
        ),
    }
    found: dict[str, Any] = {}
    for metric, choices in patterns.items():
        match = next(
            (match for pattern in choices if (match := re.search(pattern, text, re.I))),
            None,
        )
        if match:
            prefix = "lifts" if metric == "lifts" else "pistes"
            opened, total = int(match.group(1)), int(match.group(2))
            if total == 0 or opened > total:
                continue
            found["lifts_open" if prefix == "lifts" else "pistes_open_count"] = opened
            found["lifts_total" if prefix == "lifts" else "pistes_total_count"] = total
    for pattern in (
        r"\b(?:Betriebsstatus|Liftstatus)\s*:?\s*"
        r"(offen|geschlossen|teilweise geöffnet|open|closed)\b",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            status = match.group(1).lower()
            found["operating_status"] = (
                "closed" if status in {"geschlossen", "closed"}
                else "partial" if "teilweise" in status else "open"
            )
            break
    return found


def _quality(resort: dict[str, Any], page: dict[str, Any], text: str, fields: dict[str, Any]) -> str:
    if fields:
        return "live_html_or_embedded"
    if page["error"]:
        if _error_code(page) in {"blocked", "rate_limited"}:
            return "blocked"
        if _error_code(page) == "not_found":
            return "no_machine_source"
        return "transport_error"
    host = (urllib.parse.urlparse(str(page["final_url"] or page["url"])).hostname or "").lower()
    if any(host == domain or host.endswith("." + domain) for domain in REGIONAL_DOMAINS):
        return "region_only"
    if re.search(
        r"\b(?:loading|lade(?:n|t)?|wird geladen|werden geladen|please wait)\b",
        text,
        re.I,
    ):
        return "js_only"
    return "no_machine_source"


def _response_fields(page: dict[str, Any], url: str) -> tuple[dict[str, Any], str, list[str], list[str]]:
    """Extract explicit live fields and script/endpoint references from one response."""
    fields: dict[str, Any] = {}
    source_type = "json" if "json" in (page["content_type"] or "").lower() else "html"
    visible_text = ""
    scripts: list[str] = []
    endpoints: list[str] = []
    body = page["body"]
    if source_type == "json" or body.lstrip().startswith(("{", "[")):
        try:
            fields.update(_json_metrics(json.loads(body)))
            source_type = "json"
        except json.JSONDecodeError:
            source_type = "html"
    if source_type == "html":
        parser = DiscoveryHTML(str(page.get("final_url") or url))
        parser.feed(body)
        scripts = parser.scripts
        endpoints = parser.endpoints
        visible_text = " ".join(parser.visible)
        fields.update(_html_metrics(visible_text))
        for embedded in parser.embedded_json:
            try:
                fields.update(_json_metrics(json.loads(embedded)))
            except json.JSONDecodeError:
                continue
        return fields, source_type, scripts, endpoints
    return fields, source_type, scripts, endpoints


def _error_code(page: dict[str, Any]) -> str | None:
    status = page["http_status"]
    if status == 401 or status == 403:
        return "blocked"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if isinstance(status, int) and status >= 500:
        return "server_error"
    if page["error"]:
        error = str(page["error"]).lower()
        if "tls_certificate_error" in error or "certificate_verify_failed" in error:
            return "tls_certificate_error"
        if "timeout" in error:
            return "timeout"
        return "network_error"
    return None


def inspect_resort(resort: dict[str, Any]) -> dict[str, Any]:
    urls = list(dict.fromkeys(
        cleaned
        for field in ("status_url", "summary_url", "pistes_status_url", "website_url", "feed_url")
        if isinstance(resort.get(field), str)
        and (cleaned := clean_url(resort[field]))
    ))
    url = urls[0] if urls else None
    record: dict[str, Any] = {
        "id": resort["id"],
        "name": resort["name"],
        "url": url,
        "http_status": None,
        "content_type": None,
        "final_url": None,
        "source_type": None,
        "data_quality": None,
        "recognized_fields": {},
        "candidate_endpoints": [],
        "scripts": [],
        "asset_probes": [],
        "probes": [],
        "source_checks": [],
        "warnings": [],
    }
    if url is None:
        record.update(data_quality="no_machine_source", warnings=["missing_status_url"])
        return record

    fields: dict[str, Any] = {}
    candidates: set[str] = set()
    all_scripts: list[str] = []
    primary_page: dict[str, Any] | None = None
    visible_text = ""
    for source_url in urls[:5]:
        page = fetch(source_url)
        source_fields, source_type, scripts, endpoints = _response_fields(page, source_url)
        fields.update(source_fields)
        all_scripts.extend(scripts)
        candidates.update(endpoints)
        source_check = {
            "url": source_url,
            "final_url": page["final_url"],
            "http_status": page["http_status"],
            "content_type": page["content_type"],
            "error": page["error"],
            "error_code": _error_code(page),
            "source_type": source_type,
            "recognized_fields": source_fields,
        }
        record["source_checks"].append(source_check)
        if primary_page is None:
            primary_page = page
            record.update(
                http_status=page["http_status"],
                content_type=page["content_type"],
                final_url=page["final_url"],
                source_type=source_type,
            )
        if not page["error"] and source_type == "html":
            parser = DiscoveryHTML(str(page.get("final_url") or source_url))
            parser.feed(page["body"])
            visible_text = " ".join(parser.visible)
            for match in re.finditer(
                r"""["'`]((?:https?:)?//[^"'`\s]+|/[^"'`\s]+)["'`]""",
                page["body"],
            ):
                endpoint = clean_url(match.group(1), source_url)
                if endpoint and is_status_endpoint(endpoint):
                    candidates.add(endpoint)

    record["scripts"] = list(dict.fromkeys(all_scripts))[:40]
    if primary_page is None:
        record.update(data_quality="no_machine_source", warnings=["missing_status_url"])
        return record

    page_host = (urllib.parse.urlsplit(str(primary_page.get("final_url") or url)).hostname or "").lower()
    asset_candidates = list(dict.fromkeys(
        clean_url(script, str(primary_page.get("final_url") or url))
        for script in record["scripts"]
        if clean_url(script, str(primary_page.get("final_url") or url))
        and is_probeable_script(
            clean_url(script, str(primary_page.get("final_url") or url)) or "",
            page_host,
        )
    ))[:MAX_ASSETS_PER_RESORT]
    for asset_url in asset_candidates:
        asset = fetch(asset_url, "application/javascript,*/*")
        asset_record = {
            "url": asset_url,
            "http_status": asset["http_status"],
            "content_type": asset["content_type"],
            "error": asset["error"],
            "error_code": _error_code(asset),
            "candidate_endpoints": [],
        }
        record["asset_probes"].append(asset_record)
        if asset["error"]:
            continue
        for match in re.finditer(
            r"""["'`]((?:https?:)?//[^"'`\s]+|/[^"'`\s]+)["'`]""",
            asset["body"].replace("\\/", "/"),
        ):
            endpoint = clean_url(match.group(1), asset_url)
            if endpoint and is_status_endpoint(endpoint):
                candidates.add(endpoint)
                asset_record["candidate_endpoints"].append(endpoint)

    candidates = {
        candidate
        for candidate in candidates
        if is_status_endpoint(candidate)
        and candidate not in urls
        and candidate != primary_page.get("final_url")
    }
    for endpoint in sorted(candidates)[:MAX_ENDPOINTS_PER_RESORT]:
        probe = fetch(endpoint, "application/json,text/html,*/*")
        probe_fields: dict[str, Any] = {}
        if not probe["error"]:
            probe_fields, _, _, _ = _response_fields(probe, endpoint)
        probe_record = {
            "url": endpoint,
            "http_status": probe["http_status"],
            "content_type": probe["content_type"],
            "error": probe["error"],
            "error_code": _error_code(probe),
            "recognized_fields": probe_fields,
        }
        record["probes"].append(probe_record)
        if probe_fields:
            fields.update(probe_fields)
            record["candidate_endpoints"].append(endpoint)

    record["recognized_fields"] = fields
    record["data_quality"] = _quality(resort, primary_page, visible_text, fields)
    if not fields:
        errors = list(dict.fromkeys(
            check["error_code"]
            for check in record["source_checks"]
            if check["error_code"]
        ))
        record["warnings"] = errors or [record["data_quality"]]
    return record


def main() -> None:
    config = json.loads((ROOT / "resorts.json").read_text(encoding="utf-8"))
    previous_by_id: dict[str, dict[str, Any]] = {}
    if INPUT_DATA.exists():
        data = json.loads(INPUT_DATA.read_text(encoding="utf-8"))
        previous_by_id = {
            resort["id"]: resort for resort in data.get("resorts", [])
        }
    operating_fields = (
        "status",
        "lifts_open",
        "lifts_total",
        "pistes_open_count",
        "pistes_total_count",
    )
    resorts = [
        resort for resort in config["SKIGEBIETE"]
        if resort.get("active")
        and not any(
            previous_by_id.get(resort["id"], {}).get(field) is not None
            and field not in previous_by_id.get(resort["id"], {}).get("stale_fields", [])
            for field in operating_fields
        )
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as executor:
        results = list(executor.map(inspect_resort, resorts))

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scan_config": {
            "workers": WORKERS,
            "timeout_seconds": TIMEOUT,
            "minimum_per_host_interval_seconds": MIN_HOST_INTERVAL,
            "max_alternative_pages_per_resort": 5,
            "max_assets_per_resort": MAX_ASSETS_PER_RESORT,
            "max_endpoint_probes_per_resort": MAX_ENDPOINTS_PER_RESORT,
            "url_cleanup": [
                "html_entities",
                "unicode_escapes",
                "escaped_slashes",
                "control_characters",
                "trailing_backslashes",
            ],
        },
        "count": len(results),
        "quality_counts": dict(Counter(item["data_quality"] for item in results)),
        "results": results,
    }
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Discovery complete: {len(results)} resorts; quality={report['quality_counts']}")


if __name__ == "__main__":
    main()