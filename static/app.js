"use strict";

const MAX_RENDERED_TRACKS = 500;
const ACTIVE_STATUSES = new Set(["queued", "downloading", "processing"]);

const state = {
  config: null,
  allFiles: [],
  totalSize: 0,
  lastJobsSerialized: "",
  prevStatuses: new Map(),
  currentPlayingPath: null,
  jobsTimer: null,
  lastEnrichSerialized: "",
  prevEnrichStatuses: new Map(),
  activeDownloadJobs: 0,
  activeEnrichJobs: 0,
  activeEnrichSongIds: new Set(),
  libraryStatusFilter: "all",
  pollInFlight: {},
  activeEnrichJobObj: null,
  review: {
    open: false,
    proposals: [],
    mode: "proposal",
    targetSongId: null,
    query: "",
    warnings: [],
    cameFromProposal: false,
    busyAction: false,
    lastKey: "",
    lastManualKey: "",
    manualShellKey: "",
    watchJobId: null,
    watchSongId: null,
    lastMatchedSong: null,
    lastMatchedPath: null,
    lastManualSavedNote: "",
    doneKind: "matched",
  },
};

function $(id) {
  return document.getElementById(id);
}

function esc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatBytes(bytes) {
  if (bytes == null || Number.isNaN(Number(bytes))) return "";
  let n = Number(bytes);
  if (n < 0) n = 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  const decimals = i === 0 ? 0 : n >= 100 ? 0 : 1;
  return `${n.toFixed(decimals)} ${units[i]}`;
}

