import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import discover_sources
import update_ski_data as updater


def sample_config(tmp_path: Path, **overrides) -> dict:
    resort = {
        "id": "test-resort",
        "name": "Test Resort",
        "region": "Tirol",
        "country": "AT",
        "latitude": 47.1,
        "longitude": 11.4,
        "feed_url": "https://example.test/feed.json",
        "field_map": {
            "operating_status": "status",
            "lifts_open": "lifts.open",
            "lifts_total": "lifts.total",
            "pistes_open_count": "pistes.open",
            "pistes_total_count": "pistes.total",
            "snow_depth_valley_cm": "snow.valley",
            "snow_depth_mountain_cm": "snow.mountain",
            "snowfall_24h_cm": "snow.new_24h",
            "weather_condition": "weather.text",
            "temperature_c": "weather.temp",
            "wind_kmh": "weather.wind",
            "visibility_m": "weather.visibility",
        },
    }
    resort.update(overrides)
    return {
        "schema_version": 1,
        "request_timeout_seconds": 5,
        "output_file": str(tmp_path / "ski_data.json"),
        "resorts": [resort],
    }


def sample_feed() -> dict:
    return {
        "status": "open",
        "lifts": {"open": 4, "total": 6},
        "pistes": {"open": 10, "total": 12},
        "snow": {"valley": 35, "mountain": 85, "new_24h": 5},
        "weather": {"text": "Snow", "temp": -4.2, "wind": 18, "visibility": 2500},
    }


def sample_weather(now: datetime) -> dict:
    hour = now.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00")
    return {
        "current": {
            "temperature_2m": -6.0,
            "wind_speed_10m": 22.0,
            "weather_code": 71,
        },
        "hourly": {
            "time": [hour],
            "visibility": [1800],
            "snowfall": [1.5],
        },
    }


class CoverageTierTests(unittest.TestCase):
    def test_requires_fresh_complete_lift_and_piste_pairs_for_full_coverage(self) -> None:
        self.assertEqual(
            updater.classify_coverage_tier(
                active=True,
                status="offen",
                lifts_open=4,
                lifts_total=6,
                pistes_open_count=10,
                pistes_total_count=12,
            ),
            "live_full",
        )

    def test_partial_coverage_uses_fresh_operating_values_even_if_quality_is_unrelated(self) -> None:
        self.assertEqual(
            updater.classify_coverage_tier(
                active=True,
                status=None,
                lifts_open=4,
                lifts_total=6,
                pistes_open_count=None,
                pistes_total_count=None,
                stale_fields=["lifts_open"],
            ),
            "live_partial",
        )

    def test_stale_operating_values_are_not_counted_as_live_coverage(self) -> None:
        self.assertEqual(
            updater.classify_coverage_tier(
                active=True,
                status="offen",
                lifts_open=4,
                lifts_total=6,
                pistes_open_count=10,
                pistes_total_count=12,
                stale_fields=[
                    "status",
                    "lifts_open",
                    "lifts_total",
                    "pistes_open_count",
                    "pistes_total_count",
                ],
            ),
            "weather_only",
        )

    def test_inactive_resorts_have_their_own_tier(self) -> None:
        self.assertEqual(
            updater.classify_coverage_tier(
                active=False,
                status=None,
                lifts_open=None,
                lifts_total=None,
                pistes_open_count=None,
                pistes_total_count=None,
            ),
            "inactive",
        )


