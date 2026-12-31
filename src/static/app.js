(() => {
  "use strict";

  const PAGE_META = {
    overview: ["Overview", "Monitor automated downloads, filter health, and recent activity"],
    library: ["Library", "Browse, preview, download, or delete captured MP4 videos"],
    filters: ["Sources & Filters", "Update discovery sources and filtering criteria live"],
    logs: ["Live Logs", "Inspect real-time worker and filter logs from logs/service.log"],
    settings: ["Settings & System", "Runtime diagnostics, paths, and deduplication archive"],
  };

  const state = {
    tab: "overview",
    status: null,
    videos: [],
    savedFilters: null,
    draftFilters: null,
    filterSource: "remote",
    filterServiceUrl: "",
    filterMode: "visual",
    dirty: false,
    logLevel: "ALL",
    logQuery: "",
    archiveEntries: [],
    archiveQuery: "",
    deleteArmed: false,
    clearLogsArmed: false,
    selectedVideo: null,
    wasRunning: false,
    pollTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(2)} MB`;
    return `${(n / 1024 ** 3).toFixed(2)} GB`;
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "—";
    const total = Math.max(0, Math.round(Number(sec)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function formatViews(views) {
    if (views === null || views === undefined) return "—";
    return Number(views).toLocaleString();
  }

  function formatUploadDate(raw) {
    const s = String(raw || "");
    if (/^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
    return s || "—";
  }

  function formatIsoTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString();
  }

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function toast(message, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    $("toast-container").appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      const detail = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${resp.status}`;
      throw new Error(detail);
    }
    return data;
  }

  function setTab(tabName) {
    state.tab = tabName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    const [title, subtitle] = PAGE_META[tabName] || ["YT Auto Studio", ""];
    $("page-title").textContent = title;
    $("page-subtitle").textContent = subtitle;

    if (tabName === "logs") loadLogs();
    if (tabName === "library") renderLibrary();
    if (tabName === "settings") loadArchive();
  }

  function setDirty(isDirty) {
    state.dirty = isDirty;
    $("dirty-indicator").textContent = isDirty ? "Unsaved changes" : "All changes saved";
    $("dirty-indicator").style.color = isDirty ? "var(--amber)" : "var(--text-secondary)";
    updateValidationBanner();
  }

  function validateDraftFilters(payload) {
    const errors = [];
    const sources = payload?.sources || [];
    sources.forEach((src, i) => {
      if (!String(src.value || "").trim()) {
        errors.push(`Source #${i + 1} value cannot be empty.`);
      }
      if (Number(src.max_results) < 1 || Number(src.max_results) > 50) {
        errors.push(`Source #${i + 1} max results must be between 1 and 50.`);
      }
    });
    const f = payload?.filters || {};
    if (
      f.min_duration_sec !== null &&
      f.min_duration_sec !== undefined &&
      f.max_duration_sec !== null &&
      f.max_duration_sec !== undefined &&
      Number(f.max_duration_sec) < Number(f.min_duration_sec)
    ) {
      errors.push("Max duration must be greater than or equal to min duration.");
    }
    return errors;
  }

  function updateValidationBanner() {
    const banner = $("filters-validation-banner");
    if (!banner || !state.draftFilters) return;
    const errors = validateDraftFilters(state.draftFilters);
    if (!errors.length) {
      banner.classList.add("hidden");
      banner.textContent = "";
    } else {
      banner.classList.remove("hidden");
      banner.textContent = errors.join(" ");
    }
  }

  function applyTheme(theme) {
    const normalized = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", normalized);
    localStorage.setItem("yt-auto-theme", normalized);
    $("theme-toggle-icon").textContent = normalized === "light" ? "☾" : "☀";
    $("theme-toggle-label").textContent = normalized === "light" ? "Dark mode" : "Light mode";
  }

  /* Status & Overview */
  async function loadStatus() {
    const data = await apiFetch("/api/status");
    state.status = data;

    const apiOnline = data.filter_service?.online;
    $("sidebar-api-dot").className = `dot ${apiOnline ? "ok" : "warn"}`;
    $("sidebar-api-label").textContent = apiOnline ? "Filter API: Online" : "Filter API: Fallback";

    const ffOk = data.ffmpeg?.available;
    $("sidebar-ffmpeg-dot").className = `dot ${ffOk ? "ok" : "err"}`;
    $("sidebar-ffmpeg-label").textContent = ffOk ? "FFmpeg: Ready" : "FFmpeg: Missing";
    $("sidebar-interval").textContent = `Schedule: every ${data.interval_minutes} min`;

    $("nav-video-count").textContent = String(data.stats.video_count);
    $("kpi-videos").textContent = String(data.stats.video_count);
    $("kpi-videos-meta").textContent = `${data.stats.metadata_count} tracked in metadata.jsonl`;
    $("kpi-size").textContent = formatBytes(data.stats.total_bytes);
    $("kpi-archive").textContent = String(data.stats.archive_count);

    const kpiApi = $("kpi-api-status");
    kpiApi.textContent = apiOnline ? "Online" : "Fallback";
    kpiApi.className = `kpi-value status-value ${apiOnline ? "ok" : "warn"}`;
    $("kpi-api-meta").textContent = apiOnline
      ? data.filter_service.service_url
      : "Using local config/filters.json";

    const job = data.job || {};
    const chip = $("job-status-chip");
    const runBtn = $("btn-run-now");
    const dryBtn = $("btn-dry-run");
    const quickBtn = $("btn-quick-dl-open");
    if (job.running) {
      chip.className = "job-chip running";
      const modeText =
        job.mode === "dry-run"
          ? "Running Dry-Run…"
          : job.mode === "quick-download"
          ? "Quick Downloading…"
          : "Downloading…";
      $("job-status-text").textContent = modeText;
      runBtn.disabled = true;
      dryBtn.disabled = true;
      quickBtn.disabled = true;
      $("cycle-banner-title").textContent =
        job.mode === "dry-run"
          ? "Dry-run simulation in progress…"
          : job.mode === "quick-download"
          ? "Quick download in progress…"
          : "Live download cycle running…";
      $("cycle-banner-sub").textContent = `Started at ${formatIsoTime(job.started_at)}. Follow live output in the Logs tab.`;
    } else {
      chip.className = "job-chip idle";
      $("job-status-text").textContent = "Idle";
      runBtn.disabled = false;
      dryBtn.disabled = false;
      quickBtn.disabled = false;

      if (job.last_error) {
        $("cycle-banner-title").textContent = "Last cycle encountered an error";
        $("cycle-banner-sub").textContent = job.last_error;
      } else if (job.last_summary) {
        const s = job.last_summary;
        $("cycle-banner-title").textContent = s.dry_run
          ? `Dry-run completed at ${formatIsoTime(job.finished_at)}`
          : `Download cycle completed at ${formatIsoTime(job.finished_at)}`;
        $("cycle-banner-sub").textContent = s.dry_run
          ? "Simulation only — no files written or archive entries added."
          : "New downloads have been merged and appended to metadata.jsonl.";
        $("cnt-sources").textContent = String(s.sources_processed);
        $("cnt-matched").textContent = String(s.matched_count);
        $("cnt-filtered").textContent = String(s.filtered_count);
        $("cnt-downloaded").textContent = String(s.downloaded_count);
      }
    }

    if (state.wasRunning && !job.running) {
      if (job.last_error) {
        toast(`Cycle failed: ${job.last_error}`, "err");
      } else if (job.last_summary) {
        const s = job.last_summary;
        toast(
          `${s.dry_run ? "Dry-run" : "Cycle"} done: ${s.matched_count} matched, ${s.filtered_count} filtered, ${s.downloaded_count} downloaded`,
          "ok"
        );
      }
      await Promise.all([loadVideos(), loadLogs(), loadArchive()]);
    }
    state.wasRunning = Boolean(job.running);

    renderSettings();
  }

  function renderSettings() {
    const d = state.status;
    if (!d) return;
    const runtimeRows = [
      ["Filter Service", d.filter_service?.online ? "Online (HTTP 200)" : "Offline / Fallback"],
      ["Service URL", d.filter_service?.service_url || "(unset)"],
      ["FFmpeg", d.ffmpeg?.available ? d.ffmpeg.version || "Available" : "NOT FOUND on PATH"],
      ["FFmpeg Path", d.ffmpeg?.path || "—"],
      ["Python Version", d.python_version],
      ["Interval", `${d.interval_minutes} minutes`],
    ];
    $("system-runtime-list").innerHTML = runtimeRows
      .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`)
      .join("");

    const pathRows = [
      ["Downloads Dir", d.paths.download_dir],
      ["Archive File", d.paths.archive_file],
      ["Metadata Log", d.paths.metadata_log],
      ["Service Log", d.paths.log_file],
      ["Fallback Config", d.paths.fallback_config],
      ["Cookies Configured", d.env_flags.cookies_configured ? "Yes (YT_COOKIES_FILE set)" : "No (unauthenticated)"],
      ["Proxy Configured", d.env_flags.proxy_configured ? "Yes (YT_PROXY_URL set)" : "No"],
    ];
    $("system-paths-list").innerHTML = pathRows
      .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`)
      .join("");
  }

  /* Videos & Library */
  async function loadVideos() {
    const data = await apiFetch("/api/videos");
    state.videos = data.videos || [];
    renderOverviewRecentVideos();
    renderLibrary();
  }

  function renderOverviewRecentVideos() {
    const container = $("overview-recent-videos");
    const items = state.videos.slice(0, 4);
    if (!items.length) {
      container.innerHTML = `<div class="empty-state"><h4>No videos downloaded yet</h4><p>Click <strong>Run Now</strong> to download matching videos or <strong>Dry-Run</strong> to preview matches.</p></div>`;
      return;
    }
    container.innerHTML = items
      .map(
        (v) => `
      <div class="recent-video-item" data-video-id="${escapeHtml(v.video_id)}">
        <div class="recent-thumb">
          ${v.file_exists ? `<video src="${escapeHtml(v.stream_url)}#t=1" preload="metadata" muted></video>` : ""}
        </div>
        <div class="recent-meta">
          <h4>${escapeHtml(v.title || v.video_id)}</h4>
          <p>${escapeHtml(v.channel || "Unknown")} · ${formatDuration(v.duration_sec)} · ${formatBytes(v.size_bytes)}</p>
        </div>
      </div>`
      )
      .join("");

    container.querySelectorAll(".recent-video-item").forEach((el) => {
      el.addEventListener("click", () => openVideoModal(el.dataset.videoId));
    });
  }

  function renderLibrary() {
    const grid = $("library-grid");
    const q = ($("library-search").value || "").trim().toLowerCase();
    const sortBy = $("library-sort").value;

    let list = [...state.videos];
    if (q) {
      list = list.filter((v) =>
        [v.title, v.channel, v.video_id, v.matched_source]
          .filter(Boolean)
          .some((field) => String(field).toLowerCase().includes(q))
      );
    }

    if (sortBy === "views") list.sort((a, b) => (b.view_count || 0) - (a.view_count || 0));
    else if (sortBy === "size") list.sort((a, b) => (b.size_bytes || 0) - (a.size_bytes || 0));
    else if (sortBy === "duration") list.sort((a, b) => (b.duration_sec || 0) - (a.duration_sec || 0));
    else list.sort((a, b) => String(b.downloaded_at || "").localeCompare(String(a.downloaded_at || "")));

    if (!list.length) {
      grid.innerHTML = `<div class="empty-state"><h4>${q ? "No matching videos" : "Your library is empty"}</h4><p>${
        q ? "Try clearing your search filter." : "Downloaded MP4 files will appear here automatically."
      }</p></div>`;
      return;
    }

    grid.innerHTML = list
      .map(
        (v) => `
      <article class="video-card" data-video-id="${escapeHtml(v.video_id)}">
        <div class="video-thumb">
          ${
            v.file_exists
              ? `<video src="${escapeHtml(v.stream_url)}#t=1" preload="metadata" muted></video>
                 <div class="play-overlay">
                   <div class="play-circle">
                     <svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
                   </div>
                 </div>`
              : `<div class="empty-state" style="border:none;height:100%;display:grid;place-items:center;">File removed</div>`
          }
          <span class="duration-badge">${formatDuration(v.duration_sec)}</span>
        </div>
        <div class="video-card-body">
          <h4 class="video-card-title">${escapeHtml(v.title || v.video_id)}</h4>
          <div class="video-card-meta">
            <span>${escapeHtml(v.channel || "Unknown")}</span>
            <span>·</span>
            <span>${formatViews(v.view_count)} views</span>
            <span>·</span>
            <span>${formatBytes(v.size_bytes)}</span>
          </div>
          ${v.file_exists ? "" : `<span class="missing-file-badge">File missing on disk</span>`}
          <span class="source-pill" title="${escapeHtml(v.matched_source || "")}">${escapeHtml(v.matched_source || "local")}</span>
        </div>
      </article>`
      )
      .join("");

    grid.querySelectorAll(".video-card").forEach((el) => {
      el.addEventListener("click", () => openVideoModal(el.dataset.videoId));
    });
  }

  function openVideoModal(videoId) {
    const video = state.videos.find((v) => v.video_id === videoId);
    if (!video) return;
    state.selectedVideo = video;

    $("modal-video-title").textContent = video.title || video.video_id;
    $("modal-video-channel").textContent = `${video.channel || "Unknown"} · ${video.video_id}`;
    $("delete-remove-archive").checked = false;

    const player = $("modal-video-player");
    if (video.file_exists && video.stream_url) {
      player.src = video.stream_url;
      player.style.display = "block";
    } else {
      player.removeAttribute("src");
      player.style.display = "none";
    }

    const dlBtn = $("btn-modal-download");
    const delBtn = $("btn-modal-delete");
    if (video.file_exists) {
      dlBtn.href = video.download_url;
      dlBtn.classList.remove("hidden");
      delBtn.disabled = false;
    } else {
      dlBtn.classList.add("hidden");
      delBtn.disabled = true;
    }

    const meta = [
      ["Video ID", video.video_id],
      ["Duration", formatDuration(video.duration_sec)],
      ["Views", formatViews(video.view_count)],
      ["Upload Date", formatUploadDate(video.upload_date)],
      ["File Size", formatBytes(video.size_bytes)],
      ["Downloaded At", formatIsoTime(video.downloaded_at)],
      ["Source", video.matched_source || "—"],
      ["Relative Path", video.relative_path || video.file_path || "—"],
    ];
    $("modal-meta-grid").innerHTML = meta
      .map(
        ([k, v]) => `<div class="modal-meta-item"><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`
      )
      .join("");

    $("video-modal").classList.remove("hidden");
    resetDeleteConfirm();
  }

  function resetDeleteConfirm() {
    state.deleteArmed = false;
    $("btn-modal-delete").textContent = "Delete File";
    $("btn-modal-delete-cancel").classList.add("hidden");
  }

  function closeVideoModal() {
    const player = $("modal-video-player");
    player.pause();
    player.removeAttribute("src");
    player.load();
    resetDeleteConfirm();
    $("video-modal").classList.add("hidden");
    state.selectedVideo = null;
  }

  async function deleteSelectedVideo() {
    const v = state.selectedVideo;
    if (!v) return;
    if (!state.deleteArmed) {
      state.deleteArmed = true;
      $("btn-modal-delete").textContent = "Confirm Delete";
      $("btn-modal-delete-cancel").classList.remove("hidden");
      return;
    }
    const removeArch = $("delete-remove-archive").checked;
    try {
      await apiFetch(
        `/api/videos/${encodeURIComponent(v.video_id)}?remove_from_archive=${removeArch ? "true" : "false"}`,
        { method: "DELETE" }
      );
      toast(`Deleted ${v.video_id}${removeArch ? " and removed from archive" : ""}`, "ok");
      closeVideoModal();
      await Promise.all([loadStatus(), loadVideos(), loadArchive()]);
    } catch (err) {
      resetDeleteConfirm();
      toast(`Delete failed: ${err.message}`, "err");
    }
  }

  function openQuickDownloadModal() {
    $("quick-dl-url").value = "";
    $("quick-dl-modal").classList.remove("hidden");
    setTimeout(() => $("quick-dl-url").focus(), 50);
  }

  function closeQuickDownloadModal() {
    $("quick-dl-modal").classList.add("hidden");
  }

  async function submitQuickDownload(event) {
    event.preventDefault();
    const url = ($("quick-dl-url").value || "").trim();
    const maxRes = Number($("quick-dl-res").value || 720);
    if (!url) return;
    try {
      await apiFetch("/api/quick-download", {
        method: "POST",
        body: JSON.stringify({ url, max_resolution: maxRes }),
      });
      closeQuickDownloadModal();
      toast("Quick download started", "ok");
      state.wasRunning = true;
      await loadStatus();
      setTab("logs");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  function applyPreset(name) {
    if (!state.draftFilters) return;
    const f = state.draftFilters.filters;
    if (name === "tutorials") {
      Object.assign(f, {
        min_duration_sec: 300,
        max_duration_sec: 1800,
        min_views: 1000,
        uploaded_within_days: 30,
        max_resolution: 720,
        exclude_live: true,
        exclude_keywords: ["#shorts", "trailer"],
      });
    } else if (name === "short") {
      Object.assign(f, {
        min_duration_sec: 60,
        max_duration_sec: 600,
        min_views: 500,
        uploaded_within_days: 14,
        max_resolution: 720,
        exclude_live: true,
        exclude_keywords: ["#shorts"],
      });
    } else if (name === "hd1080") {
      f.max_resolution = 1080;
    } else if (name === "week") {
      f.uploaded_within_days = 7;
    }
    renderFiltersEditor();
    setDirty(true);
    toast(`Applied preset: ${name}`, "ok");
  }

  /* Filters Editor */
  async function loadFilters() {
    const data = await apiFetch("/api/filters");
    state.savedFilters = clone(data.config);
    state.draftFilters = clone(data.config);
    state.filterSource = data.source;
    state.filterServiceUrl = data.service_url || "";

    const badge = $("filter-source-badge");
    badge.textContent = data.source === "remote" ? "Live Filter Service" : "Local Fallback JSON";
    badge.className = `badge ${data.source === "remote" ? "ok" : "warn"}`;
    $("filter-source-url").textContent = data.service_url || "config/filters.json";

    renderFiltersEditor();
    setDirty(false);
  }

  function renderFiltersEditor() {
    if (!state.draftFilters) return;
    renderSources();

    const f = state.draftFilters.filters || {};
    $("f-min-duration").value = f.min_duration_sec ?? "";
    $("f-max-duration").value = f.max_duration_sec ?? "";
    $("f-min-views").value = f.min_views ?? "";
    $("f-uploaded-days").value = f.uploaded_within_days ?? "";
    $("f-max-res").value = String(f.max_resolution ?? 720);
    $("f-exclude-live").checked = f.exclude_live !== false;

    renderKeywordChips("include");
    renderKeywordChips("exclude");
    $("filters-json-editor").value = JSON.stringify(state.draftFilters, null, 2);
  }

  function renderSources() {
    const list = state.draftFilters.sources || [];
    const container = $("sources-list");
    if (!list.length) {
      container.innerHTML = `<div class="empty-state" style="padding:20px;">No sources configured. Click <strong>+ Add Source</strong> to start tracking YouTube content.</div>`;
      return;
    }

    container.innerHTML = list
      .map(
        (src, i) => `
      <div class="source-card" data-idx="${i}">
        <select class="src-type" aria-label="Source type">
          <option value="search" ${src.type === "search" ? "selected" : ""}>Search</option>
          <option value="channel" ${src.type === "channel" ? "selected" : ""}>Channel URL</option>
          <option value="playlist" ${src.type === "playlist" ? "selected" : ""}>Playlist URL</option>
        </select>
        <input class="src-value" type="text" value="${escapeHtml(src.value)}" placeholder="Search query or YouTube URL" />
        <input class="src-max" type="number" min="1" max="50" value="${Number(src.max_results || 3)}" title="Max results" />
        <button class="source-remove-btn" title="Remove source" aria-label="Remove source">×</button>
      </div>`
      )
      .join("");

    container.querySelectorAll(".source-card").forEach((card) => {
      const idx = Number(card.dataset.idx);
      card.querySelector(".src-type").addEventListener("change", (e) => {
        state.draftFilters.sources[idx].type = e.target.value;
        syncJsonFromDraft();
        setDirty(true);
      });
      card.querySelector(".src-value").addEventListener("input", (e) => {
        state.draftFilters.sources[idx].value = e.target.value;
        syncJsonFromDraft();
        setDirty(true);
      });
      card.querySelector(".src-max").addEventListener("input", (e) => {
        state.draftFilters.sources[idx].max_results = Math.max(1, Number(e.target.value || 1));
        syncJsonFromDraft();
        setDirty(true);
      });
      card.querySelector(".source-remove-btn").addEventListener("click", () => {
        state.draftFilters.sources.splice(idx, 1);
        renderSources();
        syncJsonFromDraft();
        setDirty(true);
      });
    });
  }

  function renderKeywordChips(kind) {
    const key = kind === "include" ? "include_keywords" : "exclude_keywords";
    const items = state.draftFilters.filters[key] || [];
    const target = $(kind === "include" ? "include-chips" : "exclude-chips");
    target.innerHTML = items
      .map(
        (kw, idx) => `
      <span class="tag-chip">${escapeHtml(kw)}<button type="button" data-idx="${idx}" aria-label="Remove ${escapeHtml(kw)}">×</button></span>`
      )
      .join("");

    target.querySelectorAll("button").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.draftFilters.filters[key].splice(Number(btn.dataset.idx), 1);
        renderKeywordChips(kind);
        syncJsonFromDraft();
        setDirty(true);
      });
    });
  }

  function bindChipInput(kind) {
    const input = $(kind === "include" ? "include-chip-input" : "exclude-chip-input");
    const key = kind === "include" ? "include_keywords" : "exclude_keywords";
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === ",") {
        e.preventDefault();
        const val = input.value.trim().replace(/,$/, "");
        if (val) {
          state.draftFilters.filters[key] = state.draftFilters.filters[key] || [];
          if (!state.draftFilters.filters[key].includes(val)) {
            state.draftFilters.filters[key].push(val);
            renderKeywordChips(kind);
            syncJsonFromDraft();
            setDirty(true);
          }
          input.value = "";
        }
      }
    });
  }

  function syncJsonFromDraft() {
    $("filters-json-editor").value = JSON.stringify(state.draftFilters, null, 2);
  }

  function parseOptionalInt(val) {
    const s = String(val ?? "").trim();
    if (!s) return null;
    const n = Number.parseInt(s, 10);
    return Number.isNaN(n) ? null : n;
  }

  function switchFilterMode(mode) {
    if (mode === state.filterMode) return;
    if (mode === "visual") {
      try {
        state.draftFilters = JSON.parse($("filters-json-editor").value);
        renderFiltersEditor();
      } catch (err) {
        toast(`Invalid JSON: ${err.message}`, "err");
        return;
      }
    } else {
      syncJsonFromDraft();
    }
    state.filterMode = mode;
    $("mode-visual-btn").classList.toggle("active", mode === "visual");
    $("mode-json-btn").classList.toggle("active", mode === "json");
    $("filters-visual-pane").classList.toggle("hidden", mode !== "visual");
    $("filters-json-pane").classList.toggle("hidden", mode !== "json");
  }

  async function saveFilters(andDryRun = false) {
    let payload = state.draftFilters;
    if (state.filterMode === "json") {
      try {
        payload = JSON.parse($("filters-json-editor").value);
      } catch (err) {
        toast(`Invalid JSON: ${err.message}`, "err");
        return;
      }
    }
    const validationErrors = validateDraftFilters(payload);
    if (validationErrors.length) {
      toast(validationErrors[0], "err");
      updateValidationBanner();
      return;
    }
    try {
      const res = await apiFetch("/api/filters", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.savedFilters = clone(res.config);
      state.draftFilters = clone(res.config);
      renderFiltersEditor();
      setDirty(false);
      toast(
        res.target === "remote"
          ? "Saved rules to live filter service"
          : "Saved rules to local config/filters.json",
        "ok"
      );
      if (andDryRun) {
        await triggerRun(true);
      }
    } catch (err) {
      toast(`Failed to save rules: ${err.message}`, "err");
    }
  }

  /* Logs */
  async function loadLogs() {
    const params = new URLSearchParams({
      tail: "250",
      level: state.logLevel,
      q: state.logQuery,
    });
    const data = await apiFetch(`/api/logs?${params}`);
    const lines = data.lines || [];
    const counts = data.counts || { matched: 0, filtered: 0, recorded: 0, error: 0 };
    $("log-cnt-matched").textContent = String(counts.matched || 0);
    $("log-cnt-filtered").textContent = String(counts.filtered || 0);
    $("log-cnt-recorded").textContent = String(counts.recorded || 0);
    $("log-cnt-error").textContent = String(counts.error || 0);

    const recentEl = $("overview-recent-logs");
    const compact = lines.slice(-8).reverse();
    recentEl.innerHTML = compact.length
      ? compact
          .map((l) => {
            const cls = l.message.includes("MATCHED")
              ? "matched"
              : l.message.includes("RECORDED")
              ? "recorded"
              : l.message.includes("FILTERED OUT")
              ? "filtered"
              : l.level === "ERROR"
              ? "error"
              : "";
            return `<div class="compact-log-row ${cls}" title="${escapeHtml(l.raw)}">${escapeHtml(l.timestamp ? l.timestamp.slice(11) + " " : "")}${escapeHtml(l.message)}</div>`;
          })
          .join("")
      : `<div class="muted">No log entries yet.</div>`;

    const term = $("log-terminal");
    term.innerHTML = lines.length
      ? lines
          .map((l) => {
            const hl = l.message.includes("MATCHED")
              ? "hl-matched"
              : l.message.includes("RECORDED")
              ? "hl-recorded"
              : l.message.includes("FILTERED OUT")
              ? "hl-filtered"
              : l.level === "ERROR"
              ? "hl-error"
              : "";
            return `<div class="log-line ${hl}"><span class="log-ts">${escapeHtml(l.timestamp)}</span><span class="log-lvl ${escapeHtml(l.level)}">${escapeHtml(l.level)}</span><span class="log-msg">${escapeHtml(l.message)}</span></div>`;
          })
          .join("")
      : `<div class="muted">No log lines match the current filter.</div>`;

    if ($("log-autoscroll").checked) {
      term.scrollTop = term.scrollHeight;
    }
  }

  /* Archive */
  async function loadArchive() {
    const data = await apiFetch("/api/archive");
    state.archiveEntries = data.entries || [];
    renderArchive();
  }

  function renderArchive() {
    const q = (state.archiveQuery || "").trim().toLowerCase();
    const all = state.archiveEntries || [];
    const entries = q ? all.filter((e) => e.toLowerCase().includes(q)) : all;
    $("archive-count-badge").textContent = `${all.length} ${all.length === 1 ? "entry" : "entries"}`;
    const listEl = $("archive-id-list");
    if (!entries.length) {
      listEl.innerHTML = `<span class="muted">${q ? "No matching archived IDs." : "Archive is empty."}</span>`;
      return;
    }
    listEl.innerHTML = entries
      .map((entry) => {
        const parts = entry.trim().split(/\s+/);
        const videoId = parts[parts.length - 1] || entry;
        return `<span class="archive-chip">${escapeHtml(entry)}<button type="button" data-remove-id="${escapeHtml(videoId)}" title="Remove so it can be re-downloaded" aria-label="Remove ${escapeHtml(videoId)}">×</button></span>`;
      })
      .join("");

    listEl.querySelectorAll("button[data-remove-id]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const vid = btn.dataset.removeId;
        try {
          await apiFetch(`/api/archive/${encodeURIComponent(vid)}`, { method: "DELETE" });
          toast(`Removed ${vid} from archive`, "ok");
          await Promise.all([loadArchive(), loadStatus()]);
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
  }

  async function clearLogs() {
    if (!state.clearLogsArmed) {
      state.clearLogsArmed = true;
      $("btn-clear-logs").textContent = "Confirm Clear";
      setTimeout(() => {
        state.clearLogsArmed = false;
        $("btn-clear-logs").textContent = "Clear";
      }, 4000);
      return;
    }
    state.clearLogsArmed = false;
    $("btn-clear-logs").textContent = "Clear";
    try {
      await apiFetch("/api/logs/clear", { method: "POST" });
      toast("Logs cleared", "ok");
      await loadLogs();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  /* Run Trigger */
  async function triggerRun(dryRun) {
    try {
      await apiFetch("/api/run", {
        method: "POST",
        body: JSON.stringify({ dry_run: dryRun }),
      });
      toast(dryRun ? "Dry-run simulation started" : "Live download cycle started", "ok");
      state.wasRunning = true;
      await loadStatus();
      setTab("logs");
    } catch (err) {
      toast(err.message, "warn");
    }
  }

  /* Event Wiring */
  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => setTab(btn.dataset.tab));
    });
    document.querySelectorAll("[data-jump-tab]").forEach((btn) => {
      btn.addEventListener("click", () => setTab(btn.dataset.jumpTab));
    });

    $("btn-refresh").addEventListener("click", async () => {
      await Promise.all([loadStatus(), loadVideos(), loadFilters(), loadLogs(), loadArchive()]);
      toast("Refreshed", "ok");
    });
    $("btn-quick-dl-open").addEventListener("click", openQuickDownloadModal);
    $("btn-close-quick-dl").addEventListener("click", closeQuickDownloadModal);
    $("btn-quick-dl-cancel").addEventListener("click", closeQuickDownloadModal);
    $("quick-dl-modal").addEventListener("click", (e) => {
      if (e.target.id === "quick-dl-modal") closeQuickDownloadModal();
    });
    $("quick-dl-form").addEventListener("submit", submitQuickDownload);
    $("btn-dry-run").addEventListener("click", () => triggerRun(true));
    $("btn-run-now").addEventListener("click", () => triggerRun(false));

    $("library-search").addEventListener("input", renderLibrary);
    $("library-sort").addEventListener("change", renderLibrary);

    $("btn-close-modal").addEventListener("click", closeVideoModal);
    $("video-modal").addEventListener("click", (e) => {
      if (e.target.id === "video-modal") closeVideoModal();
    });
    $("btn-modal-delete").addEventListener("click", deleteSelectedVideo);
    $("btn-modal-delete-cancel").addEventListener("click", resetDeleteConfirm);

    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.addEventListener("click", () => applyPreset(btn.dataset.preset));
    });
    $("archive-search").addEventListener("input", (e) => {
      state.archiveQuery = e.target.value;
      renderArchive();
    });
    $("btn-clear-logs").addEventListener("click", clearLogs);

    $("mode-visual-btn").addEventListener("click", () => switchFilterMode("visual"));
    $("mode-json-btn").addEventListener("click", () => switchFilterMode("json"));
    $("btn-format-json").addEventListener("click", () => {
      try {
        $("filters-json-editor").value = JSON.stringify(JSON.parse($("filters-json-editor").value), null, 2);
      } catch (err) {
        toast(`Invalid JSON: ${err.message}`, "err");
      }
    });
    $("filters-json-editor").addEventListener("input", () => setDirty(true));

    $("btn-add-source").addEventListener("click", () => {
      state.draftFilters.sources.push({ type: "search", value: "", max_results: 3 });
      renderSources();
      syncJsonFromDraft();
      setDirty(true);
    });

    const bindRuleField = (id, key, transform) => {
      $(id).addEventListener("input", (e) => {
        state.draftFilters.filters[key] = transform(e.target);
        syncJsonFromDraft();
        setDirty(true);
      });
    };
    bindRuleField("f-min-duration", "min_duration_sec", (el) => parseOptionalInt(el.value));
    bindRuleField("f-max-duration", "max_duration_sec", (el) => parseOptionalInt(el.value));
    bindRuleField("f-min-views", "min_views", (el) => parseOptionalInt(el.value));
    bindRuleField("f-uploaded-days", "uploaded_within_days", (el) => parseOptionalInt(el.value));
    bindRuleField("f-max-res", "max_resolution", (el) => Number(el.value));
    bindRuleField("f-exclude-live", "exclude_live", (el) => el.checked);

    bindChipInput("include");
    bindChipInput("exclude");

    $("btn-revert-filters").addEventListener("click", () => {
      if (!state.savedFilters) return;
      state.draftFilters = clone(state.savedFilters);
      renderFiltersEditor();
      setDirty(false);
      toast("Reverted unsaved changes", "warn");
    });
    $("btn-save-filters").addEventListener("click", () => saveFilters(false));
    $("btn-save-dry-run").addEventListener("click", () => saveFilters(true));

    document.querySelectorAll("#log-level-pills .pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        document.querySelectorAll("#log-level-pills .pill").forEach((p) => p.classList.remove("active"));
        pill.classList.add("active");
        state.logLevel = pill.dataset.level;
        loadLogs();
      });
    });
    $("log-search").addEventListener("input", (e) => {
      state.logQuery = e.target.value;
      loadLogs();
    });
    $("btn-copy-logs").addEventListener("click", async () => {
      const text = $("log-terminal").innerText;
      try {
        await navigator.clipboard.writeText(text);
        toast("Logs copied to clipboard", "ok");
      } catch {
        toast("Unable to access clipboard", "warn");
      }
    });

    $("btn-theme-toggle").addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(current === "light" ? "dark" : "light");
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("video-modal").classList.contains("hidden")) closeVideoModal();
        if (!$("quick-dl-modal").classList.contains("hidden")) closeQuickDownloadModal();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && state.tab === "filters") {
        e.preventDefault();
        saveFilters(false);
        return;
      }
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      if (e.key === "/" && !["input", "textarea", "select"].includes(tag)) {
        const searchId =
          state.tab === "library"
            ? "library-search"
            : state.tab === "logs"
            ? "log-search"
            : state.tab === "settings"
            ? "archive-search"
            : null;
        if (searchId) {
          e.preventDefault();
          $(searchId).focus();
        }
      }
    });

    window.addEventListener("beforeunload", (e) => {
      if (state.dirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    });
  }

  async function init() {
    applyTheme(localStorage.getItem("yt-auto-theme") || "dark");
    bindEvents();
    try {
      await Promise.all([loadStatus(), loadVideos(), loadFilters(), loadLogs(), loadArchive()]);
    } catch (err) {
      toast(`Failed to load dashboard data: ${err.message}`, "err");
    }

    state.pollTimer = setInterval(async () => {
      try {
        await loadStatus();
        if (state.tab === "logs" || state.status?.job?.running) {
          await loadLogs();
        }
      } catch {
        // Silent background polling failure; next tick will retry.
      }
    }, 3000);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
