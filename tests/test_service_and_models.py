"""Unit tests for filter models, service CLI config, downloader helpers, and dashboard API handlers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src import dashboard
from src.downloader import _build_source_target, _extract_record_fields
from src.mock_filter_service import FilterConfig, FilterRules, SourceConfig, _FilterStore
from src.service import _resolve_interval_minutes, parse_args
from src.storage import LocalStorage


class TestFilterModelsAndStore:
    def test_source_config_strips_and_rejects_blank_value(self) -> None:
        src = SourceConfig(type="search", value="  python tutorials  ", max_results=5)
        assert src.value == "python tutorials"

        with pytest.raises(ValidationError):
            SourceConfig(type="search", value="   ", max_results=3)

    def test_filter_rules_rejects_inverted_duration_bounds(self) -> None:
        with pytest.raises(ValidationError, match="max_duration_sec"):
            FilterRules(min_duration_sec=300, max_duration_sec=120)

    def test_filter_store_load_and_update_roundtrip(self, tmp_path: Path) -> None:
        config_path = tmp_path / "filters.json"
        initial = {
            "sources": [{"type": "search", "value": "fastapi", "max_results": 2}],
            "filters": {"min_duration_sec": 60, "max_resolution": 720},
        }
        config_path.write_text(json.dumps(initial), encoding="utf-8")

        store = _FilterStore(config_path)
        loaded = store.load()
        assert loaded.sources[0].value == "fastapi"

        updated_cfg = FilterConfig(
            sources=[SourceConfig(type="channel", value="https://www.youtube.com/@freecodecamp/videos", max_results=4)],
            filters=FilterRules(min_duration_sec=120, max_duration_sec=900, max_resolution=1080),
        )
        store.update(updated_cfg)
        reloaded = _FilterStore(config_path).load()
        assert reloaded.filters.max_resolution == 1080
        assert reloaded.sources[0].max_results == 4


class TestServiceCliConfig:
    def test_parse_args_defaults_and_flags(self) -> None:
        default_args = parse_args([])
        assert default_args.once is False
        assert default_args.dry_run is False
        assert default_args.interval_minutes is None

        custom_args = parse_args(["--once", "--dry-run", "--interval-minutes", "15"])
        assert custom_args.once is True
        assert custom_args.dry_run is True
        assert custom_args.interval_minutes == 15

    def test_resolve_interval_minutes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _resolve_interval_minutes(25) == 25
        with pytest.raises(ValueError, match="positive"):
            _resolve_interval_minutes(0)

        monkeypatch.setenv("RUN_INTERVAL_MINUTES", "45")
        assert _resolve_interval_minutes(None) == 45

        monkeypatch.setenv("RUN_INTERVAL_MINUTES", "invalid")
        with pytest.raises(ValueError, match="Invalid RUN_INTERVAL_MINUTES"):
            _resolve_interval_minutes(None)

        monkeypatch.setenv("RUN_INTERVAL_MINUTES", "-5")
        with pytest.raises(ValueError, match="positive"):
            _resolve_interval_minutes(None)


class TestDownloaderHelpers:
    def test_build_source_target(self) -> None:
        assert _build_source_target({"type": "search", "value": "pytest", "max_results": 4}) == (
            "search",
            "ytsearch4:pytest",
            4,
        )
        assert _build_source_target(
            {"type": "playlist", "value": "https://www.youtube.com/playlist?list=PL123", "max_results": 5}
        ) == ("playlist", "https://www.youtube.com/playlist?list=PL123", 5)
        assert _build_source_target({"type": "search", "value": "  ", "max_results": 3}) is None
        assert _build_source_target({"type": "unknown", "value": "abc", "max_results": 3}) is None

    def test_extract_record_fields_normalizes_path_and_uploader(self) -> None:
        fields = _extract_record_fields(
            {
                "id": "vid77",
                "title": "Sample Video",
                "uploader": "Fallback Uploader",
                "duration": 240,
                "view_count": 4200,
                "upload_date": "20270101",
            },
            matched_source="search:sample",
            fallback_path="downloads\\2027-01-01\\vid77_Sample Video.mp4",
        )
        assert fields["video_id"] == "vid77"
        assert fields["channel"] == "Fallback Uploader"
        assert fields["file_path"] == "downloads/2027-01-01/vid77_Sample Video.mp4"


class TestDashboardEndpoints:
    def test_logs_and_archive_handlers(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        log_file = tmp_path / "logs" / "service.log"
        log_file.parent.mkdir(parents=True)
        log_file.write_text(
            "\n".join(
                [
                    "2027-01-01 12:00:00 | INFO     | src.downloader | MATCHED [a1] First",
                    "2027-01-01 12:00:01 | INFO     | src.downloader | FILTERED OUT [b2] Second",
                    "2027-01-01 12:00:02 | INFO     | src.downloader | RECORDED [a1] First -> downloads/a1.mp4",
                    "2027-01-01 12:00:03 | ERROR    | src.downloader | Network timeout",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(dashboard, "LOG_FILE", log_file)

        res = dashboard.api_get_logs(tail=50, level="ERROR", q="timeout")
        assert res["counts"] == {"matched": 1, "filtered": 1, "recorded": 1, "error": 1}
        assert len(res["lines"]) == 1
        assert res["lines"][0]["level"] == "ERROR"

        storage = LocalStorage(
            download_dir=tmp_path / "downloads",
            archive_file=tmp_path / "data" / "downloaded.txt",
            metadata_log=tmp_path / "data" / "metadata.jsonl",
        )
        storage.archive_file.parent.mkdir(parents=True, exist_ok=True)
        storage.archive_file.write_text("youtube vid1\nyoutube vid2\n", encoding="utf-8")
        monkeypatch.setattr(dashboard, "_get_storage", lambda: storage)

        archive_res = dashboard.api_get_archive()
        assert archive_res["count"] == 2

        removed = dashboard.api_remove_archive_entry("vid1")
        assert removed == {"removed": True, "video_id": "vid1"}

        with pytest.raises(HTTPException) as exc_info:
            dashboard.api_remove_archive_entry("vid1")
        assert exc_info.value.status_code == 404