class UpdateSkiDataTests(unittest.TestCase):
    def test_successful_run_writes_versioned_output(self) -> None:
        now = datetime(2026, 1, 15, 8, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = sample_config(tmp_path)
            output_path = tmp_path / "ski_data.json"

            with (
                mock.patch.object(updater, "fetch_json", side_effect=[sample_feed(), sample_weather(now)]),
                mock.patch.object(updater, "utc_now", return_value=now),
            ):
                payload = updater.build_payload(config, output_path, now)
                updater.write_json_atomically(output_path, payload)

            written = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(written["schema_version"], 1)
            self.assertEqual(written["count_total"], 1)
            self.assertEqual(written["count_ok"], 1)
            resort = written["resorts"][0]
            self.assertEqual(resort["status"], "offen")
            self.assertEqual(resort["lifts_open"], 4)
            self.assertEqual(resort["pistes_open_count"], 10)
            self.assertEqual(resort["snow_valley_cm"], 35.0)
            self.assertEqual(resort["weather"], "Leichter Schneefall")
            self.assertEqual(resort["temp_c"], -6.0)
            self.assertEqual(resort["wind"], 22.0)
            self.assertEqual(resort["source_status"], "ok")
            self.assertEqual(resort["stale_fields"], [])
            self.assertEqual(resort["coverage_tier"], "live_full")

    def test_failed_fetch_preserves_previous_metrics_and_marks_error(self) -> None:
        now = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = sample_config(tmp_path)
            output_path = tmp_path / "ski_data.json"
            previous = {
                "schema_version": 1,
                "generated_at": "2026-01-15T08:00:00Z",
                "count_total": 1,
                "count_ok": 1,
                "resorts": [
                    {
                        "id": "test-resort",
                        "name": "Test Resort",
                        "region": "Tirol",
                        "status": "offen",
                        "lifts_open": 4,
                        "lifts_total": 6,
                        "pistes_open_count": 10,
                        "pistes_total_count": 12,
                        "snow_valley_cm": 35.0,
                        "snow_mountain_cm": 85.0,
                        "new_snow_cm": 5.0,
                        "weather": "Klar",
                        "temp_c": -3.0,
                        "wind": 12.0,
                        "updated_at": "2026-01-15T08:00:00Z",
                        "source_status": "ok",
                        "status_url": None,
                        "website_url": None,
                        "active": True,
                        "data_quality": "live",
                        "status_error": None,
                        "weather_error": None,
                    }
                ],
            }
            output_path.write_text(json.dumps(previous), encoding="utf-8")

            with mock.patch.object(updater, "fetch_json", side_effect=OSError("network down")):
                payload = updater.build_payload(config, output_path, now)
                updater.write_json_atomically(output_path, payload)

            resort = payload["resorts"][0]
            self.assertEqual(resort["source_status"], "error")
            self.assertEqual(resort["coverage_tier"], "weather_only")
            self.assertEqual(resort["lifts_open"], 4)
            self.assertEqual(resort["temp_c"], -3.0)
            self.assertEqual(resort["updated_at"], "2026-01-15T08:00:00Z")
            self.assertIn("lifts_open", resort["stale_fields"])
            self.assertIn("temp_c", resort["stale_fields"])

    def test_invalid_config_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "bad.json"
            config_path.write_text(
                json.dumps({"SKIGEBIETE": [{"id": "x", "name": "X", "region": "Tirol", "country": "AT", "feed_url": "http://insecure.test/feed.json"}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                updater.load_config(config_path)

    def test_inactive_resort_with_status_url_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "inactive_bad.json"
            config_path.write_text(
                json.dumps(
                    {
                        "SKIGEBIETE": [
                            {
                                "id": "inactive-bad",
                                "name": "Inactive Bad",
                                "region": "Oberösterreich",
                                "country": "AT",
                                "active": False,
                                "status_url": "https://example.test/status",
                                "scraper": None,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                updater.load_config(config_path)

    def test_corrupt_previous_output_does_not_abort_refresh(self) -> None:
        now = datetime(2026, 1, 15, 8, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = sample_config(tmp_path)
            output_path = tmp_path / "ski_data.json"
            output_path.write_text("{not valid json", encoding="utf-8")

            with mock.patch.object(updater, "fetch_json", side_effect=[sample_feed(), sample_weather(now)]):
                payload = updater.build_payload(config, output_path, now)

            self.assertEqual(payload["resorts"][0]["source_status"], "ok")

    def test_atomic_write_preserves_existing_file_on_validation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            output_path = tmp_path / "ski_data.json"
            original = '{"keep": true}\n'
            output_path.write_text(original, encoding="utf-8")

            with self.assertRaises(ValueError):
                updater.write_json_atomically(output_path, {"schema_version": 999})

            self.assertEqual(output_path.read_text(encoding="utf-8"), original)

    def test_cli_returns_nonzero_when_any_resort_errors(self) -> None:
        now = datetime(2026, 1, 15, 8, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "resorts.json"
            config_path.write_text(json.dumps(sample_config(tmp_path)), encoding="utf-8")
            stdout = io.StringIO()

            with (
                mock.patch.object(updater, "fetch_json", side_effect=OSError("offline")),
                mock.patch.object(updater, "utc_now", return_value=now),
                redirect_stdout(stdout),
            ):
                code = updater.main(["--config", str(config_path)])

            self.assertEqual(code, 2)
            self.assertIn("1 Fehler", stdout.getvalue())

    def test_generic_status_page_reads_embedded_json_counts(self) -> None:
        page = """
        <html>
          <script type="application/ld+json">
            {"lifts": {"open": 5, "total": 8}, "pistes": {"open": 12, "total": 15}}
          </script>
        </html>
        """
        fields, warnings = updater.parse_generic_status_page(page, {})
        self.assertEqual(fields["lifts_open"], 5)
        self.assertEqual(fields["lifts_total"], 8)
        self.assertEqual(fields["pistes_open_count"], 12)
        self.assertEqual(fields["pistes_total_count"], 15)
        self.assertEqual(fields["operating_status"], "partial")
        self.assertEqual(warnings, [])

    def test_discover_sources_handles_missing_ski_data_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "resorts.json").write_text(
                json.dumps(
                    {
                        "SKIGEBIETE": [
                            {
                                "id": "demo",
                                "name": "Demo Resort",
                                "region": "Tirol",
                                "country": "AT",
                                "active": True,
                                "status_url": "https://example.test/status",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            fake_report = {
                "url": "https://example.test/status",
                "http_status": 200,
                "content_type": "text/html",
                "final_url": "https://example.test/status",
                "source_type": "html",
                "data_quality": "no_machine_source",
                "recognized_fields": {},
                "candidate_endpoints": [],
                "scripts": [],
                "asset_probes": [],
                "probes": [],
                "source_checks": [],
                "warnings": ["no_machine_source"],
            }
            with (
                mock.patch.object(discover_sources, "ROOT", tmp_path),
                mock.patch.object(discover_sources, "INPUT_DATA", tmp_path / "ski_data.json"),
                mock.patch.object(discover_sources, "OUTPUT", tmp_path / "discovery_report.json"),
                mock.patch.object(discover_sources, "inspect_resort", return_value={"id": "demo", "name": "Demo Resort", **fake_report}),
            ):
                discover_sources.main()

            report = json.loads((tmp_path / "discovery_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["count"], 1)


if __name__ == "__main__":
    unittest.main()