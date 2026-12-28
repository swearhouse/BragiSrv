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
  metadataModal: { open: false, song: null, tab: "overview" },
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
  const query = $("library-filter").value.trim().toLowerCase();
  const filtered = query
    ? state.allFiles.filter((f) =>
        f.path.toLowerCase().includes(query) ||
        String(f.title || "").toLowerCase().includes(query) ||
        String(f.artist || "").toLowerCase().includes(query)
      )
    : state.allFiles;

  const summary = $("library-summary");
  const filterNote = query ? ` of ${state.allFiles.length}` : "";
  summary.textContent = `${filtered.length}${filterNote} track${state.allFiles.length === 1 && !query ? "" : "s"} · ${formatBytes(state.totalSize)} total`;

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
          <div class="track-name-row"><button type="button" class="track-title-btn" title="Click to view metadata — ${esc(displayTitle)}" data-info-path="${esc(path)}">${esc(displayTitle)}</button>${matchedBadge}</div>
          <div class="track-sub" title="${esc(f.name)}">${folder ? esc(folder) + " · " : ""}${esc(subLine)}</div>
        </div>
        ${f.id ? `<button type="button" class="track-enrich" title="Enrich metadata from MusicBrainz & Deezer" aria-label="Enrich ${esc(displayTitle)}" data-enrich-song="${esc(f.id)}">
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
  on("metadata-modal", "click", (ev) => {
    if (ev.target === $("metadata-modal")) closeMetadataModal();
  });
  document.querySelectorAll("[data-meta-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.metadataModal.tab = btn.dataset.metaTab;
      renderMetadataModal();
    });
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.metadataModal.open) closeMetadataModal();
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
      if (state.activeEnrichSongIds.has(singleBtn.dataset.enrichSong)) return;
      singleBtn.disabled = true;
      singleBtn.classList.add("busy");
      await submitEnrichment([singleBtn.dataset.enrichSong]);
      await pollEnrich();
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
  try {
    await api("/api/v1/enrich", { method: "POST", body });
  } catch (err) {
    if (errBox) {
      errBox.textContent = err.message;
      errBox.hidden = false;
    }
  }
  await pollEnrich();
}

function updateTrackEnrichButtons() {
  const activeSet = state.activeEnrichSongIds || new Set();
  document.querySelectorAll("[data-enrich-song]").forEach((btn) => {
    const busy = activeSet.has(btn.dataset.enrichSong);
    btn.disabled = busy;
    btn.classList.toggle("busy", busy);
    btn.title = busy ? "Enrichment in progress for this track…" : "Enrich metadata from MusicBrainz & Deezer";
  });
}

async function pollEnrich() {
  try {
    const data = await api("/api/v1/enrich");
    state.activeEnrichJobs = data.active || 0;
    state.activeEnrichSongIds = new Set(data.active_song_ids || []);
    updateTrackEnrichButtons();
    const serialized = JSON.stringify(data.jobs);

    let justFinished = false;
    for (const job of data.jobs) {
      const prev = state.prevEnrichStatuses.get(job.id);
      if (prev && (prev === "running" || prev === "queued") && job.status === "completed") {
        justFinished = true;
      }
      state.prevEnrichStatuses.set(job.id, job.status);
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

  const labelMap = { queued: "Queued", running: "Enriching", completed: "Finished", cancelled: "Cancelled", error: "Error" };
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
      <span>Matched: <strong style="color:var(--green)">${esc(job.matched_count)}</strong></span>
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

  modal.hidden = false;
  document.body.style.overflow = "hidden";

  $("modal-song-title").textContent = track && track.title ? track.title : basenameNoExt(relPath);
  $("modal-song-sub").textContent = "Loading saved metadata…";
  $("modal-cover").innerHTML = DEFAULT_COVER_SVG;
  $("metadata-copy").disabled = true;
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
    renderMetadataModal();
  } catch (err) {
    if (!state.metadataModal.open) return;
    $("metadata-body").innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
  }
}

function closeMetadataModal() {
  state.metadataModal.open = false;
  state.metadataModal.song = null;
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
  if (state.metadataModal.tab === "json") {
    body.innerHTML = `<pre class="meta-code" style="max-height:none;">${esc(JSON.stringify(song, null, 2))}</pre>`;
  } else {
    body.innerHTML = renderMetadataOverview(song);
  }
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

// Non-overlapping adaptive polling: 1s while downloads/enrichment are active, 4s when idle.
// Polls only read job status — they never start enrichment jobs.
async function pollTick() {
  await Promise.allSettled([pollJobs(), pollEnrich()]);
  const busy = state.activeDownloadJobs > 0 || state.activeEnrichJobs > 0;
  state.jobsTimer = setTimeout(pollTick, busy ? 1000 : 4000);
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadConfig();
  pollTick();
  loadLibrary();
  setInterval(loadConfig, 30000);
});
