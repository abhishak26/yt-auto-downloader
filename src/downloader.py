"""yt-dlp wrapper with match_filter rules, anti-bot throttling, and metadata hooks."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import yt_dlp

from src.storage import StorageBackend

logger = logging.getLogger(__name__)

_LIVE_STATUSES = {"is_live", "is_upcoming"}
_METADATA_POSTPROCESSORS = {"Merger", "MoveFiles", "VideoConvertor"}


class _YtdlpLogger:
    """Adapter routing yt-dlp internal messages to standard Python logging."""

    def __init__(self, target_logger: logging.Logger) -> None:
        self._logger = target_logger

    def debug(self, msg: str) -> None:
        # yt-dlp emits verbose download/extraction details via debug()
        if msg.startswith("[debug]"):
            self._logger.debug(msg)
        else:
            self._logger.debug(msg)

    def info(self, msg: str) -> None:
        self._logger.info(msg)

    def warning(self, msg: str) -> None:
        self._logger.warning(msg)

    def error(self, msg: str) -> None:
        self._logger.error(msg)


def _normalize_keywords(raw_keywords: Any) -> list[str]:
    if not raw_keywords:
        return []
    return [str(kw).strip().lower() for kw in raw_keywords if str(kw).strip()]


def build_match_filter(
    rules: dict[str, Any],
    *,
    now_utc: Optional[datetime] = None,
    logger_instance: Optional[logging.Logger] = None,
    matched_tracker: Optional[dict[str, dict[str, Any]]] = None,
    filtered_tracker: Optional[dict[str, dict[str, Any]]] = None,
) -> Callable[..., Optional[str]]:
    """Build a yt-dlp match_filter callback enforcing the supplied filter rules.

    Returns a reason string to skip a video, or None when the video matches.
    """
    log = logger_instance or logger
    exclude_live = bool(rules.get("exclude_live", True))
    include_keywords = _normalize_keywords(rules.get("include_keywords"))
    exclude_keywords = _normalize_keywords(rules.get("exclude_keywords"))
    min_duration = rules.get("min_duration_sec")
    max_duration = rules.get("max_duration_sec")
    min_views = rules.get("min_views")
    uploaded_within_days = rules.get("uploaded_within_days")

    def _reject(video_id: str, title: str, reason: str) -> str:
        if filtered_tracker is not None and video_id not in filtered_tracker:
            filtered_tracker[video_id] = {"id": video_id, "title": title, "reason": reason}
            log.info("FILTERED OUT [%s] %s — %s", video_id, title, reason)
        return reason

    def match_filter(info_dict: dict[str, Any], *, incomplete: bool = False) -> Optional[str]:
        video_id = str(info_dict.get("id") or "unknown")
        raw_title = info_dict.get("title")
        title = str(raw_title) if raw_title is not None else "<untitled>"
        title_lower = str(raw_title).lower() if raw_title is not None else ""

        # Allow container entries (playlists/channels/search results) to expand.
        if incomplete and info_dict.get("_type") in {"playlist", "multi_video"}:
            return None

        # 1. Exclude live and upcoming streams.
        if exclude_live:
            is_live = bool(info_dict.get("is_live"))
            live_status = info_dict.get("live_status")
            if is_live or live_status in _LIVE_STATUSES:
                return _reject(video_id, title, "Live or upcoming stream excluded")

        # 2. Exclude keywords check (case-insensitive substring match).
        if exclude_keywords and raw_title is not None:
            for kw in exclude_keywords:
                if kw in title_lower:
                    return _reject(video_id, title, f"Title contains excluded keyword '{kw}'")

        # 3. Include keywords check (at least one keyword must appear).
        if include_keywords:
            if raw_title is None and incomplete:
                pass
            elif not any(kw in title_lower for kw in include_keywords):
                return _reject(
                    video_id,
                    title,
                    f"Title does not match any required keyword ({', '.join(include_keywords)})",
                )

        # 4. Duration bounds (safe with missing duration on incomplete metadata passes).
        duration = info_dict.get("duration")
        if duration is not None:
            if min_duration is not None and duration < min_duration:
                return _reject(
                    video_id,
                    title,
                    f"Duration {duration}s is below minimum {min_duration}s",
                )
            if max_duration is not None and duration > max_duration:
                return _reject(
                    video_id,
                    title,
                    f"Duration {duration}s exceeds maximum {max_duration}s",
                )
        elif not incomplete and (min_duration is not None or max_duration is not None):
            log.debug("Duration unavailable for [%s] %s; skipping duration check", video_id, title)

        # 5. Minimum views check (safe with missing view_count on incomplete passes).
        if min_views is not None:
            view_count = info_dict.get("view_count")
            if view_count is not None:
                if view_count < min_views:
                    return _reject(
                        video_id,
                        title,
                        f"View count {view_count} is below minimum {min_views}",
                    )
            elif not incomplete:
                log.debug(
                    "View count unavailable for [%s] %s; skipping view_count check",
                    video_id,
                    title,
                )

        # 6. Upload recency cutoff in UTC (YYYYMMDD).
        if uploaded_within_days is not None:
            upload_date_raw = info_dict.get("upload_date")
            if upload_date_raw:
                try:
                    upload_dt = datetime.strptime(str(upload_date_raw), "%Y%m%d").date()
                except ValueError:
                    log.debug(
                        "Invalid upload_date '%s' for [%s] %s; skipping date cutoff check",
                        upload_date_raw,
                        video_id,
                        title,
                    )
                else:
                    ref_now = now_utc or datetime.now(timezone.utc)
                    cutoff_date = ref_now.astimezone(timezone.utc).date() - timedelta(
                        days=int(uploaded_within_days)
                    )
                    if upload_dt < cutoff_date:
                        return _reject(
                            video_id,
                            title,
                            (
                                f"Upload date {upload_date_raw} is older than "
                                f"{uploaded_within_days} days (cutoff {cutoff_date:%Y%m%d})"
                            ),
                        )
            elif not incomplete:
                log.debug(
                    "Upload date unavailable for [%s] %s; skipping date cutoff check",
                    video_id,
                    title,
                )

        if not incomplete and matched_tracker is not None and video_id not in matched_tracker:
            matched_tracker[video_id] = {
                "id": video_id,
                "title": title,
                "duration": duration,
                "view_count": info_dict.get("view_count"),
                "upload_date": info_dict.get("upload_date"),
            }
            log.info(
                "MATCHED [%s] %s (duration=%ss, views=%s, uploaded=%s)",
                video_id,
                title,
                duration if duration is not None else "?",
                info_dict.get("view_count") if info_dict.get("view_count") is not None else "?",
                info_dict.get("upload_date") or "?",
            )

        return None

    return match_filter


def _build_source_target(source: dict[str, Any]) -> Optional[tuple[str, str, int]]:
    """Convert a source config object into (source_type, yt_dlp_target, max_results)."""
    source_type = str(source.get("type", "")).strip().lower()
    value = str(source.get("value", "")).strip()
    max_results = int(source.get("max_results", 3))

    if not value:
        logger.warning("Skipping source with empty value: %s", source)
        return None
    if max_results < 1:
        logger.warning("Skipping source with invalid max_results (%s): %s", max_results, source)
        return None

    if source_type == "search":
        # Note: yt-dlp removed the `ytsearchdate` extractor after YouTube deprecated
        # "Sort by Upload Date" in search. Use `ytsearch` and enforce recency locally
        # via `uploaded_within_days` in `build_match_filter`.
        return source_type, f"ytsearch{max_results}:{value}", max_results
    if source_type in {"channel", "playlist"}:
        return source_type, value, max_results

    logger.warning("Unsupported source type '%s'; skipping source %s", source_type, value)
    return None


def _build_format_selector(max_resolution: int) -> str:
    return (
        f"bestvideo[height<={max_resolution}][ext=mp4]+bestaudio[ext=m4a]/"
        f"best[height<={max_resolution}][ext=mp4]/best"
    )


def _normalize_recorded_path(raw_path: str) -> str:
    """Normalize paths to POSIX separators for cross-platform metadata consistency."""
    if not raw_path:
        return ""
    candidate = Path(raw_path)
    try:
        return candidate.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return raw_path.replace("\\", "/")


def _extract_record_fields(
    info: dict[str, Any],
    matched_source: str,
    fallback_path: str = "",
) -> dict[str, Any]:
    raw_file_path = str(info.get("filepath") or info.get("_filename") or fallback_path or "")
    channel = str(info.get("channel") or info.get("uploader") or "")
    return {
        "video_id": str(info.get("id") or ""),
        "title": str(info.get("title") or ""),
        "channel": channel,
        "duration_sec": info.get("duration"),
        "view_count": info.get("view_count"),
        "upload_date": info.get("upload_date"),
        "file_path": _normalize_recorded_path(raw_file_path),
        "matched_source": matched_source,
    }


def _create_ydl_options(
    *,
    rules: dict[str, Any],
    storage: StorageBackend,
    max_results: int,
    source_type: str,
    match_filter: Callable[..., Optional[str]],
    postprocessor_hook: Callable[[dict[str, Any]], None],
    progress_hook: Callable[[dict[str, Any]], None],
    dry_run: bool,
) -> dict[str, Any]:
    max_resolution = int(rules.get("max_resolution") or 720)

    ydl_opts: dict[str, Any] = {
        "format": _build_format_selector(max_resolution),
        "merge_output_format": "mp4",
        "match_filter": match_filter,
        "sleep_interval": 2,
        "max_sleep_interval": 5,
        "ignoreerrors": True,
        "no_color": True,
        "quiet": True,
        "no_warnings": False,
        "logger": _YtdlpLogger(logger),
        "postprocessor_hooks": [postprocessor_hook],
        "progress_hooks": [progress_hook],
    }

    if source_type in {"channel", "playlist"}:
        ydl_opts["playlistend"] = max_results

    if dry_run:
        ydl_opts["simulate"] = True
        ydl_opts["skip_download"] = True
    else:
        storage.ensure_directories()
        ydl_opts["outtmpl"] = storage.get_output_template()
        ydl_opts["download_archive"] = str(storage.get_archive_path())

    cookies_file = os.getenv("YT_COOKIES_FILE", "").strip()
    if cookies_file:
        if Path(cookies_file).is_file():
            ydl_opts["cookiefile"] = cookies_file
        else:
            logger.warning("YT_COOKIES_FILE does not exist (%s); continuing unauthenticated", cookies_file)

    proxy_url = os.getenv("YT_PROXY_URL", "").strip()
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    return ydl_opts


def run_download_job(
    config: dict[str, Any],
    storage: StorageBackend,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute one discovery + filter + download cycle for all configured sources."""
    sources = config.get("sources") or []
    rules = config.get("filters") or {}

    matched_tracker: dict[str, dict[str, Any]] = {}
    filtered_tracker: dict[str, dict[str, Any]] = {}
    recorded_ids: set[str] = set()
    sources_processed = 0

    for source in sources:
        resolved = _build_source_target(source)
        if resolved is None:
            continue

        source_type, target, max_results = resolved
        source_label = f"{source_type}:{source.get('value', '')}"
        sources_processed += 1
        logger.info("Processing source %s (target=%s, dry_run=%s)", source_label, target, dry_run)

        # Fallback store for downloads that complete without emitting Merger/MoveFiles.
        progress_candidates: dict[str, dict[str, Any]] = {}

        def _make_postprocessor_hook(label: str) -> Callable[[dict[str, Any]], None]:
            def postprocessor_hook(data: dict[str, Any]) -> None:
                if dry_run or data.get("status") != "finished":
                    return
                pp_name = data.get("postprocessor")
                if pp_name not in _METADATA_POSTPROCESSORS:
                    return
                info = data.get("info_dict") or {}
                video_id = str(info.get("id") or "")
                if not video_id or video_id in recorded_ids:
                    return
                fields = _extract_record_fields(info, matched_source=label)
                storage.record_metadata(**fields)
                recorded_ids.add(video_id)
                logger.info(
                    "RECORDED [%s] %s -> %s",
                    video_id,
                    fields["title"],
                    fields["file_path"],
                )

            return postprocessor_hook

        def _make_progress_hook(label: str) -> Callable[[dict[str, Any]], None]:
            def progress_hook(data: dict[str, Any]) -> None:
                if dry_run or data.get("status") != "finished":
                    return
                info = data.get("info_dict") or {}
                video_id = str(info.get("id") or "")
                if not video_id or video_id in recorded_ids:
                    return
                # Only keep full single-file entries as a fallback (skip split stream parts).
                if info.get("vcodec") != "none" and info.get("acodec") != "none":
                    progress_candidates[video_id] = _extract_record_fields(
                        info,
                        matched_source=label,
                        fallback_path=str(data.get("filename") or ""),
                    )

            return progress_hook

        match_filter = build_match_filter(
            rules,
            logger_instance=logger,
            matched_tracker=matched_tracker,
            filtered_tracker=filtered_tracker,
        )

        ydl_opts = _create_ydl_options(
            rules=rules,
            storage=storage,
            max_results=max_results,
            source_type=source_type,
            match_filter=match_filter,
            postprocessor_hook=_make_postprocessor_hook(source_label),
            progress_hook=_make_progress_hook(source_label),
            dry_run=dry_run,
        )

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([target])
        except Exception as exc:
            logger.error("Error while processing source %s: %s", source_label, exc)
        finally:
            if not dry_run:
                for video_id, fields in progress_candidates.items():
                    if video_id not in recorded_ids:
                        storage.record_metadata(**fields)
                        recorded_ids.add(video_id)
                        logger.info(
                            "RECORDED [%s] %s -> %s",
                            video_id,
                            fields["title"],
                            fields["file_path"],
                        )

    summary = {
        "sources_processed": sources_processed,
        "matched_count": len(matched_tracker),
        "filtered_count": len(filtered_tracker),
        "downloaded_count": len(recorded_ids),
        "dry_run": dry_run,
        "matched": list(matched_tracker.values()),
        "filtered": list(filtered_tracker.values()),
    }
    logger.info(
        "Cycle summary: sources=%d, matched=%d, filtered_out=%d, downloaded=%d, dry_run=%s",
        summary["sources_processed"],
        summary["matched_count"],
        summary["filtered_count"],
        summary["downloaded_count"],
        dry_run,
    )
    return summary


