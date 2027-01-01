"""Unit tests for dashboard helper logic and safety checks."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from src.dashboard import (
    _derive_health_url,
    _is_within_dir,
    _JobManager,
    _list_videos,
    _normalize_file_path,
    _validate_youtube_url,
)
from src.storage import LocalStorage


class TestDashboardHelpers:
    def test_derive_health_url(self) -> None:
        assert _derive_health_url("http://localhost:8000/filters") == "http://localhost:8000/health"
        assert _derive_health_url("http://filter-service:8000/filters/") == "http://filter-service:8000/health"
        assert _derive_health_url("https://api.example.com/v1/filters") == "https://api.example.com/v1/health"
        assert _derive_health_url("") is None

    def test_normalize_windows_and_posix_paths(self) -> None:
        p = _normalize_file_path("downloads\\2026-12-31\\abc_video.mp4")
        assert p.as_posix().endswith("downloads/2026-12-31/abc_video.mp4")

    def test_is_within_dir_blocks_traversal(self, tmp_path: Path) -> None:
        base = tmp_path / "downloads"
        base.mkdir()
        safe = base / "2026-12-31" / "video.mp4"
        escape = base / ".." / "secret.txt"
        assert _is_within_dir(safe, base) is True
        assert _is_within_dir(escape, base) is False

    def test_validate_youtube_url(self) -> None:
        assert _validate_youtube_url("https://www.youtube.com/watch?v=abc123") == "https://www.youtube.com/watch?v=abc123"
        assert _validate_youtube_url("https://youtu.be/abc123") == "https://youtu.be/abc123"
        assert _validate_youtube_url("https://www.youtube.com/shorts/abc123") == "https://www.youtube.com/shorts/abc123"
        with pytest.raises(ValueError, match="http"):
            _validate_youtube_url("file:///etc/passwd")
        with pytest.raises(ValueError, match="youtube"):
            _validate_youtube_url("https://example.com/watch?v=abc123")
        with pytest.raises(ValueError, match="specific"):
            _validate_youtube_url("https://www.youtube.com/")
        with pytest.raises(ValueError, match="video ID"):
            _validate_youtube_url("https://www.youtube.com/watch")
        with pytest.raises(ValueError, match="video ID"):
            _validate_youtube_url("https://www.youtube.com/watch?v=")

    def test_list_videos_reads_metadata_and_discovers_untracked_mp4(self, tmp_path: Path) -> None:
        downloads = tmp_path / "downloads" / "2026-12-31"
        downloads.mkdir(parents=True)
        tracked_file = downloads / "vid1_Tracked Video.mp4"
        tracked_file.write_bytes(b"mp4-tracked")
        untracked_file = downloads / "vid2_Untracked Clip.mp4"
        untracked_file.write_bytes(b"mp4-untracked-123")

        storage = LocalStorage(
            download_dir=tmp_path / "downloads",
            archive_file=tmp_path / "data" / "downloaded.txt",
            metadata_log=tmp_path / "data" / "metadata.jsonl",
        )
        storage.record_metadata(
            video_id="vid1",
            title="Tracked Video",
            channel="Test Channel",
            duration_sec=120,
            view_count=500,
            upload_date="20261230",
            file_path=str(tracked_file),
            matched_source="search:test",
            downloaded_at="2026-12-31T10:00:00+00:00",
        )

        videos = _list_videos(storage)
        by_id = {v["video_id"]: v for v in videos}
        assert set(by_id.keys()) == {"vid1", "vid2"}
        assert by_id["vid1"]["file_exists"] is True
        assert by_id["vid1"]["size_bytes"] == len(b"mp4-tracked")
        assert by_id["vid1"]["stream_url"] == "/api/videos/vid1/stream"
        assert by_id["vid2"]["matched_source"] == "local_disk"
        assert by_id["vid2"]["title"] == "Untracked Clip"


class TestJobManager:
    def test_prevents_overlapping_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = _JobManager()
        gate = threading.Event()

        def fake_job(config: dict, storage: object, dry_run: bool = False) -> dict:
            gate.wait(timeout=2)
            return {
                "sources_processed": 1,
                "matched_count": 0,
                "filtered_count": 0,
                "downloaded_count": 0,
                "dry_run": dry_run,
            }

        monkeypatch.setattr("src.dashboard.run_download_job", fake_job)
        monkeypatch.setattr(
            "src.dashboard.FilterClient.fetch_filters",
            lambda _self: {"sources": [], "filters": {}},
        )

        started = manager.start(dry_run=True)
        assert started["running"] is True
        with pytest.raises(RuntimeError, match="already running"):
            manager.start(dry_run=False)

        gate.set()
        for _ in range(40):
            if not manager.status()["running"]:
                break
            time.sleep(0.05)

        final = manager.status()
        assert final["running"] is False
        assert final["last_summary"]["dry_run"] is True
        assert final["last_error"] is None

    def test_start_quick_download(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = _JobManager()

        def fake_quick(url: str, storage: object, *, max_resolution: int = 720) -> dict:
            return {
                "sources_processed": 1,
                "matched_count": 1,
                "filtered_count": 0,
                "downloaded_count": 1,
                "dry_run": False,
                "url": url,
                "max_resolution": max_resolution,
            }

        monkeypatch.setattr("src.dashboard.download_single_url", fake_quick)
        started = manager.start_quick_download(
            url="https://youtu.be/xyz999",
            max_resolution=1080,
        )
        assert started["mode"] == "quick-download"

        for _ in range(40):
            if not manager.status()["running"]:
                break
            time.sleep(0.05)

        final = manager.status()
        assert final["running"] is False
        assert final["last_summary"]["downloaded_count"] == 1
        assert final["last_error"] is None
