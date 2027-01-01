# yt-auto-downloader

A local-first, open-source Proof of Concept (PoC) that runs every hour, fetches filtering rules from an HTTP service (with automatic local JSON fallback), and downloads matching YouTube videos using `yt-dlp` and FFmpeg.

## Screenshots

![YT Auto Studio — Overview (Dark Mode)](docs/screenshots/overview-dark.png)

| Library | Sources & Filters |
| :---: | :---: |
| ![Library](docs/screenshots/library-dark.png) | ![Sources & Filters](docs/screenshots/filters-dark.png) |

| Live Logs | Quick Download Modal |
| :---: | :---: |
| ![Live Logs](docs/screenshots/logs-dark.png) | ![Quick Download Modal](docs/screenshots/quick-download-modal.png) |

<details>
<summary><strong>Overview (Light Mode)</strong></summary>

![YT Auto Studio — Overview (Light Mode)](docs/screenshots/overview-light.png)

</details>

## Architecture

```text
┌───────────────────────────┐        GET /filters         ┌───────────────────────────┐
│   mock_filter_service.py  │ ◄────────────────────────── │        service.py         │
│   (FastAPI + Pydantic)    │                             │   (APScheduler Worker)    │
│   Backed by filters.json  │ ──── Fallback on error ───► │   Hourly / --once / CLI   │
└───────────────────────────┘     config/filters.json     └─────────────┬─────────────┘
                                                                        │
                                                                        ▼
                                                          ┌───────────────────────────┐
                                                          │       downloader.py       │
                                                          │  yt-dlp + match_filter +  │
                                                          │   throttling + post-hook  │
                                                          └─────────────┬─────────────┘
                                                                        │
                                                                        ▼
                                                          ┌───────────────────────────┐
                                                          │        storage.py         │
                                                          │   LocalStorage Backend    │
                                                          │  downloads/YYYY-MM-DD/    │
                                                          │  data/downloaded.txt      │
                                                          │  data/metadata.jsonl      │
                                                          └───────────────────────────┘
```

- **No paid APIs or YouTube Data API keys required.**
- **Cross-platform Python 3.10+**: uses `pathlib` and explicit UTF-8 encoding throughout.
- **Deduplication**: `data/downloaded.txt` ensures already-downloaded video IDs are skipped on subsequent hourly runs.
- **Metadata Audit Log**: `data/metadata.jsonl` appends one JSON object per downloaded video containing `video_id`, `title`, `channel`, `duration_sec`, `view_count`, `upload_date`, `file_path`, `matched_source`, and `downloaded_at` (ISO-8601 UTC).
- **Search note (`yt-dlp` compatibility)**: current `yt-dlp` releases removed the legacy `ytsearchdate` scheme because YouTube deprecated upload-date search sorting. `"search"` sources therefore use `ytsearch{max_results}:{value}`, and recency is enforced locally by `uploaded_within_days` inside `build_match_filter`.

## Repository Layout

```text
yt-auto-downloader/
├── config/
│   └── filters.json              # Default filter payload & local fallback config
├── data/
│   └── .gitkeep                  # Runtime downloaded.txt and metadata.jsonl
├── docs/
│   └── screenshots/              # README UI screenshots
├── downloads/
│   └── .gitkeep                  # Downloaded videos grouped by YYYY-MM-DD
├── logs/
│   └── .gitkeep                  # Runtime service.log
├── src/
│   ├── __init__.py
│   ├── mock_filter_service.py    # FastAPI REST mock filter service
│   ├── filter_client.py          # Fetches rules from service URL with JSON fallback
│   ├── storage.py                # StorageBackend interface + LocalStorage
│   ├── downloader.py             # yt-dlp wrapper, match_filter, anti-bot hooks, metadata logging
│   ├── service.py                # Hourly APScheduler worker & CLI entry point
│   ├── dashboard.py              # Local web application UI & management API (port 8080)
│   └── static/                   # Embedded dark-mode SPA (index.html, styles.css, app.js)
├── tests/
│   ├── test_filters.py           # Unit tests for match_filter, FilterClient, and LocalStorage
│   ├── test_dashboard.py         # Unit tests for dashboard path safety, videos, and job locking
│   └── test_service_and_models.py # Unit tests for models, CLI config, downloader helpers, and API handlers
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```

