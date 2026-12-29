"use strict";

/**
 * Shared metadata inspector modal (used on both Library / and /playlists).
 * Self-contained IIFE — exposes only window.BragiMetadataModal so it never clashes
 * with page-specific globals. Requires the _metadata_modal.html Jinja partial.
 */
(function () {
  const state = {
    metadataModal: { open: false, song: null, tab: "overview", confirmingDelete: false, deleting: false, replaceJob: null, replaceJobId: null, replaceSubmitting: false, replaceError: null, replaceUrlDraft: "", replaceFormat: "mp3", replaceQuality: "320" },
  };
  let hooks = {
    onManualMatch: null,
    onDeleted: null,
    onChanged: null,
    showManualMatch: true,
  };
  let eventsBound = false;
  let replacePollTimer = null;
  let replacePollToken = 0;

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
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    const decimals = i === 0 ? 0 : n >= 100 ? 0 : 1;
    return `${n.toFixed(decimals)} ${units[i]}`;
  }

  function basenameNoExt(relPath) {
    const name = String(relPath || "").split("/").pop() || "";
    const idx = name.lastIndexOf(".");
    return idx > 0 ? name.slice(0, idx) : name;
  }

  async function api(url, options = {}) {
    const opts = { headers: {}, ...options };
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, opts);
    let data = null;
    try { data = await res.json(); } catch (_err) {}
    if (!res.ok) {
      throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

const DEFAULT_COVER_SVG = `<svg viewBox="0 0 24 24" width="28" height="28"><path d="M9 18V5l12-2v13M9 9l12-2" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><circle cx="6" cy="18" r="3" fill="none" stroke="currentColor" stroke-width="1.8"/><circle cx="18" cy="16" r="3" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>`;

async function openMetadataModal(relPath) {
  const modal = $("metadata-modal");
  if (!modal) return;
  const track = (typeof hooks.getTrack === "function" ? hooks.getTrack(relPath) : null) || null;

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
    stopReplacePolling();
    state.metadataModal.replaceJob = null;
    state.metadataModal.replaceJobId = null;
    state.metadataModal.replaceSubmitting = false;
    state.metadataModal.replaceError = null;
    state.metadataModal.replaceUrlDraft = "";
    state.metadataModal.replaceFormat = "mp3";
    state.metadataModal.replaceQuality = "320";
    $("metadata-copy").disabled = false;
    if ($("metadata-delete-btn")) $("metadata-delete-btn").disabled = !song.id;
    if ($("metadata-ignore-btn")) $("metadata-ignore-btn").disabled = !song.id;
    renderMetadataModal();
    resumeActiveReplacementIfAny(song.id);
  } catch (err) {
    if (!state.metadataModal.open) return;
    $("metadata-body").innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
  }
}

function closeMetadataModal() {
  stopReplacePolling();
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
  if ($("metadata-match-btn")) {
    $("metadata-match-btn").disabled = false;
    $("metadata-match-btn").style.display = (hooks.showManualMatch === false || typeof hooks.onManualMatch !== "function") ? "none" : "";
  }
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
  } else if (state.metadataModal.tab === "replace") {
    body.innerHTML = renderReplaceTab(song);
  } else {
    body.innerHTML = renderMetadataOverview(song);
  }
}

// ---------------------------------------------------------- Replace audio from YouTube

function isReplaceActive(job) {
  return Boolean(job && (job.status === "queued" || job.status === "downloading" || job.status === "processing"));
}

function fmtKbpsShort(bps) {
  return bps ? `${Math.round(Number(bps) / 1000)} kbps` : "unknown bitrate";
}

