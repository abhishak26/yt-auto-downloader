"""Application web dashboard and management API for yt-auto-downloader."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import parse_qs, urlparse, urlunparse

import requests
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.downloader import download_single_url, run_download_job
from src.filter_client import DEFAULT_FALLBACK_PATH, FilterClient
from src.mock_filter_service import FilterConfig
from src.storage import LocalStorage

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
LOG_FILE = Path("logs") / "service.log"
_LOG_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*\|\s*"
    r"(?P<level>[A-Z]+)\s*\|\s*(?P<logger>[^|]+?)\s*\|\s*(?P<message>.*)$"
)

logger = logging.getLogger(__name__)


def _ensure_file_logging(log_file: Path = LOG_FILE) -> None:
    """Ensure src.* loggers append UTF-8 records to logs/service.log."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    target_path = log_file.resolve()

    src_logger = logging.getLogger("src")
    src_logger.setLevel(logging.INFO)
    for handler in src_logger.handlers:
        if isinstance(handler, logging.FileHandler):
            try:
                if Path(handler.baseFilename).resolve() == target_path:
                    return
            except Exception:
                continue

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    src_logger.addHandler(file_handler)


def _get_storage() -> LocalStorage:
    return LocalStorage(
        download_dir=os.getenv("DOWNLOAD_DIR", "downloads"),
        archive_file=os.getenv("ARCHIVE_FILE", "data/downloaded.txt"),
        metadata_log=os.getenv("METADATA_LOG", "data/metadata.jsonl"),
    )


def _get_filter_service_url() -> str:
    return os.getenv("FILTER_SERVICE_URL", "").strip()


