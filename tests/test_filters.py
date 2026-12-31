"""Unit tests for match_filter rules, FilterClient fallback, and LocalStorage."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.downloader import build_match_filter
from src.filter_client import FilterClient
from src.storage import LocalStorage

FIXED_NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)

BASE_RULES = {
    "min_duration_sec": 60,
    "max_duration_sec": 1800,
    "min_views": 1000,
    "uploaded_within_days": 30,
    "exclude_live": True,
    "include_keywords": [],
    "exclude_keywords": ["#shorts", "trailer"],
    "max_resolution": 720,
}


def _valid_video(**overrides: object) -> dict[str, object]:
    video: dict[str, object] = {
        "id": "abc123",
        "title": "Python Automation Tutorial for Beginners",
        "duration": 600,
        "view_count": 5000,
        "upload_date": "20261220",
        "is_live": False,
        "live_status": "not_live",
    }
    video.update(overrides)
    return video


class TestMatchFilter:
    def test_accepts_valid_video(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        assert mf(_valid_video()) is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"is_live": True},
            {"live_status": "is_live"},
            {"live_status": "is_upcoming"},
        ],
    )
    def test_excludes_live_and_upcoming_streams(self, overrides: dict[str, object]) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        reason = mf(_valid_video(**overrides))
        assert reason is not None
        assert "live" in reason.lower()

    def test_allows_live_when_exclude_live_is_false(self) -> None:
        rules = {**BASE_RULES, "exclude_live": False}
        mf = build_match_filter(rules, now_utc=FIXED_NOW)
        assert mf(_valid_video(is_live=True, live_status="is_live")) is None

    def test_include_keywords_empty_allows_any_title(self) -> None:
        mf = build_match_filter({**BASE_RULES, "include_keywords": []}, now_utc=FIXED_NOW)
        assert mf(_valid_video(title="Completely Different Topic")) is None

    def test_include_keywords_case_insensitive(self) -> None:
        rules = {**BASE_RULES, "include_keywords": ["Python", "Automation"]}
        mf = build_match_filter(rules, now_utc=FIXED_NOW)
        assert mf(_valid_video(title="learn PYTHON basics")) is None
        reason = mf(_valid_video(title="JavaScript Deep Dive"))
        assert reason is not None
        assert "keyword" in reason.lower()

    def test_exclude_keywords_case_insensitive(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        assert mf(_valid_video(title="Quick Tip #SHORTS")) is not None
        assert mf(_valid_video(title="Course Official TRAILER")) is not None
        assert mf(_valid_video(title="Full Course Walkthrough")) is None

    def test_duration_bounds_and_boundaries(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        assert mf(_valid_video(duration=59)) is not None
        assert mf(_valid_video(duration=60)) is None
        assert mf(_valid_video(duration=1800)) is None
        assert mf(_valid_video(duration=1801)) is not None

    def test_incomplete_metadata_does_not_fail_duration_views_or_date(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        partial = {
            "id": "partial1",
            "title": "Python Automation Preview",
            "duration": None,
            "view_count": None,
            "upload_date": None,
            "is_live": False,
        }
        assert mf(partial, incomplete=True) is None
        assert mf(partial, incomplete=False) is None

    def test_include_keywords_defers_missing_title_when_incomplete(self) -> None:
        rules = {**BASE_RULES, "include_keywords": ["python"]}
        mf = build_match_filter(rules, now_utc=FIXED_NOW)
        assert mf({"id": "stub1", "title": None}, incomplete=True) is None
        assert mf({"id": "stub1", "title": None}, incomplete=False) is not None

    def test_min_views_threshold(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        assert mf(_valid_video(view_count=999)) is not None
        assert mf(_valid_video(view_count=1000)) is None
        assert mf(_valid_video(view_count=25000)) is None

    def test_upload_date_cutoff_utc(self) -> None:
        mf = build_match_filter(BASE_RULES, now_utc=FIXED_NOW)
        # 2026-12-31 minus 30 days = 2026-12-01
        assert mf(_valid_video(upload_date="20261201")) is None
        reason = mf(_valid_video(upload_date="20261130"))
        assert reason is not None
        assert "older" in reason.lower()

    def test_tracks_matched_and_filtered_entries(self) -> None:
        matched: dict[str, dict[str, object]] = {}
        filtered: dict[str, dict[str, object]] = {}
        mf = build_match_filter(
            BASE_RULES,
            now_utc=FIXED_NOW,
            matched_tracker=matched,
            filtered_tracker=filtered,
        )
        assert mf(_valid_video(id="ok1")) is None
        assert mf(_valid_video(id="bad1", view_count=10)) is not None
        assert "ok1" in matched
        assert "bad1" in filtered


class TestFilterClient:
    @staticmethod
    def _write_fallback(tmp_path: Path) -> tuple[Path, dict[str, object]]:
        fallback_data: dict[str, object] = {
            "sources": [{"type": "search", "value": "fallback query", "max_results": 2}],
            "filters": {"min_duration_sec": 60, "exclude_live": True},
        }
        path = tmp_path / "filters.json"
        path.write_text(json.dumps(fallback_data), encoding="utf-8")
        return path, fallback_data

    def test_fetches_remote_filters_when_service_reachable(self, tmp_path: Path) -> None:
        fallback_path, _ = self._write_fallback(tmp_path)
        remote_data = {
            "sources": [{"type": "search", "value": "remote query", "max_results": 5}],
            "filters": {"min_duration_sec": 120, "exclude_live": True},
        }
        mock_response = MagicMock()
        mock_response.json.return_value = remote_data
        mock_response.raise_for_status.return_value = None

        client = FilterClient(service_url="http://localhost:8000/filters", fallback_path=fallback_path)
        with patch("src.filter_client.requests.get", return_value=mock_response) as mock_get:
            result = client.fetch_filters()

        mock_get.assert_called_once_with("http://localhost:8000/filters", timeout=10)
        assert result == remote_data

    def test_falls_back_when_service_url_empty(self, tmp_path: Path) -> None:
        fallback_path, fallback_data = self._write_fallback(tmp_path)
        client = FilterClient(service_url="", fallback_path=fallback_path)
        with patch("src.filter_client.requests.get") as mock_get:
            result = client.fetch_filters()

        mock_get.assert_not_called()
        assert result == fallback_data

    def test_falls_back_when_service_unreachable(self, tmp_path: Path) -> None:
        fallback_path, fallback_data = self._write_fallback(tmp_path)
        client = FilterClient(service_url="http://127.0.0.1:9999/filters", fallback_path=fallback_path)
        with patch(
            "src.filter_client.requests.get",
            side_effect=requests.ConnectionError("connection refused"),
        ):
            result = client.fetch_filters()

        assert result == fallback_data

    def test_falls_back_on_http_error(self, tmp_path: Path) -> None:
        fallback_path, fallback_data = self._write_fallback(tmp_path)
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.HTTPError("500 Server Error")

        client = FilterClient(service_url="http://localhost:8000/filters", fallback_path=fallback_path)
        with patch("src.filter_client.requests.get", return_value=mock_response):
            result = client.fetch_filters()

        assert result == fallback_data

    def test_falls_back_on_invalid_payload_schema(self, tmp_path: Path) -> None:
        fallback_path, fallback_data = self._write_fallback(tmp_path)
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"unexpected": True}

        client = FilterClient(service_url="http://localhost:8000/filters", fallback_path=fallback_path)
        with patch("src.filter_client.requests.get", return_value=mock_response):
            result = client.fetch_filters()

        assert result == fallback_data


class TestLocalStorage:
    def test_output_template_and_metadata_jsonl(self, tmp_path: Path) -> None:
        storage = LocalStorage(
            download_dir=tmp_path / "downloads",
            archive_file=tmp_path / "data" / "downloaded.txt",
            metadata_log=tmp_path / "data" / "metadata.jsonl",
        )
        run_dt = date(2026, 12, 31)
        template = storage.get_output_template(run_date=run_dt)
        assert template.endswith("downloads/2026-12-31/%(id)s_%(title).80s.%(ext)s")
        assert (tmp_path / "downloads" / "2026-12-31").is_dir()

        archive_path = storage.get_archive_path()
        assert archive_path == tmp_path / "data" / "downloaded.txt"
        assert archive_path.parent.is_dir()

        record = storage.record_metadata(
            video_id="vid42",
            title="Testing UTF-8 — Python 🚀",
            channel="Example Channel",
            duration_sec=320,
            view_count=12345,
            upload_date="20261229",
            file_path="downloads/2026-12-31/vid42_Testing.mp4",
            matched_source="search:python automation tutorial",
        )

        lines = (tmp_path / "data" / "metadata.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed == record
        assert parsed["video_id"] == "vid42"
        assert parsed["downloaded_at"].endswith("+00:00")
        assert set(parsed.keys()) == {
            "video_id",
            "title",
            "channel",
            "duration_sec",
            "view_count",
            "upload_date",
            "file_path",
            "matched_source",
            "downloaded_at",
        }

    def test_remove_archive_entry(self, tmp_path: Path) -> None:
        storage = LocalStorage(
            download_dir=tmp_path / "downloads",
            archive_file=tmp_path / "data" / "downloaded.txt",
            metadata_log=tmp_path / "data" / "metadata.jsonl",
        )
        storage.archive_file.parent.mkdir(parents=True, exist_ok=True)
        storage.archive_file.write_text("youtube aaa111\nyoutube bbb222\n", encoding="utf-8")

        assert storage.remove_archive_entry("aaa111") is True
        assert storage.remove_archive_entry("aaa111") is False
        assert storage.archive_file.read_text(encoding="utf-8") == "youtube bbb222\n"

    def test_normalize_recorded_path_uses_posix_slashes(self) -> None:
        from src.downloader import _normalize_recorded_path

        assert "\\" not in _normalize_recorded_path("downloads\\2026-12-31\\vid_title.mp4")
