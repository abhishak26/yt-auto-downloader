"""Hourly APScheduler worker and CLI entry point for yt-auto-downloader."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from apscheduler.schedulers.blocking import BlockingScheduler
from dotenv import load_dotenv

from src.downloader import run_download_job
from src.filter_client import FilterClient
from src.storage import LocalStorage

LOG_FILE = Path("logs") / "service.log"
DEFAULT_INTERVAL_MINUTES = 60

logger = logging.getLogger(__name__)


def configure_logging(log_file: Path = LOG_FILE) -> None:
    """Configure UTF-8 logging to both logs/service.log and stdout."""
    log_file.parent.mkdir(parents=True, exist_ok=True)

    # Prevent UnicodeEncodeError on Windows consoles when logging non-ASCII video titles.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)


def _build_storage_from_env() -> LocalStorage:
    return LocalStorage(
        download_dir=os.getenv("DOWNLOAD_DIR", "downloads"),
        archive_file=os.getenv("ARCHIVE_FILE", "data/downloaded.txt"),
        metadata_log=os.getenv("METADATA_LOG", "data/metadata.jsonl"),
    )


def execute_cycle(dry_run: bool = False) -> dict[str, Any]:
    """Fetch current filter rules and execute a single download/simulation cycle."""
    logger.info("Starting download cycle (dry_run=%s)", dry_run)
    filter_client = FilterClient()
    storage = _build_storage_from_env()

    try:
        config = filter_client.fetch_filters()
        result = run_download_job(config=config, storage=storage, dry_run=dry_run)
        logger.info("Completed download cycle successfully")
        return result
    except Exception:
        logger.exception("Download cycle failed")
        raise


def _safe_scheduled_cycle(dry_run: bool = False) -> None:
    """Wrapper ensuring transient cycle errors do not terminate the scheduler."""
    try:
        execute_cycle(dry_run=dry_run)
    except Exception:
        logger.error("Scheduled cycle encountered an error; will retry on the next interval")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse command-line flags for the worker."""
    parser = argparse.ArgumentParser(
        description="Automated hourly YouTube video downloader worker.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute a single cycle and exit.",
    )
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=None,
        help="Override RUN_INTERVAL_MINUTES for scheduled execution.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch filters and simulate matching without downloading media files.",
    )
    return parser.parse_args(argv)


def _resolve_interval_minutes(cli_override: Optional[int]) -> int:
    if cli_override is not None:
        if cli_override <= 0:
            raise ValueError("--interval-minutes must be a positive integer")
        return cli_override

    raw_env = os.getenv("RUN_INTERVAL_MINUTES", str(DEFAULT_INTERVAL_MINUTES)).strip()
    try:
        value = int(raw_env)
    except ValueError as exc:
        raise ValueError(f"Invalid RUN_INTERVAL_MINUTES value: {raw_env!r}") from exc
    if value <= 0:
        raise ValueError("RUN_INTERVAL_MINUTES must be a positive integer")
    return value


def main(argv: Optional[list[str]] = None) -> int:
    """Application entry point."""
    load_dotenv()
    configure_logging()
    args = parse_args(argv)

    try:
        interval_minutes = _resolve_interval_minutes(args.interval_minutes)
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.once:
        try:
            execute_cycle(dry_run=args.dry_run)
            return 0
        except (KeyboardInterrupt, SystemExit):
            logger.info("Interrupted during single cycle execution; exiting cleanly")
            return 0
        except Exception:
            return 1

    scheduler = BlockingScheduler()
    scheduler.add_job(
        _safe_scheduled_cycle,
        trigger="interval",
        minutes=interval_minutes,
        kwargs={"dry_run": args.dry_run},
        id="yt_auto_downloader_cycle",
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    logger.info(
        "Starting hourly scheduler (interval=%d min, dry_run=%s, max_instances=1, coalesce=True)",
        interval_minutes,
        args.dry_run,
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown signal received; stopping scheduler cleanly")
        if scheduler.running:
            scheduler.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