def _derive_health_url(filters_url: str) -> Optional[str]:
    if not filters_url:
        return None
    parsed = urlparse(filters_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    path = parsed.path.rstrip("/")
    if path.endswith("/filters"):
        health_path = f"{path[:-len('/filters')]}/health"
    else:
        health_path = "/health"
    return urlunparse((parsed.scheme, parsed.netloc, health_path, "", "", ""))


def _check_ffmpeg() -> dict[str, Any]:
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        return {"available": False, "path": None, "version": None}
    version_line = None
    try:
        completed = subprocess.run(
            [ffmpeg_path, "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if completed.stdout:
            version_line = completed.stdout.splitlines()[0].strip()
    except Exception:
        version_line = None
    return {"available": True, "path": ffmpeg_path, "version": version_line}


def _check_filter_service() -> dict[str, Any]:
    filters_url = _get_filter_service_url()
    health_url = _derive_health_url(filters_url)
    if not health_url:
        return {
            "online": False,
            "service_url": filters_url,
            "health_url": None,
            "mode": "local_fallback",
        }
    try:
        resp = requests.get(health_url, timeout=2)
        online = resp.status_code == 200
        return {
            "online": online,
            "service_url": filters_url,
            "health_url": health_url,
            "status_code": resp.status_code,
            "mode": "remote" if online else "local_fallback",
        }
    except requests.RequestException as exc:
        return {
            "online": False,
            "service_url": filters_url,
            "health_url": health_url,
            "error": str(exc),
            "mode": "local_fallback",
        }


def _write_fallback_config(config: FilterConfig, path: Path = DEFAULT_FALLBACK_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(path)


def _normalize_file_path(raw_path: str) -> Path:
    """Resolve stored file paths cross-platform (handles Windows backslashes on POSIX)."""
    normalized = raw_path.replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute():
        return candidate
    return Path.cwd() / candidate


def _is_within_dir(candidate: Path, base_dir: Path) -> bool:
    try:
        candidate.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def _read_metadata_records(metadata_log: Path) -> list[dict[str, Any]]:
    if not metadata_log.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in metadata_log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                records.append(item)
        except json.JSONDecodeError:
            continue
    return records


def _read_archive_ids(archive_file: Path) -> list[str]:
    if not archive_file.exists():
        return []
    ids: list[str] = []
    for line in archive_file.read_text(encoding="utf-8", errors="replace").splitlines():
        entry = line.strip()
        if entry:
            ids.append(entry)
    return ids


def _list_videos(storage: LocalStorage) -> list[dict[str, Any]]:
    download_root = storage.download_dir.resolve()
    metadata_records = _read_metadata_records(storage.metadata_log)
    by_id: dict[str, dict[str, Any]] = {}
    known_files: set[Path] = set()

    for record in metadata_records:
        video_id = str(record.get("video_id") or "").strip()
        raw_fp = str(record.get("file_path") or "")
        file_obj = _normalize_file_path(raw_fp) if raw_fp else None
        exists = bool(file_obj and _is_within_dir(file_obj, download_root) and file_obj.is_file())
        size_bytes = file_obj.stat().st_size if exists and file_obj else 0
        rel_path = ""
        if exists and file_obj:
            resolved = file_obj.resolve()
            known_files.add(resolved)
            rel_path = resolved.relative_to(download_root).as_posix()

        entry = {
            **record,
            "video_id": video_id,
            "file_exists": exists,
            "size_bytes": size_bytes,
            "relative_path": rel_path,
            "stream_url": f"/api/videos/{video_id}/stream" if exists and video_id else None,
            "download_url": f"/api/videos/{video_id}/download" if exists and video_id else None,
        }
        if video_id:
            by_id[video_id] = entry

    # Also surface any .mp4 files under downloads/ not yet present in metadata.jsonl.
    if download_root.exists():
        for mp4 in sorted(download_root.rglob("*.mp4")):
            resolved = mp4.resolve()
            if resolved in known_files:
                continue
            stem_parts = mp4.stem.split("_", 1)
            inferred_id = stem_parts[0] if stem_parts else mp4.stem
            if inferred_id in by_id and by_id[inferred_id]["file_exists"]:
                continue
            inferred_title = stem_parts[1] if len(stem_parts) > 1 else mp4.stem
            stat = resolved.stat()
            by_id[inferred_id] = {
                "video_id": inferred_id,
                "title": inferred_title,
                "channel": "Unknown",
                "duration_sec": None,
                "view_count": None,
                "upload_date": None,
                "file_path": str(mp4),
                "matched_source": "local_disk",
                "downloaded_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                "file_exists": True,
                "size_bytes": stat.st_size,
                "relative_path": resolved.relative_to(download_root).as_posix(),
                "stream_url": f"/api/videos/{inferred_id}/stream",
                "download_url": f"/api/videos/{inferred_id}/download",
            }

    videos = list(by_id.values())
    videos.sort(key=lambda item: str(item.get("downloaded_at") or ""), reverse=True)
    return videos


_ALLOWED_YT_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


def _validate_youtube_url(raw_url: str) -> str:
    """Validate that a quick-download URL uses HTTP(S) and points to YouTube."""
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("URL must start with http:// or https://")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_YT_HOSTS:
        raise ValueError("URL must be a valid youtube.com or youtu.be link")
    if not parsed.path or parsed.path == "/":
        raise ValueError("URL must point to a specific YouTube video")
    if parsed.path.rstrip("/") == "/watch":
        video_ids = [vid.strip() for vid in parse_qs(parsed.query).get("v", []) if vid.strip()]
        if not video_ids:
            raise ValueError("YouTube watch URL must include a 'v' video ID parameter")
    return cleaned


def _resolve_video_file(video_id: str, storage: LocalStorage) -> tuple[dict[str, Any], Path]:
    if not video_id or any(sep in video_id for sep in ("/", "\\", "..")):
        raise HTTPException(status_code=400, detail="Invalid video ID")
    download_root = storage.download_dir.resolve()
    for video in _list_videos(storage):
        if video.get("video_id") == video_id and video.get("file_exists"):
            candidate = download_root / video["relative_path"]
            if _is_within_dir(candidate, download_root) and candidate.is_file():
                return video, candidate.resolve()
    raise HTTPException(status_code=404, detail=f"Video file not found for ID '{video_id}'")


class _JobManager:
    """Thread-safe manual cycle runner ensuring only one job executes at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._mode: Optional[str] = None
        self._started_at: Optional[str] = None
        self._finished_at: Optional[str] = None
        self._last_summary: Optional[dict[str, Any]] = None
        self._last_error: Optional[str] = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "mode": self._mode,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "last_summary": self._last_summary,
                "last_error": self._last_error,
            }

    def start(self, *, dry_run: bool) -> dict[str, Any]:
        with self._lock:
            if self._running:
                raise RuntimeError("A download cycle is already running")
            self._running = True
            self._mode = "dry-run" if dry_run else "live"
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._finished_at = None
            self._last_error = None
            snapshot = {
                "running": self._running,
                "mode": self._mode,
                "started_at": self._started_at,
            }

        thread = threading.Thread(
            target=self._run_worker,
            args=(dry_run,),
            daemon=True,
            name="dashboard-cycle-runner",
        )
        thread.start()
        return snapshot

    def start_quick_download(self, *, url: str, max_resolution: int = 720) -> dict[str, Any]:
        with self._lock:
            if self._running:
                raise RuntimeError("A download job is already running")
            self._running = True
            self._mode = "quick-download"
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._finished_at = None
            self._last_error = None
            snapshot = {
                "running": self._running,
                "mode": self._mode,
                "started_at": self._started_at,
            }

        thread = threading.Thread(
            target=self._run_quick_worker,
            args=(url, max_resolution),
            daemon=True,
            name="dashboard-quick-download",
        )
        thread.start()
        return snapshot

    def _run_quick_worker(self, url: str, max_resolution: int) -> None:
        summary: Optional[dict[str, Any]] = None
        error_msg: Optional[str] = None
        try:
            storage = _get_storage()
            summary = download_single_url(url=url, storage=storage, max_resolution=max_resolution)
        except Exception as exc:
            error_msg = str(exc)
            logger.exception("Quick download failed: %s", exc)
        finally:
            with self._lock:
                self._running = False
                self._finished_at = datetime.now(timezone.utc).isoformat()
                if summary is not None:
                    self._last_summary = summary
                self._last_error = error_msg

    def _run_worker(self, dry_run: bool) -> None:
        summary: Optional[dict[str, Any]] = None
        error_msg: Optional[str] = None
        try:
            logger.info("UI triggered download cycle (dry_run=%s)", dry_run)
            client = FilterClient()
            storage = _get_storage()
            config = client.fetch_filters()
            summary = run_download_job(config=config, storage=storage, dry_run=dry_run)
            logger.info("UI triggered download cycle completed")
        except Exception as exc:
            error_msg = str(exc)
            logger.exception("UI triggered download cycle failed: %s", exc)
        finally:
            with self._lock:
                self._running = False
                self._finished_at = datetime.now(timezone.utc).isoformat()
                if summary is not None:
                    self._last_summary = summary
                self._last_error = error_msg


_jobs = _JobManager()


class RunRequest(BaseModel):
    dry_run: bool = False


class QuickDownloadRequest(BaseModel):
    url: str = Field(..., min_length=1)
    max_resolution: int = Field(default=720, ge=144, le=4320)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _ensure_file_logging()
    logger.info("Dashboard started (static dir: %s)", STATIC_DIR)
    yield


app = FastAPI(
    title="YouTube Auto Downloader Studio",
    version="0.1.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    """Serve the single-page web application."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=500, detail="Dashboard UI assets not found")
    return FileResponse(index_path)


@app.get("/api/status")
def get_status() -> dict[str, Any]:
    """Return aggregated service health, environment info, storage stats, and job status."""
    storage = _get_storage()
    videos = _list_videos(storage)
    existing_videos = [v for v in videos if v.get("file_exists")]
    total_bytes = sum(int(v.get("size_bytes") or 0) for v in existing_videos)
    archive_ids = _read_archive_ids(storage.archive_file)
    interval_raw = os.getenv("RUN_INTERVAL_MINUTES", "60").strip()
    try:
        interval_minutes = int(interval_raw)
    except ValueError:
        interval_minutes = 60

    return {
        "filter_service": _check_filter_service(),
        "ffmpeg": _check_ffmpeg(),
        "python_version": sys.version.split()[0],
        "interval_minutes": interval_minutes,
        "paths": {
            "download_dir": str(storage.download_dir),
            "archive_file": str(storage.archive_file),
            "metadata_log": str(storage.metadata_log),
            "log_file": str(LOG_FILE),
            "fallback_config": str(DEFAULT_FALLBACK_PATH),
        },
        "env_flags": {
            "cookies_configured": bool(os.getenv("YT_COOKIES_FILE", "").strip()),
            "proxy_configured": bool(os.getenv("YT_PROXY_URL", "").strip()),
        },
        "stats": {
            "video_count": len(existing_videos),
            "metadata_count": len(videos),
            "total_bytes": total_bytes,
            "archive_count": len(archive_ids),
        },
        "job": _jobs.status(),
    }


@app.get("/api/filters")
def api_get_filters() -> dict[str, Any]:
    """Fetch active filter rules from remote service with automatic local fallback."""
    service_url = _get_filter_service_url()
    source = "local_fallback"
    config: Optional[dict[str, Any]] = None

    if service_url:
        try:
            resp = requests.get(service_url, timeout=5)
            resp.raise_for_status()
            payload = resp.json()
            FilterConfig.model_validate(payload)
            config = payload
            source = "remote"
        except Exception as exc:
            logger.warning("Dashboard could not fetch remote filters (%s); using fallback", exc)

    if config is None:
        config = FilterClient(service_url="").fetch_filters()

    return {
        "config": config,
        "source": source,
        "service_url": service_url,
    }


@app.post("/api/filters")
def api_update_filters(payload: FilterConfig) -> dict[str, Any]:
    """Validate and update filter rules via the live filter service (or local JSON fallback)."""
    service_url = _get_filter_service_url()
    body = payload.model_dump(mode="json")

    if service_url:
        try:
            resp = requests.post(service_url, json=body, timeout=5)
            resp.raise_for_status()
            updated = resp.json()
            return {
                "config": updated,
                "target": "remote",
                "service_url": service_url,
            }
        except requests.RequestException as exc:
            logger.warning(
                "Filter service POST failed (%s); persisting directly to %s",
                exc,
                DEFAULT_FALLBACK_PATH,
            )

    _write_fallback_config(payload)
    return {
        "config": body,
        "target": "local_fallback",
        "service_url": service_url,
    }


@app.post("/api/run")
def api_run_cycle(request: RunRequest) -> dict[str, Any]:
    """Trigger a live download or dry-run cycle in the background."""
    _ensure_file_logging()
    try:
        started = _jobs.start(dry_run=request.dry_run)
        return {"status": "started", "job": started}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/quick-download")
def api_quick_download(request: QuickDownloadRequest) -> dict[str, Any]:
    """Download a single YouTube video URL immediately in the background."""
    _ensure_file_logging()
    try:
        cleaned_url = _validate_youtube_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        started = _jobs.start_quick_download(
            url=cleaned_url,
            max_resolution=request.max_resolution,
        )
        return {"status": "started", "job": started}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/videos")
def api_list_videos() -> dict[str, Any]:
    """Return downloaded videos enriched with disk metadata and preview URLs."""
    storage = _get_storage()
    videos = _list_videos(storage)
    return {"videos": videos}


@app.get("/api/videos/export")
def api_export_videos() -> JSONResponse:
    """Export library metadata as a downloadable JSON file."""
    storage = _get_storage()
    videos = _list_videos(storage)
    return JSONResponse(
        content={"exported_at": datetime.now(timezone.utc).isoformat(), "videos": videos},
        headers={"Content-Disposition": 'attachment; filename="yt-library-metadata.json"'},
    )


@app.get("/api/videos/{video_id}/stream")
def api_stream_video(video_id: str) -> FileResponse:
    """Stream a downloaded MP4 file with HTTP Range support for in-app playback."""
    storage = _get_storage()
    _video, path = _resolve_video_file(video_id, storage)
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/videos/{video_id}/download")
def api_download_video(video_id: str) -> FileResponse:
    """Serve a downloaded MP4 file as a browser download attachment."""
    storage = _get_storage()
    _video, path = _resolve_video_file(video_id, storage)
    return FileResponse(path, media_type="video/mp4", filename=path.name)


@app.delete("/api/videos/{video_id}")
def api_delete_video(
    video_id: str,
    remove_from_archive: bool = Query(default=False),
) -> dict[str, Any]:
    """Delete a downloaded MP4 from disk and optionally remove its ID from downloaded.txt."""
    storage = _get_storage()
    _video, path = _resolve_video_file(video_id, storage)
    path.unlink(missing_ok=True)
    logger.info("Deleted video file via UI: %s", path)

    archive_removed = False
    if remove_from_archive:
        archive_removed = storage.remove_archive_entry(video_id)
        if archive_removed:
            logger.info("Removed %s from archive %s", video_id, storage.archive_file)

    return {
        "deleted": True,
        "video_id": video_id,
        "removed_from_archive": archive_removed,
    }


@app.get("/api/logs")
def api_get_logs(
    tail: int = Query(default=250, ge=10, le=2000),
    level: str = Query(default="ALL"),
    q: str = Query(default=""),
) -> dict[str, Any]:
    """Read and filter recent structured lines from logs/service.log."""
    empty_counts = {"matched": 0, "filtered": 0, "recorded": 0, "error": 0}
    if not LOG_FILE.exists():
        return {"lines": [], "total_lines": 0, "counts": empty_counts}

    all_lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    level_filter = level.strip().upper()
    query = q.strip().lower()
    counts = dict(empty_counts)

    parsed_entries: list[dict[str, str]] = []
    for raw in all_lines[-tail:]:
        match = _LOG_LINE_RE.match(raw)
        if match:
            entry = {
                "timestamp": match.group("timestamp"),
                "level": match.group("level"),
                "logger": match.group("logger"),
                "message": match.group("message"),
                "raw": raw,
            }
        else:
            entry = {
                "timestamp": "",
                "level": "INFO",
                "logger": "",
                "message": raw,
                "raw": raw,
            }

        msg = entry["message"]
        if "MATCHED [" in msg:
            counts["matched"] += 1
        if "FILTERED OUT [" in msg:
            counts["filtered"] += 1
        if "RECORDED [" in msg:
            counts["recorded"] += 1
        if entry["level"].upper() == "ERROR":
            counts["error"] += 1

        if level_filter != "ALL" and entry["level"].upper() != level_filter:
            continue
        if query and query not in raw.lower():
            continue
        parsed_entries.append(entry)

    return {"lines": parsed_entries, "total_lines": len(all_lines), "counts": counts}


@app.post("/api/logs/clear")
def api_clear_logs() -> dict[str, Any]:
    """Clear logs/service.log cleanly."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text("", encoding="utf-8")
    return {"cleared": True}


@app.get("/api/archive")
def api_get_archive() -> dict[str, Any]:
    """Return deduplicated video IDs recorded in data/downloaded.txt."""
    storage = _get_storage()
    entries = _read_archive_ids(storage.archive_file)
    return {"entries": entries, "count": len(entries)}


@app.delete("/api/archive/{video_id}")
def api_remove_archive_entry(video_id: str) -> dict[str, Any]:
    """Remove a single video ID from data/downloaded.txt so it can be re-downloaded."""
    if not video_id or any(sep in video_id for sep in ("/", "\\", "..")):
        raise HTTPException(status_code=400, detail="Invalid video ID")
    storage = _get_storage()
    removed = storage.remove_archive_entry(video_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Video ID '{video_id}' not found in archive")
    logger.info("Removed %s from archive via UI", video_id)
    return {"removed": True, "video_id": video_id}


def main(argv: Optional[list[str]] = None) -> int:
    """Launch the dashboard web server."""
    parser = argparse.ArgumentParser(description="YT Auto Downloader Studio web UI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open the UI in the default browser")
    args = parser.parse_args(argv)

    if args.open:
        url = f"http://{args.host}:{args.port}"
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
