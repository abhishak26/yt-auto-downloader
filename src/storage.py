"""Abstract storage interface and local filesystem implementation."""

from __future__ import annotations

import json
import threading
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional


class StorageBackend(ABC):
    """Interface for persisting downloaded media, archive state, and metadata logs."""

    @abstractmethod
    def ensure_directories(self, run_date: Optional[date] = None) -> None:
        """Ensure required storage directories exist for the given run date."""

    @abstractmethod
    def get_output_template(self, run_date: Optional[date] = None) -> str:
        """Return the yt-dlp output template string for the given run date."""

    @abstractmethod
    def get_archive_path(self) -> Path:
        """Return the path to the yt-dlp download archive file."""

    @abstractmethod
    def record_metadata(
        self,
        *,
        video_id: str,
        title: str,
        channel: str,
        duration_sec: Optional[int | float],
        view_count: Optional[int],
        upload_date: Optional[str],
        file_path: str,
        matched_source: str,
        downloaded_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Persist metadata for a newly downloaded video."""


class LocalStorage(StorageBackend):
    """Local disk storage backend organized by YYYY-MM-DD run date."""

    def __init__(
        self,
        download_dir: Path | str = "downloads",
        archive_file: Path | str = "data/downloaded.txt",
        metadata_log: Path | str = "data/metadata.jsonl",
    ) -> None:
        self.download_dir = Path(download_dir)
        self.archive_file = Path(archive_file)
        self.metadata_log = Path(metadata_log)
        self._lock = threading.Lock()

    def ensure_directories(self, run_date: Optional[date] = None) -> None:
        """Create downloads/YYYY-MM-DD/ and parent directories for data files."""
        target_date = run_date or datetime.now(timezone.utc).date()
        date_dir = self.download_dir / target_date.strftime("%Y-%m-%d")
        date_dir.mkdir(parents=True, exist_ok=True)
        self.archive_file.parent.mkdir(parents=True, exist_ok=True)
        self.metadata_log.parent.mkdir(parents=True, exist_ok=True)

    def get_output_template(self, run_date: Optional[date] = None) -> str:
        """Return downloads/YYYY-MM-DD/%(id)s_%(title).80s.%(ext)s template."""
        target_date = run_date or datetime.now(timezone.utc).date()
        date_dir = self.download_dir / target_date.strftime("%Y-%m-%d")
        date_dir.mkdir(parents=True, exist_ok=True)
        return f"{date_dir.as_posix()}/%(id)s_%(title).80s.%(ext)s"

    def get_archive_path(self) -> Path:
        """Ensure parent directory exists and return the deduplication archive path."""
        self.archive_file.parent.mkdir(parents=True, exist_ok=True)
        return self.archive_file

    def remove_archive_entry(self, video_id: str) -> bool:
        """Remove a video ID from downloaded.txt; return True if an entry was removed."""
        target_id = video_id.strip()
        if not target_id or not self.archive_file.exists():
            return False
        with self._lock:
            lines = self.archive_file.read_text(encoding="utf-8", errors="replace").splitlines()
            kept = [line for line in lines if line.strip().split()[-1:] != [target_id]]
            if len(kept) == len(lines):
                return False
            self.archive_file.write_text(
                ("\n".join(kept) + "\n") if kept else "",
                encoding="utf-8",
            )
            return True

    def record_metadata(
        self,
        *,
        video_id: str,
        title: str,
        channel: str,
        duration_sec: Optional[int | float],
        view_count: Optional[int],
        upload_date: Optional[str],
        file_path: str,
        matched_source: str,
        downloaded_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append one UTF-8 JSON line describing a downloaded video to metadata.jsonl."""
        entry: dict[str, Any] = {
            "video_id": video_id,
            "title": title,
            "channel": channel,
            "duration_sec": duration_sec,
            "view_count": view_count,
            "upload_date": upload_date,
            "file_path": file_path,
            "matched_source": matched_source,
            "downloaded_at": downloaded_at or datetime.now(timezone.utc).isoformat(),
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            self.metadata_log.parent.mkdir(parents=True, exist_ok=True)
            with self.metadata_log.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return entry
