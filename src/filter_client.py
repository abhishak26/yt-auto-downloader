"""HTTP client for fetching filter rules with local JSON fallback."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FALLBACK_PATH = PROJECT_ROOT / "config" / "filters.json"
DEFAULT_TIMEOUT_SEC = 10


class FilterClient:
    """Fetches filter rules from a remote HTTP endpoint with local JSON fallback."""

    def __init__(
        self,
        service_url: Optional[str] = None,
        fallback_path: Optional[Path | str] = None,
        timeout: int = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        if service_url is None:
            raw_url = os.getenv("FILTER_SERVICE_URL", "")
        else:
            raw_url = service_url
        self.service_url = raw_url.strip()
        self.fallback_path = Path(fallback_path) if fallback_path else DEFAULT_FALLBACK_PATH
        self.timeout = timeout

    def fetch_filters(self) -> dict[str, Any]:
        """Fetch active filter configuration, falling back to local JSON on failure."""
        if not self.service_url:
            logger.warning(
                "FILTER_SERVICE_URL is unset or empty; falling back to local config: %s",
                self.fallback_path,
            )
            return self._load_fallback()

        try:
            response = requests.get(self.service_url, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
            self._validate_payload(payload)
            logger.info("Fetched filter configuration from %s", self.service_url)
            return payload
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning(
                "Failed to fetch filters from %s (%s); falling back to local config: %s",
                self.service_url,
                exc,
                self.fallback_path,
            )
            return self._load_fallback()

    def _load_fallback(self) -> dict[str, Any]:
        if not self.fallback_path.exists():
            raise FileNotFoundError(f"Fallback filter config not found: {self.fallback_path}")
        raw_text = self.fallback_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        self._validate_payload(payload)
        return payload

    @staticmethod
    def _validate_payload(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ValueError("Filter payload must be a JSON object")
        if not isinstance(payload.get("sources"), list):
            raise ValueError("Filter payload must contain a 'sources' list")
        if not isinstance(payload.get("filters"), dict):
            raise ValueError("Filter payload must contain a 'filters' object")