function fmtDurShort(sec) {
  if (sec == null || Number.isNaN(Number(sec))) return "";
  const s = Math.max(0, Math.round(Number(sec)));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function renderReplaceTab(song) {
  const a = song.audio || {};
  const bps = a.bitrate;
  const low = Boolean(bps && Number(bps) < 192000);
  const brText = fmtKbpsShort(bps);
  const fmtLabel = String(a.codec || a.container || "audio").toUpperCase();
  const dur = fmtDurShort(a.duration);
  const activeJob = isReplaceActive(state.metadataModal.replaceJob);
  const active = activeJob || state.metadataModal.replaceSubmitting;
  const fmt = state.metadataModal.replaceFormat || "mp3";

  return `
    <div class="replace-current-card">
      <div class="replace-current-row">
        <span class="muted-inline">Current audio</span>
        <strong class="${low ? "replace-low-br" : ""}">${esc(brText)}${low ? " (low bitrate)" : ""}</strong>
        <span class="pill">${esc(fmtLabel)}</span>
        ${dur ? `<span class="muted-inline">${esc(dur)}</span>` : ""}
        ${a.size_bytes ? `<span class="muted-inline">${esc(formatBytes(a.size_bytes))}</span>` : ""}
      </div>
      <div class="muted-inline" style="margin-top:4px;font-size:0.78rem;word-break:break-all;">${esc(a.filename || a.path || "")}</div>
    </div>

    <div class="field" style="margin-bottom:10px;">
      <label for="replace-url-input">YouTube link to replace this song's audio</label>
      <input type="url" id="replace-url-input" placeholder="https://www.youtube.com/watch?v=..." value="${esc(state.metadataModal.replaceUrlDraft || "")}" autocomplete="off" spellcheck="false" ${active ? "disabled" : ""}>
    </div>
    <div class="replace-form-grid">
      <div class="field">
        <label for="replace-format-select">Audio format</label>
        <select id="replace-format-select" ${active ? "disabled" : ""}>
          <option value="mp3" ${fmt === "mp3" ? "selected" : ""}>MP3 (recommended)</option>
          <option value="m4a" ${fmt === "m4a" ? "selected" : ""}>M4A (AAC)</option>
          <option value="best" ${fmt === "best" ? "selected" : ""}>Original audio (no re-encode)</option>
        </select>
      </div>
      <div class="field">
        <label for="replace-quality-select">Target bitrate</label>
        <select id="replace-quality-select" ${(active || fmt === "best") ? "disabled" : ""}>
          ${["320", "256", "192", "128"].map((q) => `<option value="${q}" ${(state.metadataModal.replaceQuality || "320") === q ? "selected" : ""}>${q} kbps</option>`).join("")}
        </select>
      </div>
    </div>

    <div id="replace-form-error" class="form-error" style="margin-top:10px;" ${state.metadataModal.replaceError ? "" : "hidden"}>${esc(state.metadataModal.replaceError || "")}</div>

    <div style="margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <button type="button" id="replace-submit-btn" class="btn btn-primary" ${active ? "disabled" : ""}>${state.metadataModal.replaceSubmitting ? "Starting…" : (activeJob ? "Replacement in progress…" : "Replace audio from YouTube")}</button>
      <span class="muted-inline" style="font-size:0.8rem;">Default: MP3 at 320 kbps for highest quality.</span>
    </div>

    <ul class="replace-notes muted-inline">
      <li><strong>Keeps everything except the audio:</strong> title, artist, album, cover art, lyrics, tags, ratings, play counts, song ID and all playlist memberships stay unchanged.</li>
      <li><strong>Safe until finished:</strong> your current audio file is only replaced once the new download succeeds. If it fails or is cancelled, the original file stays untouched.</li>
      <li>Saved to the same filename (only the extension changes if you pick a different format). Closing this window does not cancel the download.</li>
    </ul>

    <div id="replace-progress-area" style="margin-top:14px;">${renderReplaceProgressHtml()}</div>`;
}

function renderReplaceProgressHtml() {
  const job = state.metadataModal.replaceJob;
  if (!job) return "";
  const active = isReplaceActive(job);
  const pct = Math.min(100, Math.max(0, Number(job.progress) || 0));
  let statusLine = "";
  let extra = "";

  if (job.status === "queued") {
    statusLine = "Queued — waiting for a download worker…";
    extra = `<div class="progress-track"><div class="progress-fill" style="width:4%"></div></div>`;
  } else if (job.status === "downloading") {
    const speed = job.speed ? `${formatBytes(job.speed)}/s` : "";
    const eta = job.eta != null ? `ETA ${job.eta}s` : "";
    statusLine = `Downloading replacement: ${pct.toFixed(0)}%${speed ? " · " + esc(speed) : ""}${eta ? " · " + esc(eta) : ""}`;
    extra = `<div class="progress-track"><div class="progress-fill" style="width:${pct.toFixed(1)}%"></div></div>`;
  } else if (job.status === "processing") {
    statusLine = "Converting audio and applying your saved metadata…";
    extra = `<div class="progress-track"><div class="progress-fill processing" style="width:100%"></div></div>`;
  } else if (job.status === "completed") {
    const oldBr = job.old_bitrate != null ? job.old_bitrate : null;
    const s = state.metadataModal.song;
    const newBr = job.new_bitrate != null ? job.new_bitrate : (s && s.audio ? s.audio.bitrate : null);
    statusLine = `<strong style="color:var(--green);">Replaced!</strong> Bitrate: ${esc(fmtKbpsShort(oldBr))} → ${esc(fmtKbpsShort(newBr))}`;
    const srcUrl = s && s.audio
      ? `${s.audio.stream_url || "/media/" + String(s.audio.path).split("/").map(encodeURIComponent).join("/")}?v=${encodeURIComponent(String(s.audio.mtime || ""))}`
      : "";
    extra = `
      ${srcUrl ? `<audio controls preload="metadata" src="${esc(srcUrl)}" style="width:100%;margin-top:10px;height:38px;"></audio>` : ""}
      <div class="muted-inline" style="margin-top:6px;font-size:0.8rem;">Metadata, cover art and playlist memberships were kept. Your upgraded song is ready.</div>`;
  } else if (job.status === "error") {
    statusLine = `<strong style="color:var(--red);">Replacement failed.</strong>`;
    extra = `<div class="form-error" style="margin-top:8px;">${esc(job.error || "Download failed.")}</div>`;
  } else if (job.status === "cancelled") {
    statusLine = `<span class="muted-inline">Replacement cancelled — your original audio file was not changed.</span>`;
  }

  const cancelHtml = active
    ? `<button type="button" id="replace-cancel-btn" class="btn btn-ghost btn-sm">Cancel download</button>`
    : "";
  return `
    <div class="replace-status-box${job.status === "completed" ? " completed" : ""}" data-job-status="${esc(job.status)}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
        <div style="font-size:0.88rem;">${statusLine}</div>
        ${cancelHtml}
      </div>
      <div class="muted-inline" style="font-size:0.76rem;margin-top:4px;word-break:break-all;">Source: ${esc(job.url || "")}</div>
      ${extra}
    </div>`;
}

function updateReplaceProgressUi() {
  if (!state.metadataModal.open || state.metadataModal.tab !== "replace" || state.metadataModal.confirmingDelete) return;
  const area = $("replace-progress-area");
  if (area) area.innerHTML = renderReplaceProgressHtml();

  const activeJob = isReplaceActive(state.metadataModal.replaceJob);
  const active = activeJob || state.metadataModal.replaceSubmitting;
  const btn = $("replace-submit-btn");
  if (btn) {
    btn.disabled = active;
    btn.textContent = state.metadataModal.replaceSubmitting ? "Starting…" : (activeJob ? "Replacement in progress…" : "Replace audio from YouTube");
  }
  const urlInput = $("replace-url-input");
  if (urlInput) urlInput.disabled = active;
  const fmtSel = $("replace-format-select");
  if (fmtSel) fmtSel.disabled = active;
  const qSel = $("replace-quality-select");
  if (qSel) qSel.disabled = active || (state.metadataModal.replaceFormat || "mp3") === "best";

  const errBox = $("replace-form-error");
  if (errBox) {
    errBox.textContent = state.metadataModal.replaceError || "";
    errBox.hidden = !state.metadataModal.replaceError;
  }
}

function stopReplacePolling() {
  if (replacePollTimer) {
    clearInterval(replacePollTimer);
    replacePollTimer = null;
  }
  replacePollToken++;
}

function startReplacePolling(songId, jobId) {
  stopReplacePolling();
  const token = replacePollToken;
  state.metadataModal.replaceJobId = jobId;

  const tick = async () => {
    if (
      token !== replacePollToken
      || !state.metadataModal.open
      || !state.metadataModal.song
      || state.metadataModal.song.id !== songId
      || state.metadataModal.replaceJobId !== jobId
    ) {
      return;
    }
    try {
      const data = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
      const job = data && data.job;
      if (!job || token !== replacePollToken) return;
      state.metadataModal.replaceJob = job;

      if (!isReplaceActive(job)) {
        stopReplacePolling();
        if (job.status === "completed") {
          try {
            const fresh = await api(`/api/v1/songs/${encodeURIComponent(songId)}`);
            if (state.metadataModal.open && state.metadataModal.song && state.metadataModal.song.id === songId) {
              state.metadataModal.song = fresh;
              renderMetadataModal();
            }
            if (typeof hooks.onChanged === "function") await hooks.onChanged(fresh);
          } catch (_err) {
            updateReplaceProgressUi();
          }
          showToast("Audio replaced from YouTube — metadata, cover art and playlists kept.");
        } else {
          updateReplaceProgressUi();
        }
        return;
      }
      updateReplaceProgressUi();
    } catch (_err) {
      // Transient poll error; next tick retries.
    }
  };

  tick();
  replacePollTimer = setInterval(tick, 1200);
}

async function resumeActiveReplacementIfAny(songId) {
  try {
    const data = await api("/api/jobs");
    if (!state.metadataModal.open || !state.metadataModal.song || state.metadataModal.song.id !== songId) return;
    const jobs = (data && data.jobs) || [];
    const activeJob = jobs.find((j) => j.kind === "replace" && j.replace_song_id === songId && isReplaceActive(j));
    if (activeJob) {
      state.metadataModal.replaceJob = activeJob;
      state.metadataModal.replaceJobId = activeJob.id;
      if (state.metadataModal.tab === "replace") renderMetadataModal();
      startReplacePolling(songId, activeJob.id);
    }
  } catch (_err) {}
}

async function startReplacement() {
  const song = state.metadataModal.song;
  if (!song || !song.id || state.metadataModal.replaceSubmitting || isReplaceActive(state.metadataModal.replaceJob)) return;
  const url = String(state.metadataModal.replaceUrlDraft || "").trim();
  if (!url) {
    state.metadataModal.replaceError = "Paste a YouTube link first.";
    updateReplaceProgressUi();
    return;
  }
  state.metadataModal.replaceError = null;
  state.metadataModal.replaceSubmitting = true;
  state.metadataModal.replaceJob = null;
  updateReplaceProgressUi();
  try {
    const data = await api(`/api/v1/songs/${encodeURIComponent(song.id)}/replace-audio`, {
      method: "POST",
      body: {
        url,
        format: state.metadataModal.replaceFormat || "mp3",
        quality: state.metadataModal.replaceQuality || "320",
      },
    });
    state.metadataModal.replaceSubmitting = false;
    state.metadataModal.replaceJob = data.job;
    state.metadataModal.replaceJobId = data.job.id;
    updateReplaceProgressUi();
    startReplacePolling(song.id, data.job.id);
  } catch (err) {
    state.metadataModal.replaceSubmitting = false;
    state.metadataModal.replaceError = err.message;
    updateReplaceProgressUi();
  }
}

async function cancelReplacement() {
  const job = state.metadataModal.replaceJob;
  if (!job || !isReplaceActive(job)) return;
  try {
    await api(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
  } catch (err) {
    showToast(err.message, "error");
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
    if (typeof hooks.onChanged === "function") await hooks.onChanged(updated);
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

    closeMetadataModal();
    if (typeof hooks.onDeleted === "function") {
      await hooks.onDeleted(relPath, song, res);
    }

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


  function bindModalEvents() {
    if (eventsBound) return;
    eventsBound = true;

    $("metadata-close").addEventListener("click", closeMetadataModal);
    $("metadata-copy").addEventListener("click", copyMetadataJson);

    let metaBackdropDown = false;
    const modalEl = $("metadata-modal");
    modalEl.addEventListener("mousedown", (ev) => {
      metaBackdropDown = ev.target === modalEl;
    });
    modalEl.addEventListener("click", (ev) => {
      const bothOutside = metaBackdropDown && ev.target === modalEl;
      metaBackdropDown = false;
      if (bothOutside && !state.metadataModal.deleting) closeMetadataModal();
    });

    modalEl.querySelectorAll("[data-meta-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (state.metadataModal.deleting) return;
        state.metadataModal.confirmingDelete = false;
        state.metadataModal.tab = btn.dataset.metaTab;
        renderMetadataModal();
      });
    });

    $("metadata-match-btn").addEventListener("click", () => {
      if (!state.metadataModal.song || state.metadataModal.deleting) return;
      if (typeof hooks.onManualMatch !== "function") return;
      const sid = state.metadataModal.song.id;
      closeMetadataModal();
      hooks.onManualMatch(sid);
    });

    $("metadata-ignore-btn").addEventListener("click", toggleMetadataIgnore);

    $("metadata-delete-btn").addEventListener("click", () => {
      if (!state.metadataModal.song || state.metadataModal.deleting) return;
      state.metadataModal.confirmingDelete = true;
      renderMetadataModal();
    });

    $("metadata-body").addEventListener("click", async (ev) => {
      if (ev.target.closest("#replace-submit-btn")) {
        await startReplacement();
        return;
      }
      if (ev.target.closest("#replace-cancel-btn")) {
        await cancelReplacement();
        return;
      }

      const rescanBtn = ev.target.closest("[data-rescan-for-modal]");
      if (rescanBtn && !state.metadataModal.deleting) {
        rescanBtn.disabled = true;
        rescanBtn.textContent = "Scanning…";
        try { await api("/api/v1/library/scan", { method: "POST", body: {} }); } catch (_err) {}
        openMetadataModal(rescanBtn.dataset.rescanForModal);
        return;
      }

      const btn = ev.target.closest("[data-delete-action]");
      if (!btn || state.metadataModal.deleting) return;
      if (btn.dataset.deleteAction === "cancel-delete") {
        state.metadataModal.confirmingDelete = false;
        renderMetadataModal();
      } else if (btn.dataset.deleteAction === "confirm-delete") {
        deleteCurrentSong();
      }
    });

    $("metadata-body").addEventListener("input", (ev) => {
      if (ev.target && ev.target.id === "replace-url-input") {
        state.metadataModal.replaceUrlDraft = ev.target.value;
        if (state.metadataModal.replaceError) {
          state.metadataModal.replaceError = null;
          const errBox = $("replace-form-error");
          if (errBox) errBox.hidden = true;
        }
      }
    });

    $("metadata-body").addEventListener("change", (ev) => {
      const id = ev.target && ev.target.id;
      if (id === "replace-format-select") {
        state.metadataModal.replaceFormat = ev.target.value;
        updateReplaceProgressUi();
      } else if (id === "replace-quality-select") {
        state.metadataModal.replaceQuality = ev.target.value;
      } else if (id === "replace-url-input") {
        state.metadataModal.replaceUrlDraft = ev.target.value;
      }
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape" || !state.metadataModal.open) return;
      if (state.metadataModal.deleting) return;
      if (state.metadataModal.confirmingDelete) {
        state.metadataModal.confirmingDelete = false;
        renderMetadataModal();
      } else {
        closeMetadataModal();
      }
    });

    // Clicking any element carrying data-info-path on either page opens this same modal.
    document.addEventListener("click", (ev) => {
      const infoEl = ev.target.closest("[data-info-path]");
      if (!infoEl) return;
      openMetadataModal(infoEl.dataset.infoPath);
    });
  }

  window.BragiMetadataModal = {
    init(options = {}) {
      hooks = Object.assign(hooks, options);
      bindModalEvents();
    },
    open(relPath) {
      return openMetadataModal(relPath);
    },
    close() {
      closeMetadataModal();
    },
    isOpen() {
      return state.metadataModal.open;
    },
  };
})();
