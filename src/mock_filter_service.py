"""Lightweight FastAPI mock filter service backed by config/filters.json."""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Literal, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "filters.json"


class SourceConfig(BaseModel):
    """Defines a single YouTube discovery source."""

    type: Literal["search", "channel", "playlist"]
    value: str = Field(..., min_length=1, description="Search query or channel/playlist URL")
    max_results: int = Field(default=3, ge=1, le=50)

    @field_validator("value")
    @classmethod
    def strip_non_empty_value(cls, raw_value: str) -> str:
        """Trim surrounding whitespace and reject blank source values."""
        cleaned = raw_value.strip()
        if not cleaned:
            raise ValueError("Source value cannot be empty or whitespace")
        return cleaned


class FilterRules(BaseModel):
    """Filtering and format constraints applied to discovered videos."""

    min_duration_sec: Optional[int] = Field(default=None, ge=0)
    max_duration_sec: Optional[int] = Field(default=None, ge=0)
    min_views: Optional[int] = Field(default=None, ge=0)
    uploaded_within_days: Optional[int] = Field(default=None, ge=1)
    exclude_live: bool = True
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    max_resolution: int = Field(default=720, ge=144, le=4320)

    @model_validator(mode="after")
    def validate_duration_bounds(self) -> "FilterRules":
        if (
            self.min_duration_sec is not None
            and self.max_duration_sec is not None
            and self.max_duration_sec < self.min_duration_sec
        ):
            raise ValueError("max_duration_sec must be greater than or equal to min_duration_sec")
        return self


class FilterConfig(BaseModel):
    """Top-level filter configuration payload served by GET/POST /filters."""

    sources: list[SourceConfig] = Field(default_factory=list)
    filters: FilterRules = Field(default_factory=FilterRules)


class _FilterStore:
    """Thread-safe in-memory filter store with atomic UTF-8 JSON persistence."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self._lock = threading.Lock()
        self._active: Optional[FilterConfig] = None

    def load(self) -> FilterConfig:
        with self._lock:
            self._active = self._read_from_disk()
            return self._active

    def get(self) -> FilterConfig:
        with self._lock:
            if self._active is None:
                self._active = self._read_from_disk()
            return self._active

    def update(self, new_config: FilterConfig) -> FilterConfig:
        with self._lock:
            self._write_to_disk(new_config)
            self._active = new_config
            return self._active

    def _read_from_disk(self) -> FilterConfig:
        if not self.config_path.exists():
            raise FileNotFoundError(f"Filter config file not found: {self.config_path}")
        raw_text = self.config_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        return FilterConfig.model_validate(data)

    def _write_to_disk(self, config: FilterConfig) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        tmp_path = self.config_path.with_suffix(f"{self.config_path.suffix}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(self.config_path)


def _resolve_config_path() -> Path:
    override = os.getenv("FILTERS_CONFIG_PATH", "").strip()
    return Path(override) if override else DEFAULT_CONFIG_PATH


_store = _FilterStore(_resolve_config_path())


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Load filter rules from disk when the service starts."""
    try:
        loaded = _store.load()
        logger.info(
            "Loaded %d source(s) from %s",
            len(loaded.sources),
            _store.config_path,
        )
    except Exception as exc:
        logger.error("Failed to load filter config from %s: %s", _store.config_path, exc)
    yield


app = FastAPI(
    title="YouTube Auto Downloader - Mock Filter Service",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
def health_check() -> dict[str, str]:
    """Liveness check endpoint."""
    return {"status": "ok"}


@app.get("/filters")
def get_filters() -> dict[str, Any]:
    """Return the active filter configuration JSON."""
    try:
        return _store.get().model_dump(mode="json")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Unable to read filter config: {exc}") from exc


@app.post("/filters")
def update_filters(payload: FilterConfig) -> dict[str, Any]:
    """Validate, activate in memory, and persist updated filter rules to disk."""
    try:
        updated = _store.update(payload)
        logger.info(
            "Updated filter config (%d source(s)) and persisted to %s",
            len(updated.sources),
            _store.config_path,
        )
        return updated.model_dump(mode="json")
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to persist filter config to disk: {exc}",
        ) from exc