function formatEta(seconds) {
  if (seconds == null || Number.isNaN(Number(seconds))) return "";
  const s = Math.max(0, Math.round(Number(seconds)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
  return `${m}:${String(sec).padStart(2, "0")}`;
}

function formatDate(epochSeconds) {
  if (!epochSeconds) return "";
  const d = new Date(epochSeconds * 1000);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function displayUrl(url) {
  return String(url || "").replace(/^https?:\/\/(www\.)?/i, "");
}

function basenameNoExt(relPath) {
  const name = String(relPath).split("/").pop() || "";
  const idx = name.lastIndexOf(".");
  return idx > 0 ? name.slice(0, idx) : name;
}

function mediaUrl(relPath) {
  return "/media/" + String(relPath).split("/").map(encodeURIComponent).join("/");
}

async function api(url, options = {}) {
  const opts = { headers: {}, ...options };
  if (opts.body && typeof opts.body !== "string") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const isGet = String(opts.method || "GET").toUpperCase() === "GET";
  let res = await fetch(url, opts);
  // Read requests are safe to retry when the reverse proxy briefly returns 502.
  for (let retries = 0; isGet && res.status === 502 && retries < 2; retries++) {
    await new Promise((resolve) => setTimeout(resolve, 250 * (2 ** retries)));
    res = await fetch(url, opts);
  }
  let data = null;
  try {
    data = await res.json();
  } catch (_err) {
    // non-JSON response
  }
  if (!res.ok) {
    throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
  }
  return data;
}

// ------------------------------------------------------------------ Config

async function loadConfig() {
  try {
    const cfg = await api("/api/config");
    state.config = cfg;

    const dirPill = $("pill-dir");
    dirPill.textContent = cfg.music_dir_writable ? `Share: ${cfg.music_dir}` : `Not writable: ${cfg.music_dir}`;
    dirPill.className = `pill ${cfg.music_dir_writable ? "ok" : "bad"}`;
    dirPill.title = cfg.music_dir;
    $("dir-hint").textContent = cfg.music_dir;

    const ffPill = $("pill-ffmpeg");
    ffPill.textContent = cfg.ffmpeg_available ? "ffmpeg ready" : "ffmpeg missing";
    ffPill.className = `pill ${cfg.ffmpeg_available ? "ok" : "bad"}`;

    const ytdlpPill = $("pill-ytdlp");
    ytdlpPill.textContent = `yt-dlp ${cfg.yt_dlp_version}`;

    renderWarnings(cfg);

    if (!state.initializedDefaults) {
      $("format").value = cfg.defaults.format || "mp3";
      $("quality").value = cfg.defaults.quality || "320";
      updateQualityState();
      state.initializedDefaults = true;
    }
  } catch (err) {
    const dirPill = $("pill-dir");
    dirPill.textContent = "Server unreachable";
    dirPill.className = "pill bad";
  }
}

function renderWarnings(cfg) {
  const items = [];
  if (!cfg.music_dir_writable) {
    items.push(
      `<div class="banner error"><strong>Music folder is not writable:</strong> <code>${esc(cfg.music_dir)}</code>. ` +
      `Check that the NFS share is mounted and that the server/container user has write permissions (NFS root_squash can block root).</div>`
    );
  }
  if (!cfg.ffmpeg_available) {
    items.push(
      `<div class="banner warn"><strong>ffmpeg was not found.</strong> yt-dlp needs ffmpeg to convert songs to MP3 and embed cover art. ` +
      `Install ffmpeg on the server (or use the Docker image, which includes it).</div>`
    );
  }
  $("warnings").innerHTML = items.join("");
}

function updateQualityState() {
  const fmt = $("format").value;
  const q = $("quality");
  q.disabled = fmt === "best";
  $("quality-label").textContent = fmt === "m4a" ? "M4A bitrate" : "Bitrate";
}

// --------------------------------------------------------------------- Jobs

async function pollJobs() {
  if (state.pollInFlight.jobs) return;
  state.pollInFlight.jobs = true;
  try {
    const data = await api("/api/jobs");
    state.activeDownloadJobs = data.active || 0;
    const serialized = JSON.stringify(data.jobs);

    let aJobJustCompleted = false;
    const nextStatuses = new Map();
    for (const job of data.jobs) {
      nextStatuses.set(job.id, job.status);
      const prev = state.prevStatuses.get(job.id);
      if (prev && ACTIVE_STATUSES.has(prev) && job.status === "completed") {
        aJobJustCompleted = true;
      }
    }
    state.prevStatuses = nextStatuses;

    const badge = $("queue-badge");
    if (data.active > 0) {
      badge.hidden = false;
      badge.textContent = `${data.active} active`;
      document.title = `(${data.active}) BragiSrv — Downloading…`;
    } else {
      badge.hidden = true;
      document.title = "BragiSrv — YouTube to Music Share";
    }

    if (serialized !== state.lastJobsSerialized) {
      state.lastJobsSerialized = serialized;
      renderJobs(data.jobs);
    }

    if (aJobJustCompleted) {
      loadLibrary();
    }
  } catch (_err) {
    // Keep last known state; next poll will retry.
  } finally {
    state.pollInFlight.jobs = false;
  }
}

function jobStatusLabel(job) {
  switch (job.status) {
    case "queued": return "Queued";
    case "downloading": return "Downloading";
    case "processing": return job.format === "best" ? "Finalizing" : "Converting";
    case "completed": return job.kind === "replace" ? "Audio replaced" : "Added to share";
    case "error": return "Failed";
    case "cancelled": return "Cancelled";
    default: return job.status;
  }
}

function jobFormatTag(job) {
  if (job.format === "best") return "Original audio";
  return `${String(job.format).toUpperCase()} · ${esc(job.quality)} kbps`;
}

function renderJobs(jobs) {
  const container = $("jobs-list");
  if (!jobs.length) {
    container.innerHTML = `<div class="empty">Queue is empty — paste a YouTube link above to get started.</div>`;
    return;
  }

  container.innerHTML = jobs.map((job) => {
    const isActive = ACTIVE_STATUSES.has(job.status);
    const title = job.title || (job.playlist ? "YouTube playlist / link" : displayUrl(job.url));
    const pct = Math.min(100, Math.max(0, Number(job.progress) || 0));

    let metaLeft = "";
    let progressHtml = "";

    if (job.status === "downloading") {
      const speed = job.speed ? `${formatBytes(job.speed)}/s` : "";
      const eta = job.eta != null ? `ETA ${formatEta(job.eta)}` : "";
      metaLeft = [`${pct.toFixed(0)}%`, speed, eta].filter(Boolean).map(esc).join(" · ");
      progressHtml = `<div class="progress-track"><div class="progress-fill" style="width:${pct.toFixed(1)}%"></div></div>`;
    } else if (job.status === "processing") {
      metaLeft = job.format === "best"
        ? "Embedding metadata & cover art…"
        : `Converting to ${job.format.toUpperCase()} & embedding cover art…`;
      progressHtml = `<div class="progress-track"><div class="progress-fill processing" style="width:100%"></div></div>`;
    } else if (job.status === "queued") {
      metaLeft = "Waiting for a download slot…";
      progressHtml = `<div class="progress-track"><div class="progress-fill" style="width:4%"></div></div>`;
    }

    const playlistLabel = job.playlist
      ? `Playlist${job.playlist_count ? ` (${job.playlist_index || 0}/${job.playlist_count})` : ""}`
      : "";

    const actionButtons = [];
    if (isActive) {
      actionButtons.push(`<button type="button" class="btn btn-ghost btn-sm" data-action="cancel" data-id="${esc(job.id)}">Cancel</button>`);
    } else if (job.status === "error") {
      actionButtons.push(`<button type="button" class="btn btn-ghost btn-sm" data-action="retry" data-id="${esc(job.id)}">Retry</button>`);
    }

    let filesHtml = "";
    if (job.files && job.files.length) {
      filesHtml = `<div class="job-files">` + job.files.map((rel) =>
        `<button type="button" class="file-chip" title="Play ${esc(rel)}" data-play-path="${esc(rel)}">${esc(basenameNoExt(rel))}</button>`
      ).join("") + `</div>`;
    }

    const errorHtml = job.error
      ? `<div class="job-error-text">${esc(job.error)}</div>`
      : "";

    const notesHtml = job.warnings && job.warnings.length
      ? `<details class="job-notes"><summary>yt-dlp notes (${job.warnings.length})</summary><ul>` +
        job.warnings.map((w) => `<li>${esc(w)}</li>`).join("") + `</ul></details>`
      : "";

    let subline = "";
    if (job.status === "completed") {
      if (job.kind === "replace") {
        const oldB = job.old_bitrate ? `${Math.round(job.old_bitrate / 1000)} kbps` : "?";
        const newB = job.new_bitrate ? `${Math.round(job.new_bitrate / 1000)} kbps` : "?";
        subline = `Bitrate: ${oldB} \u2192 ${newB} · metadata & playlists kept`;
      } else {
        subline = `${job.files.length} track${job.files.length === 1 ? "" : "s"} on the share`;
      }
    } else if (job.status === "cancelled") {
      subline = job.kind === "replace" ? "Cancelled — original audio kept" : "Cancelled by user";
    } else if (job.status === "error") {
      subline = job.kind === "replace"
        ? "Replacement failed — original audio kept"
        : (job.files && job.files.length
          ? `${job.files.length} file(s) saved before failure`
          : "Download failed — see details below");
    }

    return `
      <div class="job" data-job-id="${esc(job.id)}">
        <div class="job-top">
          <div class="job-heading">
            <span class="badge ${esc(job.status)}">${esc(jobStatusLabel(job))}</span>
            <div style="min-width:0;flex:1">
              <div class="job-title">${esc(title)}</div>
              ${job.title ? `<div class="job-url">${esc(displayUrl(job.url))}</div>` : ""}
            </div>
          </div>
          ${actionButtons.length ? `<div class="job-actions">${actionButtons.join("")}</div>` : ""}
        </div>
        ${progressHtml}
        <div class="job-meta">
          <span>${metaLeft || subline}</span>
          <span>${playlistLabel ? esc(playlistLabel) + " · " : ""}${jobFormatTag(job)}</span>
        </div>
        ${errorHtml}
        ${filesHtml}
        ${notesHtml}
      </div>
    `;
  }).join("");
}

// ------------------------------------------------------------------ Library

async function loadLibrary() {
  try {
    const data = await api("/api/library");
    state.allFiles = data.files || [];
    state.totalSize = data.total_size || 0;
    renderLibrary();
  } catch (err) {
    $("library-summary").textContent = `Could not load library: ${err.message}`;
  }
}

function renderLibrary() {
  const statusFilter = state.libraryStatusFilter || "all";
  const sel = $("library-status-filter");
  if (sel && sel.value !== statusFilter) sel.value = statusFilter;

  // Live counts in dropdown option labels (update textContent only so select never resets).
  const allFiles = state.allFiles || [];
  const cMatched = allFiles.filter((f) => f.matched).length;
  const cIgnored = allFiles.filter((f) => f.enrich_ignored).length;
  const cUnmatched = allFiles.filter((f) => !f.matched && !f.enrich_ignored).length;
  const labelMap = {
    "lib-opt-all": `All tracks (${allFiles.length})`,
    "lib-opt-matched": `Matched (${cMatched})`,
    "lib-opt-unmatched": `Not matched yet (${cUnmatched})`,
    "lib-opt-ignored": `Ignored (${cIgnored})`,
  };
  for (const [id, text] of Object.entries(labelMap)) {
    const opt = $(id);
    if (opt && opt.textContent !== text) opt.textContent = text;
  }

  // 1) Filter by status bucket (mutually exclusive buckets except matched which can also have been matched earlier).
  const byStatus = allFiles.filter((f) => {
    if (statusFilter === "matched") return !!f.matched;
    if (statusFilter === "ignored") return !!f.enrich_ignored;
    if (statusFilter === "unmatched") return !f.matched && !f.enrich_ignored;
    return true; // all
  });

  // 2) Combine with text filter box.
  const query = $("library-filter").value.trim().toLowerCase();
  const filtered = query
    ? byStatus.filter((f) =>
        f.path.toLowerCase().includes(query) ||
        String(f.title || "").toLowerCase().includes(query) ||
        String(f.artist || "").toLowerCase().includes(query)
      )
    : byStatus;

  const anyFilter = Boolean(query) || statusFilter !== "all";
  const summary = $("library-summary");
  const filterNote = anyFilter ? ` of ${allFiles.length}` : "";
  const shownSize = anyFilter ? filtered.reduce((acc, f) => acc + (Number(f.size) || 0), 0) : state.totalSize;
  const noun = (allFiles.length === 1 && !anyFilter) ? "track" : "tracks";
  summary.textContent = `${filtered.length}${filterNote} ${noun} · ${formatBytes(shownSize)}${anyFilter ? " shown" : " total"}`;

  const container = $("library-list");
  if (!filtered.length) {
    container.innerHTML = `<div class="empty">${
      state.allFiles.length
        ? "No tracks match your filter."
        : `No audio files found yet.<br>Downloaded songs will appear here automatically.`
    }</div>`;
    return;
  }

  const visible = filtered.slice(0, MAX_RENDERED_TRACKS);
  let html = visible.map((f) => {
    const path = f.path;
    const slash = path.lastIndexOf("/");
    const folder = slash >= 0 ? path.slice(0, slash) : "";
    const displayTitle = f.title || basenameNoExt(path);
    const subParts = [];
    if (f.artist) subParts.push(f.artist);
    subParts.push(f.name);
    subParts.push(formatDate(f.modified));
    const subLine = subParts.filter(Boolean).join(" · ");
    const ignoreBadge = f.enrich_ignored ? `<span class="ignore-badge" title="Skipped by Enrich library runs (open metadata to unignore)">Ignored</span>` : "";
    let matchedBadge = "";
    if (f.matched) {
      const srcText = f.match_sources && f.match_sources.length ? f.match_sources.join(" + ") : "metadata providers";
      const scoreText = f.match_score != null ? ` (score ${f.match_score})` : "";
      matchedBadge = `<span class="match-badge" title="Metadata matched via ${esc(srcText)}${esc(scoreText)}"><svg viewBox="0 0 24 24" width="11" height="11" aria-hidden="true"><path d="M5 12.5 10 17.5 19 7" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg><span>Matched</span></span>`;
    }
    const audio = $("audio-player");
    const isPlaying = state.currentPlayingPath === path && !audio.paused;

    return `
      <div class="track${isPlaying ? " playing" : ""}" data-path="${esc(path)}">
        <button type="button" class="track-play" title="${isPlaying ? "Now playing" : "Play"}: ${esc(displayTitle)}"
                aria-label="Play ${esc(displayTitle)}" data-play-path="${esc(path)}">
          ${isPlaying
            ? `<svg viewBox="0 0 24 24" width="14" height="14"><rect x="6" y="5" width="4" height="14" fill="currentColor"/><rect x="14" y="5" width="4" height="14" fill="currentColor"/></svg>`
            : `<svg viewBox="0 0 24 24" width="14" height="14"><path d="M7 4.5v15l12-7.5z" fill="currentColor"/></svg>`}
        </button>
        <div class="track-info">
          <div class="track-name-row"><button type="button" class="track-title-btn" title="Click to view metadata — ${esc(displayTitle)}" data-info-path="${esc(path)}">${esc(displayTitle)}</button>${matchedBadge}${ignoreBadge}</div>
          <div class="track-sub" title="${esc(f.name)}">${folder ? esc(folder) + " · " : ""}${esc(subLine)}</div>
        </div>
        ${f.id ? `<button type="button" class="track-enrich" title="Match metadata manually (edit search first)" aria-label="Match ${esc(displayTitle)}" data-enrich-song="${esc(f.id)}">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h11m0 0-3-3m3 3-3 3M20 17H9m0 0 3 3m-3-3 3-3"/></svg>
        </button>` : ""}
        <div class="track-right">
          <div class="track-size">${esc(formatBytes(f.size))}</div>
          <span class="ext-tag">${esc(f.ext)}</span>
        </div>
      </div>
    `;
  }).join("");

  if (filtered.length > MAX_RENDERED_TRACKS) {
    html += `<div class="library-more">Showing first ${MAX_RENDERED_TRACKS} matches — use the filter to narrow down.</div>`;
  }

  container.innerHTML = html;
  updateTrackEnrichButtons();
}

// ------------------------------------------------------------------- Player

function playTrack(relPath) {
  const audio = $("audio-player");
  const bar = $("player-bar");

  if (state.currentPlayingPath === relPath && audio.getAttribute("src")) {
    if (audio.paused) {
      audio.play().catch(() => {});
    } else {
      audio.pause();
    }
  } else {
    state.currentPlayingPath = relPath;
    audio.src = mediaUrl(relPath);
    audio.play().catch(() => {
      // Browser may block autoplay; controls are visible so user can press play.
    });
  }

  const trackInfo = state.allFiles.find((f) => f.path === relPath);
  const niceTitle = trackInfo && trackInfo.title ? trackInfo.title : basenameNoExt(relPath);

  bar.hidden = false;
  document.body.classList.add("player-open");
  $("player-title").textContent = niceTitle;
  $("player-sub").textContent = trackInfo && trackInfo.artist ? `${trackInfo.artist} · ${relPath}` : relPath;
  renderLibrary();
}

// ------------------------------------------------------------------- Events

function on(id, event, handler) {
  const el = $(id);
  if (!el) {
    console.warn(`[BragiSrv] Missing element #${id} — hard-refresh the page (Ctrl+F5) and restart the server if needed.`);
    return;
  }
  el.addEventListener(event, handler);
}

function bindEvents() {
  on("format", "change", updateQualityState);

  on("download-form", "submit", async (ev) => {
    ev.preventDefault();
    const urls = $("urls").value.trim();
    const errBox = $("form-error");
    errBox.hidden = true;

    if (!urls) {
      errBox.textContent = "Paste at least one YouTube link.";
      errBox.hidden = false;
      $("urls").focus();
      return;
    }

    const btn = $("submit-btn");
    btn.disabled = true;
    try {
      await api("/api/download", {
        method: "POST",
        body: {
          urls,
          format: $("format").value,
          quality: $("quality").value,
          playlist: $("playlist").checked,
        },
      });
      $("urls").value = "";
      await pollJobs();
    } catch (err) {
      errBox.textContent = err.message;
      errBox.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });

  on("jobs-list", "click", async (ev) => {
    const retryBtn = ev.target.closest('[data-action="retry"]');
    if (retryBtn) {
      retryBtn.disabled = true;
      retryBtn.textContent = "Retrying…";
      try {
        await api(`/api/jobs/${encodeURIComponent(retryBtn.dataset.id)}/retry`, { method: "POST" });
        await pollJobs();
      } catch (_err) {
        retryBtn.disabled = false;
        retryBtn.textContent = "Retry";
      }
      return;
    }

    const cancelBtn = ev.target.closest('[data-action="cancel"]');
    if (cancelBtn) {
      cancelBtn.disabled = true;
      try {
        await api(`/api/jobs/${encodeURIComponent(cancelBtn.dataset.id)}/cancel`, { method: "POST" });
        await pollJobs();
      } catch (err) {
        cancelBtn.disabled = false;
      }
    }
  });

  document.addEventListener("click", (ev) => {
    const playBtn = ev.target.closest("[data-play-path]");
    if (playBtn) {
      playTrack(playBtn.dataset.playPath);
    }
  });

  on("clear-jobs", "click", async () => {
    try {
      await api("/api/jobs/clear", { method: "POST" });
      await pollJobs();
    } catch (_err) {}
  });

  on("clear-errors", "click", async () => {
    try {
      await api("/api/jobs/clear-errors", { method: "POST" });
      await pollJobs();
    } catch (_err) {}
  });

  on("refresh-library", "click", async () => {
    await loadLibrary();
    await loadConfig();
  });

  on("library-filter", "input", renderLibrary);

  // Status filter dropdown (All / Matched / Not matched yet / Ignored).
  try {
    const saved = localStorage.getItem("bragi_lib_status_filter");
    if (saved && ["all", "matched", "unmatched", "ignored"].includes(saved)) {
      state.libraryStatusFilter = saved;
      if ($("library-status-filter")) $("library-status-filter").value = saved;
    }
  } catch (_err) {}
  on("library-status-filter", "change", (ev) => {
    state.libraryStatusFilter = ev.target.value;
    try { localStorage.setItem("bragi_lib_status_filter", state.libraryStatusFilter); } catch (_e) {}
    renderLibrary();
  });

  const audio = $("audio-player");
  if (audio) {
    audio.addEventListener("play", renderLibrary);
    audio.addEventListener("pause", renderLibrary);
    audio.addEventListener("ended", renderLibrary);
  }

  // Enrich entire library button
  on("enrich-btn", "click", () => submitEnrichment(null));

  // Metadata inspector modal events are handled by shared metadata-modal.js.
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      if (state.review.open) {
        // Never close mid-save via Esc; let save finish and show confirmation.
        if (!state.review.busyAction) closeReviewModal();
        return;
      }
      if (window.BragiMetadataModal && window.BragiMetadataModal.isOpen()) return;
      return;
    }
    // Keyboard shortcuts for reviewing proposals (A / Enter = accept, D = decline).
    if (!state.review.open || state.review.mode !== "proposal" || state.review.busyAction) return;
    const tag = document.activeElement && document.activeElement.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    const k = (ev.key || "").toLowerCase();
    if (k === "a" || ev.key === "Enter") {
      ev.preventDefault();
      acceptCurrentProposal();
    } else if (k === "d") {
      ev.preventDefault();
      declineCurrentProposal();
    } else if (k === "i") {
      ev.preventDefault();
      ignoreCurrentProposalSong();
    }
  });

  on("review-open-btn", "click", () => openReviewModal());
  on("review-close", "click", closeReviewModal);
  let reviewBackdropDown = false;
  on("review-modal", "mousedown", (ev) => {
    reviewBackdropDown = ev.target === $("review-modal");
  });
  on("review-modal", "click", (ev) => {
    const bothOutside = reviewBackdropDown && ev.target === $("review-modal");
    reviewBackdropDown = false;
    // Only close on a clean click starting AND ending on the backdrop (not text-select drags).
    if (bothOutside && !state.review.busyAction) closeReviewModal();
  });
  on("review-accept-all", "click", acceptAllProposals);

  on("review-body", "click", (ev) => {
    const btn = ev.target.closest("[data-review-action]");
    if (!btn || state.review.busyAction) return;
    const action = btn.dataset.reviewAction;
    if (action === "accept") acceptCurrentProposal();
    else if (action === "decline") declineCurrentProposal();
    else if (action === "manual") openManualSearch(currentProposalSongId(), true);
    else if (action === "manual-select") {
      const sel = $("review-pick-song");
      if (sel && sel.value) openManualSearch(sel.value, false);
    }
    else if (action === "back-to-proposal") {
      state.review.mode = "proposal";
      state.review.manualShellKey = "";
      renderReviewModal(true);
    } else if (action === "done-close") {
      closeReviewModal();
    } else if (action === "view-saved-metadata") {
      const path = state.review.lastMatchedPath;
      closeReviewModal();
      if (path) openMetadataModal(path);
    } else if (action === "manual-another") {
      const sel = $("done-pick-song");
      if (sel && sel.value) openManualSearch(sel.value, false);
    } else if (action === "manual-search") runManualSearch();
    else if (action === "ignore-song") ignoreCurrentProposalSong();
    else if (action === "ignore-manual-target") ignoreTargetSong(state.review.targetSongId);
    else if (action === "auto-suggest") runAutoSuggestForManualSong();
    else if (action === "manual-pick") applyManualCandidate(btn.dataset.source, btn.dataset.candidate);
    else if (action === "cancel-job" && state.activeEnrichJobObj) {
      api(`/api/v1/enrich/${encodeURIComponent(state.activeEnrichJobObj.id)}/cancel`, { method: "POST" })
        .then(() => pollEnrich()).catch(() => {});
    }
  });

  on("review-body", "keydown", (ev) => {
    if (ev.key === "Enter" && ev.target && ev.target.id === "manual-query-input") {
      ev.preventDefault();
      if (!state.review.busyAction) runManualSearch();
    }
  });

  document.addEventListener("click", async (ev) => {
    const singleBtn = ev.target.closest("[data-enrich-song]");
    if (singleBtn) {
      // Open edit-first manual search directly — never start an auto-enrich search on open.
      openManualSearch(singleBtn.dataset.enrichSong, false);
      return;
    }
    const cancelAllEnrichBtn = ev.target.closest("[data-enrich-cancel-all]");
    if (cancelAllEnrichBtn) {
      cancelAllEnrichBtn.disabled = true;
      try {
        await api("/api/v1/enrich/cancel-all", { method: "POST" });
      } finally {
        await pollEnrich();
      }
      return;
    }
    const cancelEnrichBtn = ev.target.closest("[data-enrich-cancel]");
    if (cancelEnrichBtn) {
      cancelEnrichBtn.disabled = true;
      try {
        await api(`/api/v1/enrich/${encodeURIComponent(cancelEnrichBtn.dataset.enrichCancel)}/cancel`, { method: "POST" });
        await pollEnrich();
      } catch (_err) {
        cancelEnrichBtn.disabled = false;
      }
    }
  });

  on("player-close", "click", () => {
    if (!audio) return;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    $("player-bar").hidden = true;
    document.body.classList.remove("player-open");
    state.currentPlayingPath = null;
    renderLibrary();
  });
}

// ------------------------------------------------------- Metadata enrichment

function enrichSources() {
  const list = [];
  if ($("enrich-src-deezer") && $("enrich-src-deezer").checked && !$("enrich-src-deezer").disabled) list.push("deezer");
  if ($("enrich-src-mb") && $("enrich-src-mb").checked && !$("enrich-src-mb").disabled) list.push("musicbrainz");
  if ($("enrich-src-discogs") && $("enrich-src-discogs").checked && !$("enrich-src-discogs").disabled) list.push("discogs");
  return list;
}

async function syncEnrichmentSources() {
  try {
    const options = await api("/api/v1/options");
    const enabled = options.enrichment_sources || {};
    for (const [source, id] of Object.entries({
      deezer: "enrich-src-deezer",
      musicbrainz: "enrich-src-mb",
      discogs: "enrich-src-discogs",
    })) {
      const input = $(id);
      if (!input) continue;
      const isEnabled = enabled[source] !== false;
      input.disabled = !isEnabled;
      if (!isEnabled) input.checked = false;
    }
  } catch (_err) {}
}

async function submitEnrichment(songIds) {
  const errBox = $("enrich-error");
  errBox.hidden = true;

  const sources = enrichSources();
  if (!sources.length) {
    errBox.textContent = "Select at least one enabled metadata source.";
    errBox.hidden = false;
    return;
  }

  const body = {
    sources,
    fetch_artwork: $("enrich-artwork") ? $("enrich-artwork").checked : true,
    overwrite: $("enrich-overwrite") ? $("enrich-overwrite").checked : false,
  };
  if (songIds) {
    body.song_ids = songIds;
    body.only_unenriched = false;
  } else {
    body.only_unenriched = $("enrich-only-unenriched") ? $("enrich-only-unenriched").checked : true;
  }

  const btn = $("enrich-btn");
  if (!songIds && btn) btn.disabled = true;
  // Review mode by default: proposals are shown for Accept / Decline before saving.
  body.apply = false;

  let submittedJob = null;
  try {
    submittedJob = await api("/api/v1/enrich", { method: "POST", body });
  } catch (err) {
    if (errBox) {
      errBox.textContent = err.message;
      errBox.hidden = false;
    }
  }
  await Promise.allSettled([pollEnrich(), pollProposals()]);
  if (submittedJob) {
    state.review.watchJobId = songIds && songIds.length === 1 ? submittedJob.id : null;
    state.review.watchSongId = songIds && songIds.length === 1 ? songIds[0] : null;
    openReviewModal();
  }
}

function updateTrackEnrichButtons() {
  // Per-track button opens edit-first manual search (no auto job queued); never lock it.
  document.querySelectorAll("[data-enrich-song]").forEach((btn) => {
    btn.disabled = false;
    btn.classList.remove("busy");
    btn.title = "Match metadata manually (edit search first)";
  });
}

async function pollEnrich() {
  if (state.pollInFlight.enrich) return;
  state.pollInFlight.enrich = true;
  try {
    const data = await api("/api/v1/enrich");
    state.activeEnrichJobs = data.active || 0;
    state.activeEnrichSongIds = new Set(data.active_song_ids || []);
    state.activeEnrichJobObj = (data.jobs || []).find((j) => j.status === "running" || j.status === "queued") || null;
    updateTrackEnrichButtons();
    const serialized = JSON.stringify(data.jobs);

    let justFinished = false;
    let watchedJobFinishedNoMatch = null;
    for (const job of data.jobs) {
      const prev = state.prevEnrichStatuses.get(job.id);
      if (prev && (prev === "running" || prev === "queued") && (job.status === "completed" || job.status === "cancelled")) {
        if (job.status === "completed") justFinished = true;
        if (job.id === state.review.watchJobId && job.unmatched_count > 0 && job.matched_count === 0) {
          watchedJobFinishedNoMatch = state.review.watchSongId;
          state.review.watchJobId = null;
        }
      }
      state.prevEnrichStatuses.set(job.id, job.status);
    }
    if (watchedJobFinishedNoMatch) {
      setTimeout(() => {
        if (state.review.open && state.review.proposals.length === 0 && state.review.mode === "proposal") {
          openManualSearch(watchedJobFinishedNoMatch, false);
        }
      }, 80);
    }

    if (serialized !== state.lastEnrichSerialized) {
      state.lastEnrichSerialized = serialized;
      renderEnrich(data.jobs);
    }

    if (justFinished) {
      loadLibrary();
    }
  } catch (_err) {
    // Retry on next tick.
  } finally {
    state.pollInFlight.enrich = false;
  }
}

function renderEnrich(jobs) {
  const box = $("enrich-status");
  if (!box) return;
  if (!jobs || !jobs.length) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  const activeJob = jobs.find((j) => j.status === "running" || j.status === "queued");
  const job = activeJob || jobs[0];
  const isActive = job.status === "running" || job.status === "queued";

  const labelMap = job.apply
    ? { queued: "Queued", running: "Applying", completed: "Finished", cancelled: "Cancelled", error: "Error" }
    : { queued: "Queued", running: "Searching", completed: "Ready to review", cancelled: "Cancelled", error: "Error" };
  const badgeClass = job.status === "running" ? "processing" : (job.status === "completed" ? "completed" : (job.status === "error" ? "error" : (job.status === "cancelled" ? "cancelled" : "queued")));

  const barFillClass = job.status === "running" ? "processing" : "";
  const pct = Math.min(100, Math.max(0, Number(job.progress) || 0));

  const resultsHtml = (job.results && job.results.length && !isActive)
    ? `<div class="enrich-results">` + [...job.results].reverse().slice(0, 8).map((r) => {
        let right = "";
        if (r.status === "matched") {
          right = `<span style="color:var(--green)">${esc(r.score)} · ${esc((r.sources || []).join(" + "))}</span>`;
        } else if (r.status === "error") {
          right = `<span style="color:var(--red)">Error</span>`;
        } else {
          right = `<span>Not matched</span>`;
        }
        return `<div class="enrich-result-row" title="${esc(r.error || r.title || "")}"><span class="r-title">${esc(r.title || r.song_id)}</span>${right}</div>`;
      }).join("") + `</div>`
    : "";

  const submitBtn = $("enrich-btn");
  if (submitBtn) {
    submitBtn.disabled = isActive;
    const labelSpan = submitBtn.querySelector("span");
    if (labelSpan) labelSpan.textContent = isActive ? "Enriching…" : "Enrich library";
    else submitBtn.textContent = isActive ? "Enriching…" : "Enrich library";
  }

  const emptyNote = job.total === 0
    ? `<div class="enrich-current" style="white-space:normal;">Nothing to enrich — the library is empty, or every song is already marked matched. Uncheck <strong>Skip songs already matched</strong> (or download a song first) and try again.</div>`
    : "";

  const activeButtons = isActive
    ? `<div style="display:flex;gap:6px;flex-shrink:0;">
         <button type="button" class="btn btn-ghost btn-sm" data-enrich-cancel="${esc(job.id)}">Cancel</button>
         <button type="button" class="btn btn-ghost btn-sm" data-enrich-cancel-all="1" title="Cancel all queued and running enrichment jobs">Cancel all</button>
       </div>`
    : "";

  box.hidden = false;
  box.innerHTML = `
    <div class="job-top">
      <div class="job-heading">
        <span class="badge ${badgeClass}">${esc(labelMap[job.status] || job.status)}</span>
        <span style="font-size:0.85rem;color:var(--muted)">${esc(job.processed)} / ${esc(job.total)} tracks</span>
      </div>
      ${activeButtons}
    </div>
    ${emptyNote}
    <div class="progress-track"><div class="progress-fill ${barFillClass}" style="width:${isActive ? pct : (job.status === "completed" ? 100 : pct)}%"></div></div>
    ${isActive ? `<div class="enrich-current">${job.current_title ? esc(job.current_step || "Working…") + " — " + esc(job.current_title) : esc(job.current_step || "Starting…")}</div>
    <div class="enrich-current" style="font-size:0.75rem;opacity:0.85;">Runs on the server (continues if you close this tab). Click Cancel all to stop.</div>` : ""}
    <div class="job-meta" style="margin-top:8px;">
      <span>${job.apply ? "Matched" : "Proposals found"}: <strong style="color:var(--green)">${esc(job.matched_count)}</strong></span>
      <span>Not found: ${esc(job.unmatched_count)}</span>
      ${job.skipped_count ? `<span title="Skipped because already matched">Skipped: ${esc(job.skipped_count)}</span>` : ""}
      <span>Errors: ${job.error_count ? `<strong style="color:var(--red)">${esc(job.error_count)}</strong>` : 0}</span>
    </div>
    ${resultsHtml}
  `;
}

// ------------------------------------------------- Metadata inspector modal

// Metadata inspector modal lives in static/metadata-modal.js (shared with /playlists).
function openMetadataModal(relPath) {
  if (window.BragiMetadataModal) window.BragiMetadataModal.open(relPath);
}

async function handleLibrarySongDeleted(relPath) {
  if (relPath && state.currentPlayingPath === relPath) {
    const audio = $("audio-player");
    if (audio) {
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    }
    $("player-bar").hidden = true;
    document.body.classList.remove("player-open");
    state.currentPlayingPath = null;
  }
  state.allFiles = (state.allFiles || []).filter((f) => f.path !== relPath);
  await Promise.allSettled([loadLibrary(), pollProposals()]);
}

// ------------------------------------------------ Review & manual match modal

function fmtShortDur(sec) {
  if (sec == null || Number.isNaN(Number(sec))) return null;
  const s = Math.max(0, Math.round(Number(sec)));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function sourceBadges(sources) {
  return (sources || []).map((s) => `<span class="source-badge ${esc(s)}">${esc(s)}</span>`).join(" ");
}

// Formatting helpers used by Review / manual match views (kept local to app.js so
// they never depend on the metadata modal IIFE scope).
function metaRow(label, html) {
  if (html === null || html === undefined || html === "") return "";
  return `<div class="meta-row"><span class="meta-label">${esc(label)}</span><span class="meta-value">${html}</span></div>`;
}

function plain(v) {
  if (v === null || v === undefined || v === "") return null;
  return esc(v);
}

function chips(arr) {
  if (!Array.isArray(arr) || !arr.length) return null;
  return `<div class="chip-list">${arr.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</div>`;
}

function yesNo(val) {
  if (val === null || val === undefined) return null;
  return val ? `<span style="color:var(--green);font-weight:600;">Yes</span>` : `<span style="color:var(--muted);">No</span>`;
}

function currentProposal() {
  return state.review.proposals && state.review.proposals.length ? state.review.proposals[0] : null;
}

function currentProposalSongId() {
  const p = currentProposal();
  return p ? p.song_id : state.review.targetSongId;
}

function buildManualQueryForSong(songId) {
  const p = state.review.proposals.find((x) => x.song_id === songId);
  const snap = p ? p.song_snapshot : null;
  const track = state.allFiles.find((f) => f.id === songId);
  const title = (snap && snap.title) || (track && track.title) || (track && basenameNoExt(track.name)) || "";
  const artist = (snap && snap.artist) || (track && track.artist) || "";
  return artist ? `${title} ${artist}` : title;
}

async function pollProposals() {
  if (state.pollInFlight.proposals) return;
  state.pollInFlight.proposals = true;
  try {
    const data = await api("/api/v1/enrich/proposals");
    state.review.proposals = data.proposals || [];
    const count = data.count || 0;
    const btn = $("review-open-btn");
    if (btn) {
      btn.hidden = count === 0;
      if ($("review-count")) $("review-count").textContent = count;
    }
    if (state.review.open && state.review.mode === "proposal") {
      renderReviewModal(false);
    }
  } catch (_err) {
    // Keep last known state.
  } finally {
    state.pollInFlight.proposals = false;
  }
}

function openReviewModal() {
  const modal = $("review-modal");
  if (!modal) return;
  state.review.open = true;
  state.review.mode = "proposal";
  state.review.lastKey = "";
  state.review.manualShellKey = "";
  modal.hidden = false;
  document.body.style.overflow = "hidden";
  renderReviewModal(true);
  Promise.allSettled([pollProposals(), pollEnrich()]).then(() => {
    if (state.review.open && state.review.mode === "proposal") renderReviewModal(true);
  });
}

function closeReviewModal() {
  state.review.open = false;
  state.review.mode = "proposal";
  state.review.busyAction = false;
  const modal = $("review-modal");
  if (modal) {
    modal.querySelectorAll("audio").forEach((a) => { try { a.pause(); } catch (_e) {} });
    modal.hidden = true;
  }
  document.body.style.overflow = "";
}

async function acceptCurrentProposal() {
  const cur = currentProposal();
  if (!cur || state.review.busyAction) return;
  state.review.busyAction = true;
  renderReviewModal(true);
  try {
    await api(`/api/v1/enrich/proposals/${encodeURIComponent(cur.id)}/accept`, { method: "POST" });
    await Promise.allSettled([pollProposals(), loadLibrary()]);
  } catch (err) {
    alert(`Could not apply match: ${err.message}`);
  } finally {
    state.review.busyAction = false;
    if (state.review.open) renderReviewModal(false);
  }
}

async function declineCurrentProposal() {
  const cur = currentProposal();
  if (!cur || state.review.busyAction) return;
  state.review.busyAction = true;
  renderReviewModal(true);
  try {
    await api(`/api/v1/enrich/proposals/${encodeURIComponent(cur.id)}/decline`, { method: "POST" });
    await pollProposals();
  } catch (err) {
    alert(`Could not decline match: ${err.message}`);
  } finally {
    state.review.busyAction = false;
    if (state.review.open) renderReviewModal(false);
  }
}

async function acceptAllProposals() {
  const count = state.review.proposals.length;
  if (!count || state.review.busyAction) return;
  if (!window.confirm(`Accept all ${count} remaining match proposal(s)?`)) return;
  state.review.busyAction = true;
  renderReviewModal(true);
  try {
    await api("/api/v1/enrich/proposals/accept-all", { method: "POST", body: {} });
    await Promise.allSettled([pollProposals(), loadLibrary()]);
  } catch (err) {
    alert(`Accept all failed: ${err.message}`);
  } finally {
    state.review.busyAction = false;
    if (state.review.open) renderReviewModal(false);
  }
}

function renderReviewModal(force = false) {
  const modal = $("review-modal");
  if (!modal || !state.review.open) return;
  const { mode, proposals } = state.review;
  const cur = mode === "proposal" ? currentProposal() : null;
  const job = state.activeEnrichJobObj;

  if (mode === "done") {
    const isIgn = state.review.doneKind === "ignored";
    $("review-modal-title").textContent = isIgn ? "Song ignored" : "Match saved";
    if ($("review-modal-sub")) $("review-modal-sub").textContent = isIgn
      ? "It will be skipped by automatic Enrich library runs."
      : "Metadata and cover art have been written to the song.";
    if ($("review-accept-all")) $("review-accept-all").hidden = true;
    if ($("review-queue-info")) $("review-queue-info").textContent = isIgn ? "Ignored" : "Saved ✓";
    renderManualSavedView();
    return;
  }

  $("review-modal-title").textContent = mode === "proposal" ? "Review matches" : "Manual match";
  const sub = $("review-modal-sub");
  const acceptAllBtn = $("review-accept-all");
  const info = $("review-queue-info");
  const savedNotice = state.review.lastManualSavedNote
    ? `<div class="meta-section" style="border-color:rgba(74,222,128,0.4);color:var(--green);margin-bottom:12px;">${esc(state.review.lastManualSavedNote)}</div>`
    : "";
  state.review.lastManualSavedNote = "";

  if (mode === "proposal") {
    sub.textContent = "Accept to save into metadata & MP3 tags, Decline to skip, or search manually.";
    if (acceptAllBtn) acceptAllBtn.hidden = proposals.length < 2;
    if (info) info.textContent = `${proposals.length} proposal(s) waiting${job ? ` · searching library (${job.processed}/${job.total})` : ""}`;

    const key = "proposal|" + (cur ? cur.id : "none") + "|" + JSON.stringify(cur ? cur.song_snapshot : null) +
      "|" + (job ? `${job.status}:${job.processed}:${job.current_step}` : "idle") + "|" + state.review.busyAction;
    if (!force && key === state.review.lastKey) return;
    state.review.lastKey = key;

    let html = "";
    if (cur) {
      const snap = cur.song_snapshot || {};
      const p = cur.proposal || {};
      const patch = p.patch || {};
      const scorePct = p.score != null ? Math.round(p.score * 100) : null;
      const scoreClass = p.score != null && p.score < 0.8 ? "score-pill mid" : "score-pill";
      const coverUrl = p.cover_urls && p.cover_urls.length ? p.cover_urls[0] : null;
      const ext = patch.external_ids || {};
      const prevAudio = patch.extra && patch.extra.deezer && patch.extra.deezer.preview;

      const curRows = [
        metaRow("Title", plain(snap.title)),
        metaRow("Artist", plain(snap.artist)),
        metaRow("Album", plain(snap.album)),
        metaRow("Year", plain(snap.year)),
        metaRow("Genres", chips(snap.genres)),
        metaRow("BPM", plain(snap.bpm)),
        metaRow("ISRC", plain(snap.isrc)),
        metaRow("Duration", fmtShortDur(snap.duration)),
        metaRow("Status", snap.matched ? `<span style="color:var(--green)">Already matched</span>` : "Not matched yet"),
      ].join("");

      const disp = p.display || {};
      const sugTitle = disp.title || patch.title || snap.title;
      const sugArtist = disp.artist || patch.artist || snap.artist;
      const sugRows = [
        metaRow("Title", `<strong>${plain(sugTitle)}</strong>`),
        metaRow("Artist", plain(sugArtist)),
        metaRow("Album", plain(patch.album || disp.album) || `<span class="muted-inline">—</span>`),
        metaRow("Release date", plain(patch.release_date)),
        metaRow("Genres", chips(patch.genres)),
        metaRow("BPM", plain(patch.bpm)),
        metaRow("ISRC", plain(patch.isrc)),
         ext.musicbrainz_recording ? metaRow("MusicBrainz", `<a href="https://musicbrainz.org/recording/${encodeURIComponent(ext.musicbrainz_recording)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">View recording ↗</a>`) : "",
         ext.deezer_track ? metaRow("Deezer", `<a href="https://www.deezer.com/track/${encodeURIComponent(ext.deezer_track)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">View track ↗</a>`) : "",
         ext.discogs_release ? metaRow("Discogs", `<a href="https://www.discogs.com/release/${encodeURIComponent(ext.discogs_release)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">View release ↗</a>`) : "",
      ].join("");

      html = `
        ${savedNotice}
        <div class="review-compare">
          <div class="compare-card">
            <div class="compare-head"><span class="compare-label">Current metadata</span></div>
            ${curRows}
          </div>
          <div class="compare-card suggested">
            <div class="compare-head">
              <span class="compare-label">Suggested match</span>
              ${scorePct != null ? `<span class="${scoreClass}">${scorePct}% match</span>` : ""}
            </div>
            <div style="margin-bottom:10px;">${sourceBadges(p.sources)}${p.provenance && p.provenance.strategy ? `<span class="muted-inline" style="font-size:0.75rem;margin-left:6px;">(${esc(p.provenance.strategy)})</span>` : ""}</div>
            ${p.provenance && p.provenance.queries_tried && p.provenance.queries_tried.length ? `<details class="job-notes" style="margin-bottom:8px;"><summary>Queries tried</summary><ul>${p.provenance.queries_tried.map((q) => `<li style="word-break:break-all;">${esc(q)}</li>`).join("")}</ul></details>` : ""}
            ${coverUrl ? `<img class="cover-preview" src="${esc(coverUrl)}" alt="Suggested cover" onerror="this.remove()">` : ""}
            ${sugRows}
            ${prevAudio ? `<div class="muted-inline" style="margin-top:10px;">Preview suggested audio (30s):</div><audio class="preview-audio" controls preload="none" src="${esc(prevAudio)}"></audio>` : ""}
          </div>
        </div>
        ${"title" in patch ? "" : `<div class="muted-inline" style="margin-top:10px;font-size:0.78rem;">Note: <strong>Overwrite title &amp; artist</strong> is off, so Accept keeps your current title/artist and fills in the album, genres, BPM, ISRC, IDs, and cover art shown above. Check that option in the Enrich card to also replace title &amp; artist.</div>`}
        <div class="review-actions">
          <button type="button" class="btn btn-accept" data-review-action="accept" ${state.review.busyAction ? "disabled" : ""}>✓ Accept</button>
          <button type="button" class="btn btn-decline" data-review-action="decline" ${state.review.busyAction ? "disabled" : ""}>✕ Decline</button>
          <button type="button" class="btn btn-ghost" data-review-action="manual" ${state.review.busyAction ? "disabled" : ""}>Search manually…</button>
          <button type="button" class="btn btn-ghost" data-review-action="ignore-song" ${state.review.busyAction ? "disabled" : ""} title="Skip this song on future Enrich library runs">Ignore</button>
          <span class="review-hint">Shortcuts: A / Enter = accept · D = decline · I = ignore</span>
        </div>`;
      $("review-body").innerHTML = html;
      return;
    }

    if (job) {
      const pct = Math.min(100, Math.max(0, Number(job.progress) || 0));
      $("review-body").innerHTML = `
        <div class="empty" style="text-align:left;padding:22px;">
          <div style="font-weight:600;font-size:1rem;margin-bottom:6px;">Searching metadata services for matches…</div>
          <div class="muted-inline">Proposals will appear here automatically as they are found. ${esc(job.processed)} / ${esc(job.total)} songs checked so far.</div>
          <div class="progress-track" style="margin-top:12px;"><div class="progress-fill processing" style="width:${pct}%"></div></div>
          ${job.current_title ? `<div class="enrich-current">${esc(job.current_step || "")} — ${esc(job.current_title)}</div>` : ""}
          <div style="margin-top:14px;"><button type="button" class="btn btn-ghost btn-sm" data-review-action="cancel-job">Stop searching</button></div>
        </div>`;
      return;
    }

    const songOptions = (state.allFiles || []).map((f) =>
      `<option value="${esc(f.id || "")}">${esc((f.title || f.name) + (f.artist ? " — " + f.artist : ""))}</option>`
    ).join("");
    $("review-body").innerHTML = `
      <div class="empty" style="text-align:left;padding:22px;">
        <div style="font-weight:600;color:var(--text);margin-bottom:6px;">No match proposals waiting for review.</div>
        <div class="muted-inline">Press <strong>Enrich library</strong> to search and review new suggestions, or manually match any song below:</div>
        ${songOptions ? `
          <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap;">
            <select id="review-pick-song" style="flex:1;min-width:200px;">${songOptions}</select>
            <button type="button" class="btn btn-outline-accent btn-sm" data-review-action="manual-select">Manual match</button>
          </div>` : '<div class="muted-inline" style="margin-top:10px;">Library is empty — download some songs first.</div>'}
      </div>`;
    return;
  }

  // Manual mode: never rebuild an already-rendered shell so late async completions / polls
  // can never wipe the search input or the loaded results list.
  const manualKey = `manual|${state.review.targetSongId}`;
  if (state.review.manualShellKey === manualKey) return;
  state.review.manualShellKey = manualKey;
  const sid = state.review.targetSongId;
  const track = (state.allFiles || []).find((f) => f.id === sid);
  const proposal = (state.review.proposals || []).find((p) => p.song_id === sid);
  const proposalDuration = proposal && proposal.song_snapshot ? proposal.song_snapshot.duration : null;
  const targetDuration = proposalDuration != null ? proposalDuration : (track && track.duration);
  const durationLabel = fmtShortDur(targetDuration);
  const label = track ? (track.title || track.name) + (track.artist ? " — " + track.artist : "") : sid;

  sub.textContent = "Search enabled metadata services and pick the right track to apply.";
  if (acceptAllBtn) acceptAllBtn.hidden = true;
  if (info) info.textContent = `Target: ${label}`;

  $("review-body").innerHTML = `
    <div style="margin-bottom:12px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;"><button type="button" class="btn btn-ghost btn-sm" data-review-action="back-to-proposal">&#8592; Back to review queue</button><button type="button" class="btn btn-ghost btn-sm" data-review-action="ignore-manual-target" title="Skip this song on future Enrich library runs">Ignore this song</button></div>
     <div class="muted-inline" style="margin-bottom:10px;">Matching: <strong style="color:var(--text)">${esc(label)}</strong>${durationLabel ? ` · Current track duration: <strong>${esc(durationLabel)}</strong>` : ""} · Sources: ${esc(enrichSources().join(" + ") || "none")}</div>
    <div class="manual-search-bar">
      <input type="text" id="manual-query-input" value="${esc(state.review.query)}" placeholder="Search artist, song title, album…" autocomplete="off">
      <button type="button" class="btn btn-primary" id="manual-search-btn" data-review-action="manual-search">Search</button>
      <button type="button" class="btn btn-outline-accent" data-review-action="auto-suggest" title="Optionally search enabled services for an automatic suggestion">Auto-suggest</button>
    </div>
    <div id="manual-warnings"></div>
    <div id="manual-results"><div class="muted-inline">Review or edit the search terms above, then click <strong>Search</strong> (or press Enter) to find candidates. Nothing has been searched yet.</div></div>`;
}

function openManualSearch(songId, cameFromProposal, autoSearch = false) {
  if (!songId) return;
  state.review.targetSongId = songId;
  state.review.mode = "manual";
  state.review.query = buildManualQueryForSong(songId);
  state.review.cameFromProposal = !!cameFromProposal;
  state.review.warnings = [];
  state.review.manualShellKey = "";

  const modal = $("review-modal");
  if (modal && modal.hidden) {
    state.review.open = true;
    modal.hidden = false;
    document.body.style.overflow = "hidden";
  }
  renderReviewModal(true);
  const inp = $("manual-query-input");
  if (inp) {
    inp.focus();
    inp.select(); // select prefilled text so user can immediately type or edit it first
  }
  if (autoSearch) runManualSearch();
}

async function runManualSearch() {
  const inp = $("manual-query-input");
  if (inp) state.review.query = inp.value.trim();
  const query = state.review.query;
  const resBox = $("manual-results");
  if (!resBox) return;
  if (!query) {
    resBox.innerHTML = `<div class="form-error">Enter a search query first.</div>`;
    return;
  }

  const sources = enrichSources();
  if (!sources.length) {
    resBox.innerHTML = `<div class="form-error">Select at least one enabled metadata source in the Enrich card.</div>`;
    return;
  }

  const searchBtn = $("manual-search-btn");
  if (searchBtn) searchBtn.disabled = true;
  resBox.innerHTML = `<div class="muted-inline">Searching ${esc(sources.join(" & "))}…</div>`;
  const warnBox = $("manual-warnings");
  if (warnBox) warnBox.innerHTML = "";

  try {
    const data = await api("/api/v1/enrich/search", {
      method: "POST",
      body: { query, sources, limit: 10 },
    });
    const candidates = data.candidates || [];
    if (warnBox && data.warnings && data.warnings.length) {
      warnBox.innerHTML = `<div class="form-error">${data.warnings.map((w) => esc(w)).join("<br>")}</div>`;
    }
    if (!candidates.length) {
      resBox.innerHTML = `<div class="empty">No candidates found — try a shorter or different query.</div>`;
      return;
    }
    resBox.innerHTML = candidates.map((c) => {
      const initial = esc(((c.title || "?").trim()[0] || "?").toUpperCase());
      const thumb = `<div class="cand-thumb">${initial}${c.thumbnail ? `<img src="${esc(c.thumbnail)}" alt="" style="width:100%;height:100%;object-fit:cover;border-radius:7px;" onerror="this.remove()">` : ""}</div>`;
      const subParts = [c.artist, c.album, c.year, fmtShortDur(c.duration)].filter((x) => x !== null && x !== undefined && x !== "").map(String).join(" · ");
      const scoreTxt = c.score != null ? `${Math.round(c.score * 100)}%` : "";
      const link = c.url && c.url.startsWith("http") ? `<a href="${esc(c.url)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);font-size:0.78rem;">View ↗</a>` : "";
      const genreChips = Array.isArray(c.genres) && c.genres.length
        ? `<div class="cand-genres" title="Genres">${c.genres.map((g) => `<span class="chip">${esc(g)}</span>`).join("")}</div>`
        : "";
      return `
        <div class="candidate-item" data-candidate-source="${esc(c.source)}" data-candidate-id="${esc(c.candidate_id)}">
          ${thumb}
          <div class="cand-info">
            <div class="cand-meta-top">${sourceBadges([c.source])}${scoreTxt ? `<span class="muted-inline">${esc(scoreTxt)}</span>` : ""}${link}</div>
            <div class="cand-title">${esc(c.title || "Untitled")}</div>
            <div class="cand-sub">${esc(subParts)}</div>
            ${genreChips}
          </div>
          <button type="button" class="btn btn-accept btn-sm" data-review-action="manual-pick" data-source="${esc(c.source)}" data-candidate="${esc(c.candidate_id)}">Use this match</button>
        </div>`;
    }).join("");
  } catch (err) {
    resBox.innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
  } finally {
    if (searchBtn) searchBtn.disabled = false;
  }
}

async function ignoreCurrentProposalSong() {
  const cur = currentProposal();
  if (!cur || state.review.busyAction) return;
  await ignoreTargetSong(cur.song_id, false);
}

async function ignoreTargetSong(songId, fromManual = true) {
  if (!songId || state.review.busyAction) return;
  state.review.busyAction = true;
  try {
    const updated = await api(`/api/v1/songs/${encodeURIComponent(songId)}/ignore`, {
      method: "POST",
      body: { ignored: true },
    });
    await Promise.allSettled([pollProposals(), loadLibrary()]);
    state.review.busyAction = false;
    if (state.review.open) {
      state.review.manualShellKey = "";
      if (fromManual) {
        if (state.review.proposals.length > 0) {
          state.review.mode = "proposal";
          state.review.lastManualSavedNote = "⊘ Song ignored — skipped by future Enrich library runs. Next proposal ready.";
          renderReviewModal(true);
        } else {
          state.review.lastMatchedSong = updated;
          state.review.lastMatchedPath = updated && updated.audio ? updated.audio.path : null;
          state.review.doneKind = "ignored";
          state.review.mode = "done";
          renderReviewModal(true);
        }
      } else {
        state.review.mode = "proposal";
        renderReviewModal(true);
      }
    }
  } catch (err) {
    state.review.busyAction = false;
    alert(`Could not ignore song: ${err.message}`);
  }
}

function renderManualSavedView() {
  const body = $("review-body");
  if (!body || !state.review.open) return;
  const isIgn = state.review.doneKind === "ignored";
  const s = state.review.lastMatchedSong || {};
  const songOptions = (state.allFiles || [])
    .map((f) => `<option value="${esc(f.id || "")}">${esc((f.title || f.name) + (f.artist ? " — " + f.artist : ""))}</option>`)
    .join("");
  body.innerHTML = `
    <div class="meta-section" style="border-color:${isIgn ? "rgba(242,184,75,0.45)" : "rgba(74,222,128,0.45)"};padding:20px;text-align:center;">
      <div style="font-size:2rem;color:${isIgn ? "var(--accent)" : "var(--green)"};line-height:1;margin-bottom:8px;">${isIgn ? "⊘" : "✓"}</div>
      <div style="font-size:1.05rem;font-weight:700;margin-bottom:6px;">${isIgn ? "Ignored for auto-enrich" : "Saved &amp; marked as matched"}</div>
      <div class="muted-inline">${isIgn
        ? "Future Enrich library runs will skip this song. You can still match it manually anytime, or unignore it from its metadata pop-up (using the Ignored ✓ button)."
        : "Sidecar JSON, MP3 tags, cover art, and the green ✓ Matched badge are updated."}</div>
    </div>
    <div class="compare-card" style="margin-top:12px;">
      ${metaRow("Title", plain(s.title))}
      ${metaRow("Artist", plain(s.artist))}
      ${metaRow("Album", plain(s.album))}
      ${metaRow("Year", plain(s.year))}
      ${metaRow("ISRC", plain(s.isrc))}
      ${metaRow("BPM", plain(s.bpm))}
      ${metaRow("Matched", yesNo(s.library ? s.library.matched : true))}
    </div>
    <div class="review-actions" style="justify-content:center;">
      <button type="button" class="btn btn-accept" data-review-action="done-close">Done</button>
      <button type="button" class="btn btn-ghost" data-review-action="view-saved-metadata">View saved metadata</button>
    </div>
    ${songOptions ? `
      <div style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border);display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <span class="muted-inline">Manually match another song:</span>
        <select id="done-pick-song" style="flex:1;min-width:180px;">${songOptions}</select>
        <button type="button" class="btn btn-outline-accent btn-sm" data-review-action="manual-another">Search matches</button>
      </div>` : ""}`;
}

async function runAutoSuggestForManualSong() {
  const sid = state.review.targetSongId;
  if (!sid || state.review.busyAction) return;
  state.review.busyAction = true;
  const resBox = $("manual-results");
  if (resBox) resBox.innerHTML = `<div class="muted-inline">Running automatic match lookup for this song…</div>`;
  try {
    const job = await api("/api/v1/enrich", {
      method: "POST",
      body: {
        song_ids: [sid],
        sources: enrichSources(),
        apply: false,
        overwrite: $("enrich-overwrite") ? $("enrich-overwrite").checked : false,
        fetch_artwork: true,
      },
    });
    state.review.watchJobId = job.id;
    state.review.watchSongId = sid;
    state.review.mode = "proposal";
    state.review.manualShellKey = "";
    state.review.lastKey = "";
    state.review.busyAction = false;
    renderReviewModal(true);
    await pollEnrich();
  } catch (err) {
    state.review.busyAction = false;
    if (resBox) resBox.innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
  }
}

async function applyManualCandidate(source, candidateId) {
  const sid = state.review.targetSongId;
  if (!sid || !source || !candidateId || state.review.busyAction) return;
  state.review.busyAction = true;
  const resBox = $("manual-results");
  if (resBox) {
    resBox.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    resBox.insertAdjacentHTML(
      "afterbegin",
      `<div class="empty" id="manual-saving-note" style="margin-bottom:10px;color:var(--accent);">Saving match &amp; downloading cover art… (this can take a few seconds)</div>`
    );
  }
  const closeBtn = $("review-close");
  if (closeBtn) closeBtn.title = "Saving in progress…";

  try {
    const updated = await api(`/api/v1/songs/${encodeURIComponent(sid)}/match`, {
      method: "POST",
      body: { source, candidate_id: candidateId, fetch_artwork: true },
    });
    await Promise.allSettled([pollProposals(), loadLibrary()]);
    state.review.busyAction = false;
    if (closeBtn) closeBtn.title = "Close (Esc) — remaining proposals are kept";

    // Never auto-close the popup: show an explicit confirmation screen with a Done button,
    // or continue to the next pending proposal.
    state.review.lastMatchedSong = updated;
    state.review.lastMatchedPath = updated && updated.audio ? updated.audio.path : null;
    if (state.review.open) {
      if (state.review.proposals.length > 0) {
        state.review.mode = "proposal";
        state.review.manualShellKey = "";
        state.review.lastManualSavedNote = `✓ Manually matched "${updated.title || ""}" — next proposal ready for review.`;
        renderReviewModal(true);
      } else {
        state.review.doneKind = "matched";
        state.review.mode = "done";
        renderReviewModal(true);
      }
    }
  } catch (err) {
    state.review.busyAction = false;
    if (closeBtn) closeBtn.title = "Close (Esc)";
    if (resBox) {
      const note = $("manual-saving-note");
      if (note) note.remove();
      resBox.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      resBox.insertAdjacentHTML("afterbegin", `<div class="form-error" style="margin-bottom:10px;">${esc(err.message)}</div>`);
    }
  }
}

// Non-overlapping adaptive polling: 1s while downloads/enrichment are active, 4s when idle.
// Polls only read job status — they never start enrichment jobs.
async function pollTick() {
  await Promise.allSettled([pollJobs(), pollEnrich(), pollProposals()]);
  const busy = state.activeDownloadJobs > 0 || state.activeEnrichJobs > 0 || state.review.open;
  state.jobsTimer = setTimeout(pollTick, busy ? 1000 : 4000);
}

document.addEventListener("DOMContentLoaded", () => {
  if (window.BragiMetadataModal) {
    window.BragiMetadataModal.init({
      getTrack: (relPath) => (state.allFiles || []).find((f) => f.path === relPath) || null,
      onManualMatch: (songId) => openManualSearch(songId, false),
      onDeleted: (relPath) => handleLibrarySongDeleted(relPath),
      onChanged: () => Promise.allSettled([loadLibrary(), pollProposals()]),
    });
  }
  bindEvents();
  loadConfig();
  syncEnrichmentSources();
  pollTick();
  loadLibrary();
  setInterval(() => { loadConfig(); syncEnrichmentSources(); }, 30000);
});
