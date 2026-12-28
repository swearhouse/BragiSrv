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
  metadataModal: { open: false, song: null, tab: "overview", confirmingDelete: false, deleting: false },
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
  const res = await fetch(url, opts);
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
    case "completed": return "Added to share";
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

    const cancelBtn = isActive
      ? `<button type="button" class="btn btn-ghost btn-sm" data-action="cancel" data-id="${esc(job.id)}">Cancel</button>`
      : "";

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
      subline = `${job.files.length} track${job.files.length === 1 ? "" : "s"} on the share`;
    } else if (job.status === "cancelled") {
      subline = "Cancelled by user";
    } else if (job.status === "error") {
      subline = job.files && job.files.length
        ? `${job.files.length} file(s) saved before failure`
        : "Download failed — see details below";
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
          ${cancelBtn}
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
      const srcText = f.match_sources && f.match_sources.length ? f.match_sources.join(" + ") : "MusicBrainz / Deezer";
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

  // Event delegation for per-song enrich and enrichment job cancel buttons
  on("metadata-close", "click", closeMetadataModal);
  on("metadata-copy", "click", copyMetadataJson);
  let metaBackdropDown = false;
  on("metadata-modal", "mousedown", (ev) => {
    metaBackdropDown = ev.target === $("metadata-modal");
  });
  on("metadata-modal", "click", (ev) => {
    const bothOutside = metaBackdropDown && ev.target === $("metadata-modal");
    metaBackdropDown = false;
    if (bothOutside) closeMetadataModal();
  });
  document.querySelectorAll("[data-meta-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.metadataModal.deleting) return;
      state.metadataModal.confirmingDelete = false;
      state.metadataModal.tab = btn.dataset.metaTab;
      renderMetadataModal();
    });
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      if (state.review.open) {
        // Never close mid-save via Esc; let save finish and show confirmation.
        if (!state.review.busyAction) closeReviewModal();
        return;
      }
      if (state.metadataModal.open) {
        if (state.metadataModal.deleting) return;
        if (state.metadataModal.confirmingDelete) {
          state.metadataModal.confirmingDelete = false;
          renderMetadataModal();
        } else {
          closeMetadataModal();
        }
      }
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

  on("metadata-match-btn", "click", () => {
    if (state.metadataModal.song) {
      const sid = state.metadataModal.song.id;
      closeMetadataModal();
      openManualSearch(sid, false);
    }
  });

  on("metadata-ignore-btn", "click", toggleMetadataIgnore);

  on("metadata-delete-btn", "click", () => {
    if (!state.metadataModal.song || state.metadataModal.deleting) return;
    state.metadataModal.confirmingDelete = true;
    renderMetadataModal();
  });

  on("metadata-body", "click", (ev) => {
    const btn = ev.target.closest("[data-delete-action]");
    if (!btn || state.metadataModal.deleting) return;
    if (btn.dataset.deleteAction === "cancel-delete") {
      state.metadataModal.confirmingDelete = false;
      renderMetadataModal();
    } else if (btn.dataset.deleteAction === "confirm-delete") {
      deleteCurrentSong();
    }
  });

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
    const infoBtn = ev.target.closest("[data-info-path]");
    if (infoBtn) {
      openMetadataModal(infoBtn.dataset.infoPath);
      return;
    }
    const rescanBtn = ev.target.closest("[data-rescan-for-modal]");
    if (rescanBtn) {
      rescanBtn.disabled = true;
      rescanBtn.textContent = "Scanning…";
      try {
        await api("/api/v1/library/scan", { method: "POST", body: {} });
      } catch (_err) {}
      openMetadataModal(rescanBtn.dataset.rescanForModal);
      return;
    }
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
  if ($("enrich-src-deezer") && $("enrich-src-deezer").checked) list.push("deezer");
  if ($("enrich-src-mb") && $("enrich-src-mb").checked) list.push("musicbrainz");
  return list;
}