## Prerequisites

- **Python 3.10+**
- **FFmpeg** on `PATH` (required by `yt-dlp` to merge separate high-resolution MP4 video + M4A audio streams into a single `.mp4`)
  - **Windows**: `winget install Gyan.FFmpeg` (or `choco install ffmpeg`)
  - **macOS**: `brew install ffmpeg`
  - **Debian/Ubuntu**: `sudo apt-get update && sudo apt-get install -y ffmpeg`
- *(Optional)* **Docker & Docker Compose** for containerized deployment (FFmpeg is pre-installed inside the image)

## Local Setup

### Windows (PowerShell)

```powershell
cd yt-auto-downloader
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

### Linux / macOS

```bash
cd yt-auto-downloader
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Running the Services

### 1. Start the Mock Filter Service

In Terminal 1:

```bash
uvicorn src.mock_filter_service:app --host 127.0.0.1 --port 8000
```

Verify endpoints:

- `GET http://localhost:8000/health` → `{"status": "ok"}`
- `GET http://localhost:8000/filters` → returns active filter configuration JSON

### 2. Run the Downloader Worker

In Terminal 2 (with `.venv` activated):

- **Dry-run (fetch filters & simulate matching without downloading or writing metadata):**

  ```bash
  python -m src.service --once --dry-run
  ```

- **Single live download cycle (great for testing, cron, or Windows Task Scheduler):**

  ```bash
  python -m src.service --once
  ```

- **Continuous hourly service (runs immediately on startup, then every `RUN_INTERVAL_MINUTES`):**

  ```bash
  python -m src.service
  ```

- **Override polling interval via CLI:**

  ```bash
  python -m src.service --interval-minutes 30
  ```

Logs are written simultaneously to `stdout` and `logs/service.log`.

### 3. Launch the Application UI (Optional)

In Terminal 3 (with `.venv` activated):

```bash
python -m src.dashboard --open
```

Opens **YT Auto Studio** at `http://127.0.0.1:8080` with:
- **Overview**: KPI metrics, filter service/FFmpeg health, last cycle stats, recent downloads, and recent activity.
- **Quick Download (`+ URL`)**: Paste any single YouTube video URL to download it immediately at your chosen resolution without modifying filter rules.
- **Library**: Searchable/sortable video grid with in-app MP4 streaming player, metadata JSON export, download button, and two-step delete confirmation (with optional archive removal).
- **Sources & Filters**: Visual source manager, one-click filter presets (*Tutorials*, *Short Clips*, *1080p Quality*, *Last 7 Days*), live client-side validation, keyword chip editors, synced Raw JSON editor, and unsaved-changes guard (`POST /filters`).
- **Live Logs**: Color-coded, auto-refreshing viewer over `logs/service.log` with Matched/Filtered/Recorded/Errors counters, level and text filtering, Copy, and two-step Clear.
- **Settings & System**: Runtime diagnostics, paths, env flags, and searchable deduplication archive with one-click ID removal.
- **Theme & Shortcuts**: Dark/Light mode toggle in the sidebar, `Ctrl+S` to save filters, `/` to focus search, and `Esc` to close modals.

One-click **Dry-Run** and **Run Now** buttons trigger background cycles guarded against overlapping runs.

## Live Rule Updates (`POST /filters`)

Rules can be updated at runtime without restarting either process. `POST /filters` validates the payload with Pydantic, updates in-memory state, and atomically persists changes to `config/filters.json`.

### Linux / macOS (`curl`)

