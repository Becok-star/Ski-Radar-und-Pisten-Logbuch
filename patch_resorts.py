#!/usr/bin/env python3
"""Apply targeted, schema-valid updates to resorts.json."""

from __future__ import annotations

import json
from pathlib import Path


RESORTS_PATH = Path(__file__).resolve().parent / "resorts.json"


def main() -> None:
    if not RESORTS_PATH.exists():
        raise FileNotFoundError(f"Nicht gefunden: {RESORTS_PATH}")

    data = json.loads(RESORTS_PATH.read_text(encoding="utf-8"))
    resorts = data.get("SKIGEBIETE")
    if not isinstance(resorts, list):
        raise ValueError("resorts.json enthält keine SKIGEBIETE-Liste.")

    updated = 0
    for resort in resorts:
        if not isinstance(resort, dict):
            continue
        resort_id = resort.get("id")
        active = resort.get("active", True)

        if resort_id == "obertauern" and active:
            resort["scraper"] = "parse_js_widget_status_page"
            resort["discovery_quality"] = "js_only"
            updated += 1

        if active and resort.get("discovery_quality") == "region_only":
            resort["scraper"] = "parse_regional_directory_page"
            resort.setdefault(
                "status_note",
                "Nur Regionsportal hinterlegt; offizielle Live-Statusseite lokal ergänzen.",
            )
            updated += 1

    RESORTS_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"resorts.json aktualisiert ({updated} Einträge angepasst).")


if __name__ == "__main__":
    main()