async function submitEnrichment(songIds) {
  const errBox = $("enrich-error");
  errBox.hidden = true;

  const sources = enrichSources();
  if (!sources.length) {
    errBox.textContent = "Select at least one source (Deezer or MusicBrainz).";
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

const DEFAULT_COVER_SVG = `<svg viewBox="0 0 24 24" width="28" height="28"><path d="M9 18V5l12-2v13M9 9l12-2" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><circle cx="6" cy="18" r="3" fill="none" stroke="currentColor" stroke-width="1.8"/><circle cx="18" cy="16" r="3" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>`;

async function openMetadataModal(relPath) {
  const modal = $("metadata-modal");
  if (!modal) return;
  const track = state.allFiles.find((f) => f.path === relPath);

  state.metadataModal.open = true;
  state.metadataModal.song = null;
  state.metadataModal.tab = "overview";
  state.metadataModal.confirmingDelete = false;
  state.metadataModal.deleting = false;

  modal.hidden = false;
  document.body.style.overflow = "hidden";

  $("modal-song-title").textContent = track && track.title ? track.title : basenameNoExt(relPath);
  $("modal-song-sub").textContent = "Loading saved metadata…";
  $("modal-cover").innerHTML = DEFAULT_COVER_SVG;
  $("metadata-copy").disabled = true;
  if ($("metadata-match-btn")) $("metadata-match-btn").disabled = true;
  if ($("metadata-delete-btn")) $("metadata-delete-btn").disabled = true;
  if ($("metadata-ignore-btn")) $("metadata-ignore-btn").disabled = true;
  $("metadata-body").innerHTML = `<div class="muted-inline">Loading metadata…</div>`;
  document.querySelectorAll("[data-meta-tab]").forEach((b) => b.classList.toggle("active", b.dataset.metaTab === "overview"));

  try {
    let songId = track && track.id ? track.id : null;
    if (!songId) {
      const q = await api(`/api/v1/songs?q=${encodeURIComponent(relPath)}&limit=100`);
      const match = (q.songs || []).find((s) => s.audio && s.audio.path === relPath);
      if (match) songId = match.id;
    }

    if (!songId) {
      $("modal-song-sub").textContent = relPath;
      $("metadata-body").innerHTML = `
        <div class="empty" style="text-align:left;">
          This audio file is not in the metadata index yet.<br>
          <button type="button" class="btn btn-outline-accent btn-sm" style="margin-top:10px;" data-rescan-for-modal="${esc(relPath)}">Scan music folder &amp; load metadata</button>
        </div>`;
      return;
    }

    const song = await api(`/api/v1/songs/${encodeURIComponent(songId)}`);
    // Ignore response if user closed modal before fetch completed.
    if (!state.metadataModal.open) return;
    state.metadataModal.song = song;
    $("metadata-copy").disabled = false;
    if ($("metadata-delete-btn")) $("metadata-delete-btn").disabled = !song.id;
    if ($("metadata-ignore-btn")) $("metadata-ignore-btn").disabled = !song.id;
    renderMetadataModal();
  } catch (err) {
    if (!state.metadataModal.open) return;
    $("metadata-body").innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
  }
}

function closeMetadataModal() {
  state.metadataModal.open = false;
  state.metadataModal.song = null;
  state.metadataModal.confirmingDelete = false;
  const modal = $("metadata-modal");
  if (modal) modal.hidden = true;
  document.body.style.overflow = "";
}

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

function fmtDurationSec(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return null;
  const s = Number(sec);
  const m = Math.floor(s / 60);
  const rem = (s % 60).toFixed(1).padStart(4, "0");
  return `${m}:${rem} (${s.toFixed(1)}s)`;
}

function fmtIso(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  return esc(d.toLocaleString());
}

function fmtStars(r) {
  if (!r) return null;
  return esc("★".repeat(r) + "☆".repeat(Math.max(0, 5 - r))) + ` (${r}/5)`;
}

function safeLink(url, label) {
  if (!url || typeof url !== "string" || !url.startsWith("http")) return null;
  return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">${esc(label || url)}</a>`;
}

function renderKvTree(obj, depth = 0) {
  if (obj === null || obj === undefined) return `<span class="muted-inline">null</span>`;
  if (typeof obj !== "object") return `<span class="kv-val">${esc(String(obj))}</span>`;
  const entries = Object.entries(obj);
  if (!entries.length) return `<span class="muted-inline">${Array.isArray(obj) ? "[]" : "{}"} (empty)</span>`;
  if (depth >= 5) {
    return `<pre class="meta-code">${esc(JSON.stringify(obj, null, 2))}</pre>`;
  }

  let html = `<div class="kv-tree">`;
  for (const [k, v] of entries) {
    if (v !== null && typeof v === "object" && Object.keys(v).length > 0 && !(Array.isArray(v) && v.every((x) => typeof x !== "object"))) {
      html += `<details><summary>${esc(k)} <span style="opacity:0.65">(${Array.isArray(v) ? v.length + " items" : "object"})</span></summary><div style="padding-left:12px;border-left:1px solid var(--border);margin:4px 0 6px;">${renderKvTree(v, depth + 1)}</div></details>`;
    } else {
      const valText = typeof v === "object" && v !== null ? JSON.stringify(v) : (v === null ? "null" : String(v));
      html += `<div class="kv-entry"><span class="kv-key">${esc(k)}</span><span class="kv-val">${esc(valText)}</span></div>`;
    }
  }
  return html + `</div>`;
}

function renderMetadataOverview(song) {
  const a = song.audio || {};
  const art = song.artwork || {};
  const lib = song.library || {};
  const src = song.source || {};
  const pb = song.playback || {};
  const lyr = song.lyrics || {};

  const matchLabel = lib.matched
    ? `<span style="color:var(--green);font-weight:600;">✓ Matched</span>`
    : `<span style="color:var(--muted);">Not matched</span>`;

  const sections = [];

  sections.push(`<section class="meta-section">
    <h3>Song tags</h3>
    ${metaRow("Title", plain(song.title))}
    ${metaRow("Artist", plain(song.artist))}
    ${metaRow("Artists", chips(song.artists))}
    ${metaRow("Album", plain(song.album))}
    ${metaRow("Album artist", plain(song.album_artist))}
    ${metaRow("Track #", plain(song.track_number))}
    ${metaRow("Disc #", plain(song.disc_number))}
    ${metaRow("Genres", chips(song.genres))}
    ${metaRow("User tags", chips(song.tags))}
    ${metaRow("Mood", chips(song.mood))}
    ${metaRow("Release date", plain(song.release_date))}
    ${metaRow("Year", plain(song.year))}
    ${metaRow("BPM", plain(song.bpm))}
    ${metaRow("Musical key", plain(song.musical_key))}
    ${metaRow("Language", plain(song.language))}
    ${metaRow("ISRC", plain(song.isrc))}
    ${metaRow("Song UUID", `<span class="kv-val">${esc(song.id)}</span>`)}
  </section>`);

  sections.push(`<section class="meta-section">
    <h3>Audio &amp; file</h3>
    ${metaRow("Relative path", `<span class="kv-val">${esc(a.path)}</span>`)}
    ${metaRow("Format / codec", plain(`${a.container || ""} / ${a.codec || ""}`))}
    ${metaRow("Duration", fmtDurationSec(a.duration))}
    ${metaRow("Bitrate", a.bitrate ? `${Math.round(a.bitrate / 1000)} kbps` : null)}
    ${metaRow("Sample rate", a.sample_rate ? `${esc(a.sample_rate)} Hz` : null)}
    ${metaRow("Channels", plain(a.channels))}
    ${metaRow("File size", formatBytes(a.size_bytes))}
    ${metaRow("Lossless", yesNo(a.lossless))}
    ${metaRow("ReplayGain gain", a.replaygain_track_gain_db != null ? `${a.replaygain_track_gain_db} dB` : null)}
    ${metaRow("Embedded cover", yesNo(art.embedded))}
    ${art.mime_type ? metaRow("Cover MIME", plain(art.mime_type)) : ""}
    ${metaRow("Stream URL", a.stream_url ? `<a href="${esc(a.stream_url)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">${esc(a.stream_url)}</a>` : null)}
  </section>`);

  sections.push(`<section class="meta-section">
    <h3>Library &amp; matching</h3>
    ${metaRow("Matched", matchLabel)}
    ${lib.matched ? metaRow("Match sources", chips(lib.match_sources) || plain("enrichment")) : ""}
    ${lib.matched ? metaRow("Matched at", fmtIso(lib.matched_at)) : ""}
    ${metaRow("Rating", fmtStars(lib.rating))}
    ${metaRow("Favorite", yesNo(lib.favorite))}
    ${metaRow("Play count", plain(lib.play_count))}
    ${metaRow("Skip count", plain(lib.skip_count))}
    ${metaRow("Last played", fmtIso(lib.last_played_at))}
    ${metaRow("Date added", fmtIso(lib.date_added))}
    ${lib.notes ? metaRow("Notes", plain(lib.notes)) : ""}
    ${metaRow("Trim start", pb.trim_start_ms ? `${pb.trim_start_ms} ms` : "0 ms")}
    ${metaRow("Trim end", pb.trim_end_ms != null ? `${pb.trim_end_ms} ms` : "Play to end")}
  </section>`);

  // Lyrics section
  const hasPlain = lyr.plain && lyr.plain.trim();
  const synced = Array.isArray(lyr.synced) ? lyr.synced : [];
  if (hasPlain || synced.length) {
    let lHtml = "";
    if (hasPlain) {
      lHtml += `<div style="margin-bottom:10px;"><div class="muted-inline" style="margin-bottom:5px;">Plain lyrics</div><pre class="meta-code" style="max-height:180px;">${esc(lyr.plain)}</pre></div>`;
    }
    if (synced.length) {
      const lrcLines = synced.map((line) => {
        const ms = Math.max(0, Number(line.time_ms) || 0);
        const mm = String(Math.floor(ms / 60000)).padStart(2, "0");
        const ss = String(Math.floor((ms % 60000) / 1000)).padStart(2, "0");
        const cs = String(Math.floor((ms % 1000) / 10)).padStart(2, "0");
        return `[${mm}:${ss}.${cs}] ${line.text || ""}`;
      }).join("\n");
      lHtml += `<div><div class="muted-inline" style="margin-bottom:5px;">Synced lyrics (${synced.length} lines, LRC format)</div><pre class="meta-code" style="max-height:200px;">${esc(lrcLines)}</pre></div>`;
    }
    sections.push(`<section class="meta-section full-span"><h3>Lyrics</h3>${lHtml}</section>`);
  }

  // Source section
  const hasSource = src.provider || src.id || src.url || src.title;
  if (hasSource) {
    sections.push(`<section class="meta-section full-span">
      <h3>Source (YouTube / origin)</h3>
      <div class="meta-grid" style="gap: 6px 38px;">
        <div>
          ${metaRow("Provider", plain(src.provider))}
          ${metaRow("Source ID", plain(src.id))}
          ${metaRow("URL", safeLink(src.url, src.url) || plain(src.url))}
          ${metaRow("Original title", plain(src.title))}
        </div>
        <div>
          ${metaRow("Channel", safeLink(src.channel_url, src.channel) || plain(src.channel))}
          ${metaRow("Upload date", plain(src.upload_date))}
          ${metaRow("Source duration", src.duration != null ? `${Number(src.duration).toFixed(1)}s` : null)}
          ${metaRow("Categories", chips(src.categories))}
          ${metaRow("Source tags", chips(src.tags))}
        </div>
      </div>
      ${src.description ? `<details style="margin-top:10px;"><summary class="muted-inline" style="cursor:pointer;">Show full description (${src.description.length} chars)</summary><pre class="meta-code" style="margin-top:8px;max-height:220px;">${esc(src.description)}</pre></details>` : ""}
    </section>`);
  }

  // External IDs and credits
  sections.push(`<section class="meta-section">
    <h3>External IDs</h3>
    ${renderKvTree(song.external_ids || {})}
  </section>`);
  sections.push(`<section class="meta-section">
    <h3>Credits</h3>
    ${renderKvTree(song.credits || {})}
  </section>`);

  sections.push(`<section class="meta-section full-span">
    <h3>Extra &amp; enrichment metadata (extra)</h3>
    ${renderKvTree(song.extra || {})}
  </section>`);

  return `<div class="meta-grid">${sections.join("")}</div>`;
}

function renderMetadataModal() {
  const song = state.metadataModal.song;
  const modal = $("metadata-modal");
  if (!modal || !song || modal.hidden) return;

  $("modal-song-title").textContent = song.title || (song.audio && song.audio.filename) || "Song";
  const subParts = [song.artist, song.album].filter(Boolean);
  $("modal-song-sub").textContent = subParts.length ? subParts.join(" · ") : (song.audio && song.audio.path) || "";

  const coverEl = $("modal-cover");
  if (song.artwork && song.artwork.url) {
    coverEl.innerHTML = `<img src="${esc(song.artwork.url)}" alt="Album cover" onerror="this.style.display='none'">`;
  } else {
    coverEl.innerHTML = DEFAULT_COVER_SVG;
  }

  document.querySelectorAll("[data-meta-tab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.metaTab === state.metadataModal.tab);
  });

  const body = $("metadata-body");
  if ($("metadata-ignore-btn")) {
    const ign = !!(song.library && song.library.enrich_ignored);
    $("metadata-ignore-btn").textContent = ign ? "Ignored ✓" : "Ignore enrich";
    $("metadata-ignore-btn").classList.toggle("active-ignore", ign);
    $("metadata-ignore-btn").disabled = state.metadataModal.deleting;
  }
  if ($("metadata-match-btn")) $("metadata-match-btn").disabled = false;
  if ($("metadata-delete-btn")) {
    $("metadata-delete-btn").disabled = state.metadataModal.deleting;
    $("metadata-delete-btn").textContent = "Delete…";
  }

  if (state.metadataModal.confirmingDelete) {
    const a = song.audio || {};
    const sidecarName = `${a.filename || "file"}.json`;
    body.innerHTML = `
      <div class="delete-warn-card">
        <h3>Permanently delete song and its metadata?</h3>
        <p class="muted-inline" style="margin:0;">This permanently deletes the files from your music share (NFS). This cannot be undone.</p>
        <div class="delete-file-list">
          <div>• Audio file: <strong style="color:#fca5a5;">${esc(a.path || a.filename)}</strong></div>
          <div>• Metadata file: <strong style="color:#fca5a5;">${esc(sidecarName)}</strong> (next to audio)</div>
        </div>
        <div class="muted-inline" style="margin-bottom:14px;">
          Also removes embedded tags/cover art (inside the MP3), removes the song from <strong>all playlists</strong>, updates <code>bragi-catalog.json</code>, and clears any pending review proposals for it.
        </div>
        <div id="delete-error" class="form-error" hidden></div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;">
          <button type="button" class="btn btn-danger-solid" id="confirm-delete-btn" data-delete-action="confirm-delete" ${state.metadataModal.deleting ? "disabled" : ""}>${state.metadataModal.deleting ? "Deleting…" : "Delete permanently"}</button>
          <button type="button" class="btn btn-ghost" data-delete-action="cancel-delete" ${state.metadataModal.deleting ? "disabled" : ""}>Cancel</button>
        </div>
      </div>`;
    return;
  }

  if (state.metadataModal.tab === "json") {
    body.innerHTML = `<pre class="meta-code" style="max-height:none;">${esc(JSON.stringify(song, null, 2))}</pre>`;
  } else {
    body.innerHTML = renderMetadataOverview(song);
  }
}

async function toggleMetadataIgnore() {
  const song = state.metadataModal.song;
  if (!song || !song.id || state.metadataModal.deleting) return;
  const btn = $("metadata-ignore-btn");
  if (btn) btn.disabled = true;
  try {
    const curIgnored = !!(song.library && song.library.enrich_ignored);
    const updated = await api(`/api/v1/songs/${encodeURIComponent(song.id)}/ignore`, {
      method: "POST",
      body: { ignored: !curIgnored },
    });
    state.metadataModal.song = updated;
    state.metadataModal.confirmingDelete = false;
    renderMetadataModal();
    await Promise.allSettled([loadLibrary(), pollProposals()]);
    showToast(updated.library && updated.library.enrich_ignored
      ? "Song ignored — skipped on future Enrich library runs."
      : "Song unignored — included in Enrich library runs again.");
  } catch (err) {
    showToast(`Could not update ignore setting: ${err.message}`, "error");
  } finally {
    if (state.metadataModal.open && $("metadata-ignore-btn")) $("metadata-ignore-btn").disabled = false;
  }
}

async function deleteCurrentSong() {
  const song = state.metadataModal.song;
  if (!song || !song.id || state.metadataModal.deleting) return;
  state.metadataModal.deleting = true;
  renderMetadataModal();

  try {
    const res = await api(`/api/v1/songs/${encodeURIComponent(song.id)}?delete_audio=true`, {
      method: "DELETE",
    });
    const relPath = song.audio ? song.audio.path : null;
    const title = song.title || relPath;

    // If this track is currently playing in the bottom player, stop and clear it.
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

    closeMetadataModal();
    state.allFiles = (state.allFiles || []).filter((f) => f.path !== relPath);
    await Promise.allSettled([loadLibrary(), pollProposals()]);

    const warnings = res.warnings || [];
    if (warnings.length) {
      showToast(`Deleted audio file, but ${warnings.join("; ")}`, "warn");
    } else {
      showToast(`Deleted "${title}" and its metadata permanently.`);
    }
  } catch (err) {
    state.metadataModal.deleting = false;
    if (state.metadataModal.open && state.metadataModal.confirmingDelete) {
      renderMetadataModal();
      const errBox = $("delete-error");
      if (errBox) {
        errBox.textContent = err.message;
        errBox.hidden = false;
      }
    } else {
      showToast(`Could not delete song: ${err.message}`, "error");
    }
  }
}

function showToast(message, kind = "ok") {
  const old = $("bragi-toast");
  if (old) old.remove();
  const el = document.createElement("div");
  el.id = "bragi-toast";
  el.className = `toast ${kind === "ok" ? "" : kind}`;
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => { if (el.parentNode) el.remove(); }, 4500);
}