def download_single_url(
    url: str,
    storage: StorageBackend,
    *,
    max_resolution: int = 720,
) -> dict[str, Any]:
    """Download a single video URL directly without applying discovery filter rules."""
    cleaned_url = url.strip()
    if not cleaned_url:
        raise ValueError("Video URL cannot be empty")

    recorded_ids: set[str] = set()
    progress_candidates: dict[str, dict[str, Any]] = {}
    source_label = f"manual:{cleaned_url}"

    def postprocessor_hook(data: dict[str, Any]) -> None:
        if data.get("status") != "finished":
            return
        if data.get("postprocessor") not in _METADATA_POSTPROCESSORS:
            return
        info = data.get("info_dict") or {}
        video_id = str(info.get("id") or "")
        if not video_id or video_id in recorded_ids:
            return
        fields = _extract_record_fields(info, matched_source=source_label)
        storage.record_metadata(**fields)
        recorded_ids.add(video_id)
        logger.info("RECORDED [%s] %s -> %s", video_id, fields["title"], fields["file_path"])

    def progress_hook(data: dict[str, Any]) -> None:
        if data.get("status") != "finished":
            return
        info = data.get("info_dict") or {}
        video_id = str(info.get("id") or "")
        if not video_id or video_id in recorded_ids:
            return
        if info.get("vcodec") != "none" and info.get("acodec") != "none":
            progress_candidates[video_id] = _extract_record_fields(
                info,
                matched_source=source_label,
                fallback_path=str(data.get("filename") or ""),
            )

    ydl_opts = _create_ydl_options(
        rules={"max_resolution": max_resolution},
        storage=storage,
        max_results=1,
        source_type="manual",
        match_filter=lambda _info, *, incomplete=False: None,
        postprocessor_hook=postprocessor_hook,
        progress_hook=progress_hook,
        dry_run=False,
    )
    ydl_opts["noplaylist"] = True

    logger.info("Starting quick download: %s (max_res=%dp)", cleaned_url, max_resolution)
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([cleaned_url])
    finally:
        for video_id, fields in progress_candidates.items():
            if video_id not in recorded_ids:
                storage.record_metadata(**fields)
                recorded_ids.add(video_id)
                logger.info("RECORDED [%s] %s -> %s", video_id, fields["title"], fields["file_path"])

    summary = {
        "sources_processed": 1,
        "matched_count": len(recorded_ids),
        "filtered_count": 0,
        "downloaded_count": len(recorded_ids),
        "dry_run": False,
        "matched": [{"id": vid} for vid in sorted(recorded_ids)],
        "filtered": [],
    }
    logger.info("Quick download summary: downloaded=%d (%s)", summary["downloaded_count"], cleaned_url)
    return summary