```bash
curl -X POST http://localhost:8000/filters \
  -H "Content-Type: application/json" \
  -d '{
    "sources": [
      { "type": "search", "value": "fastapi tutorial", "max_results": 3 },
      { "type": "playlist", "value": "https://www.youtube.com/playlist?list=PL...", "max_results": 5 }
    ],
    "filters": {
      "min_duration_sec": 120,
      "max_duration_sec": 1200,
      "min_views": 5000,
      "uploaded_within_days": 14,
      "exclude_live": true,
      "include_keywords": ["fastapi"],
      "exclude_keywords": ["#shorts", "trailer"],
      "max_resolution": 720
    }
  }'
```

### Windows (PowerShell)

```powershell
$body = @{
  sources = @(
    @{ type = "search"; value = "fastapi tutorial"; max_results = 3 }
  )
  filters = @{
    min_duration_sec = 120
    max_duration_sec = 1200
    min_views = 5000
    uploaded_within_days = 14
    exclude_live = $true
    include_keywords = @("fastapi")
    exclude_keywords = @("#shorts", "trailer")
    max_resolution = 720
  }
} | ConvertTo-Json -Depth 4

Invoke-RestMethod -Uri http://localhost:8000/filters -Method Post -ContentType "application/json" -Body $body
```

## Docker Compose

Build and start both the filter API and the hourly downloader worker with FFmpeg pre-installed:

```bash
docker compose up --build -d
docker compose logs -f
```

Stop both services:

```bash
docker compose down
```

Host bind mounts persist configuration, downloads, archive/metadata files, and logs:

- `./config` → `/app/config`
- `./downloads` → `/app/downloads`
- `./data` → `/app/data`
- `./logs` → `/app/logs`

## Running Tests

Run the full unit test suite across `tests/test_filters.py`, `tests/test_dashboard.py`, and `tests/test_service_and_models.py`:

```bash
pytest -v
```

If `pytest` is not on your `PATH`, run `python -m pytest -v` with `.venv` activated.

## Production Extension Guide

### 1. Swapping in a Real Filter Service

Point `FILTER_SERVICE_URL` in `.env` (or container environment variables) to your production endpoint returning the same JSON schema (`sources` and `filters`). If the remote API is temporarily unreachable, `FilterClient` logs a warning and automatically falls back to `config/filters.json`.

### 2. Swapping in Cloud Storage (S3 / GCS)

Subclass `StorageBackend` in `src/storage.py` (for example, `S3Storage` or `GCSStorage`) implementing:

- `ensure_directories(run_date=None)`
- `get_output_template(run_date=None)` (e.g., staging to a temp directory before upload)
- `get_archive_path()` (or syncing `downloaded.txt` with object storage / DynamoDB)
- `record_metadata(...)` (writing to a database, queue, or cloud JSONL object)

Then inject the new backend in `src/service.py` without modifying `src/downloader.py`.

### 3. Anti-Bot Cookies & Proxy Configuration

The worker runs unauthenticated by default with polite sleep throttling (`sleep_interval=2`, `max_sleep_interval=5`). If YouTube rate-limits or challenges requests in production:

1. Export Netscape-format browser cookies and set `YT_COOKIES_FILE=/path/to/cookies.txt` in `.env`.
2. Optionally route traffic through a residential or rotating proxy by setting `YT_PROXY_URL=http://user:pass@host:port` in `.env`.

Both options are injected into `yt-dlp` only when non-empty. Keep `.env` and any exported `cookies.txt` out of version control.

## Troubleshooting

- **FFmpeg not found**: verify `ffmpeg -version` works on your `PATH`, or run via Docker Compose where FFmpeg is pre-installed.
- **Filter service offline**: `FilterClient` logs a warning and falls back to `config/filters.json` automatically.
- **No videos matched**: inspect `logs/service.log` (or the **Live Logs** tab in the dashboard) to see which filter rule excluded each candidate.