async function copyMetadataJson() {
  const song = state.metadataModal.song;
  const btn = $("metadata-copy");
  if (!song || !btn) return;
  const text = JSON.stringify(song, null, 2);
  let ok = false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (_err) {
    ok = false;
  }
  if (!ok) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand("copy");
      ta.remove();
    } catch (_err) {
      ok = false;
    }
  }
  btn.textContent = ok ? "Copied!" : "Copy failed";
  setTimeout(() => { btn.textContent = "Copy JSON"; }, 1600);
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
          <div style="font-weight:600;font-size:1rem;margin-bottom:6px;">Searching Deezer &amp; MusicBrainz for matches…</div>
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
  const label = track ? (track.title || track.name) + (track.artist ? " — " + track.artist : "") : sid;

  sub.textContent = "Search MusicBrainz & Deezer and pick the right track to apply.";
  if (acceptAllBtn) acceptAllBtn.hidden = true;
  if (info) info.textContent = `Target: ${label}`;

  $("review-body").innerHTML = `
    <div style="margin-bottom:12px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;"><button type="button" class="btn btn-ghost btn-sm" data-review-action="back-to-proposal">&#8592; Back to review queue</button><button type="button" class="btn btn-ghost btn-sm" data-review-action="ignore-manual-target" title="Skip this song on future Enrich library runs">Ignore this song</button></div>
    <div class="muted-inline" style="margin-bottom:10px;">Matching: <strong style="color:var(--text)">${esc(label)}</strong> · Sources: ${esc(enrichSources().join(" + ") || "none")}</div>
    <div class="manual-search-bar">
      <input type="text" id="manual-query-input" value="${esc(state.review.query)}" placeholder="Search artist, song title, album…" autocomplete="off">
      <button type="button" class="btn btn-primary" id="manual-search-btn" data-review-action="manual-search">Search</button>
      <button type="button" class="btn btn-outline-accent" data-review-action="auto-suggest" title="Optionally run an automatic MusicBrainz/Deezer match and review its suggestion">Auto-suggest</button>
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
    resBox.innerHTML = `<div class="form-error">Select Deezer or MusicBrainz in the Enrich card first.</div>`;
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
      return `
        <div class="candidate-item">
          ${thumb}
          <div class="cand-info">
            <div class="cand-meta-top">${sourceBadges([c.source])}${scoreTxt ? `<span class="muted-inline">${esc(scoreTxt)}</span>` : ""}${link}</div>
            <div class="cand-title">${esc(c.title || "Untitled")}</div>
            <div class="cand-sub">${esc(subParts)}</div>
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
  bindEvents();
  loadConfig();
  pollTick();
  loadLibrary();
  setInterval(loadConfig, 30000);
});
