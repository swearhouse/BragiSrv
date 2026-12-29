"use strict";


const state = {
  playlists: [],
  songs: [],
  songsById: new Map(),
  memberships: new Map(), // song_id -> Map(playlistId -> playlistName)
  activePlaylistId: null,
  selectedTrackIdx: new Set(), // original track indices selected in playlist detail
  selectedAddIds: new Set(), // song_ids selected in picker
  busy: false,
  lastRenderedPlId: null,
  playQueue: [],
  playIndex: -1,
  playPlName: "",
  playSource: "playlist",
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

async function api(url, options = {}) {
  const opts = { headers: {}, ...options };
  if (opts.body && typeof opts.body !== "string") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch (_e) {}
  if (!res.ok) {
    throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
  }
  return data;
}

function fmtTrackDur(sec) {
  if (sec == null || Number.isNaN(Number(sec))) return "";
  const s = Math.max(0, Math.round(Number(sec)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function fmtTotalDur(sec) {
  if (!sec || Number(sec) <= 0) return "0 min";
  const totalMin = Math.round(Number(sec) / 60);
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  if (h > 0) return `${h}h ${m}m`;
  return `${Math.max(1, totalMin)} min`;
}

function showToast(message, kind = "ok") {
  const old = $("bragi-toast");
  if (old) old.remove();
  const el = document.createElement("div");
  el.id = "bragi-toast";
  el.className = `toast ${kind === "ok" ? "" : kind}`;
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => { if (el.parentNode) el.remove(); }, 4000);
}

function getActivePlaylist() {
  return state.playlists.find((p) => p.id === state.activePlaylistId) || null;
}

function getTrackIndices(playlist) {
  // Returns array of tracks ordered by position (array order is authoritative in BragiSrv).
  return (playlist && playlist.tracks) ? playlist.tracks : [];
}

// ---------------------------------------------------------- data loading

function buildIndexes() {
  state.songsById = new Map(state.songs.map((s) => [s.id, s]));
  state.memberships = new Map();
  for (const pl of state.playlists) {
    for (const t of (pl.tracks || [])) {
      const sid = t.song_id;
      if (!state.memberships.has(sid)) state.memberships.set(sid, new Map());
      state.memberships.get(sid).set(pl.id, pl.name);
    }
  }
}

async function loadPlaylists() {
  const data = await api("/api/v1/playlists");
  state.playlists = data.playlists || [];
  buildIndexes();
}

async function loadSongs() {
  const data = await api("/api/v1/songs?limit=10000&compact=1&sort=title");
  state.songs = data.songs || [];
  buildIndexes();
}

async function loadConfigInfo() {
  try {
    const cfg = await api("/api/config");
    const pill = $("pl-dir-pill");
    pill.textContent = cfg.music_dir_writable ? `Share OK` : "Share not writable";
    pill.title = cfg.music_dir;
    pill.className = `pill ${cfg.music_dir_writable ? "ok" : "bad"}`;
  } catch (_e) {}
}

function renderAll() {
  renderPlaylistList();
  renderDetail();
  renderPicker();
}

// ---------------------------------------------------------- left list

function renderPlaylistList() {
  $("pl-list-count").textContent = String(state.playlists.length);
  $("pl-total-pill").textContent = `${state.songs.length} tracks`;

  const q = ($("pl-list-filter").value || "").trim().toLowerCase();
  const items = q ? state.playlists.filter((p) => p.name.toLowerCase().includes(q)) : state.playlists;

  const box = $("pl-list");
  if (!items.length) {
    box.innerHTML = `<div class="muted-inline" style="padding:12px 4px;">${state.playlists.length ? "No playlists match your search." : "No playlists yet — create one above."}</div>`;
    return;
  }

  box.innerHTML = items.map((pl) => {
    const tracks = getTrackIndices(pl);
    let dur = 0;
    for (const t of tracks) {
      const s = state.songsById.get(t.song_id);
      if (s && s.audio && s.audio.duration) dur += Number(s.audio.duration);
    }
    const sub = dur > 0 ? fmtTotalDur(dur) : (tracks.length ? "" : "Empty");
    const active = pl.id === state.activePlaylistId ? " active" : "";
    return `
      <div class="pl-item${active}" data-pl-select="${esc(pl.id)}" role="button" tabindex="0" title="Select '${esc(pl.name)}'">
        <div style="min-width:0;flex:1;">
          <div class="pl-item-name">${esc(pl.name)}</div>
          ${sub ? `<div class="pl-item-sub">${esc(sub)}</div>` : ""}
        </div>
        <span class="pl-item-count">${tracks.length}</span>
      </div>`;
  }).join("");
}

// ---------------------------------------------------------- middle detail

function otherPlaylistsHtml(songId, excludePlId) {
  const m = state.memberships.get(songId);
  if (!m) return "";
  const names = [];
  for (const [pid, name] of m.entries()) {
    if (pid !== excludePlId) names.push(name);
  }
  if (!names.length) return "";
  const short = names.slice(0, 2).join(", ") + (names.length > 2 ? ` +${names.length - 2}` : "");
  return `<span class="also-in" title="Also in playlists: ${esc(names.join(", "))}">Also in: ${esc(short)}</span>`;
}

function renderDetail() {
  const pl = getActivePlaylist();
  const emptyEl = $("pl-detail-empty");
  const contentEl = $("pl-detail-content");

  if (!pl) {
    emptyEl.hidden = false;
    contentEl.hidden = true;
    state.lastRenderedPlId = null;
    state.selectedTrackIdx.clear();
    return;
  }

  emptyEl.hidden = true;
  contentEl.hidden = false;

  // Reset per-playlist UI state only when switching playlists.
  if (state.lastRenderedPlId !== pl.id) {
    state.selectedTrackIdx.clear();
    $("pd-track-filter").value = "";
    $("pd-edit-panel").hidden = true;
    $("pd-delete-panel").hidden = true;
    state.lastRenderedPlId = pl.id;
  }

  const tracks = getTrackIndices(pl);
  let totalDur = 0;
  let missingCount = 0;
  for (const t of tracks) {
    const s = state.songsById.get(t.song_id);
    if (s && s.audio && s.audio.duration) totalDur += Number(s.audio.duration);
    if (!s) missingCount++;
  }

  $("pd-name").textContent = pl.name;
  $("pd-meta").textContent = `${tracks.length} track${tracks.length === 1 ? "" : "s"} · ${fmtTotalDur(totalDur)}${missingCount ? ` · ${missingCount} missing file(s)` : ""}`;
  $("pd-desc").textContent = pl.description || (pl.tags && pl.tags.length ? "Tags: " + pl.tags.join(", ") : "");

  $("pd-play-btn").disabled = tracks.length === 0 || state.busy;
  $("pd-edit-btn").disabled = state.busy;
  $("pd-delete-btn").disabled = state.busy;

  const q = ($("pd-track-filter").value || "").trim().toLowerCase();
  const visible = [];
  tracks.forEach((t, idx) => {
    const s = state.songsById.get(t.song_id);
    const title = s ? (s.title || t.song_id) : `Missing (${t.song_id})`;
    const artist = s ? (s.artist || "") : "";
    const blob = `${title} ${artist}`.toLowerCase();
    if (!q || blob.includes(q)) visible.push({ t, s, idx, title, artist });
  });

  // Prune selections to existing track indices.
  const validSelected = [...state.selectedTrackIdx].filter((i) => i >= 0 && i < tracks.length);
  state.selectedTrackIdx = new Set(validSelected);
  const selCount = state.selectedTrackIdx.size;

  $("pd-selected-count").textContent = `${selCount} selected`;
  $("pd-remove-selected-btn").disabled = selCount === 0 || state.busy;
  $("pd-remove-visible-btn").disabled = visible.length === 0 || state.busy;
  $("pd-remove-visible-btn").textContent = `Remove all visible (${visible.length})`;

  const selAll = $("pd-select-all");
  const visibleSelectedCount = visible.filter((v) => state.selectedTrackIdx.has(v.idx)).length;
  selAll.disabled = visible.length === 0;
  selAll.checked = visible.length > 0 && visibleSelectedCount === visible.length;
  selAll.indeterminate = visibleSelectedCount > 0 && visibleSelectedCount < visible.length;

  const container = $("pd-tracks");
  if (!visible.length) {
    container.innerHTML = `<div class="empty">${tracks.length ? "No tracks match this filter." : "This playlist is empty — add songs using the panel on the right."}</div>`;
    updatePlayHighlight();
    return;
  }

  container.innerHTML = visible.map(({ t, s, idx, title, artist }) => {
    const dur = s && s.audio ? fmtTrackDur(s.audio.duration) : "";
    const checked = state.selectedTrackIdx.has(idx) ? "checked" : "";
    const missing = !s;
    return `
      <div class="pd-track-row" data-track-sid="${esc(t.song_id)}">
        <span class="pd-pos">${idx + 1}</span>
        <input type="checkbox" class="pd-check" data-idx="${idx}" ${checked} aria-label="Select ${esc(title)}">
        <div class="pd-info">
          <div class="pd-title" title="${esc(s && s.audio ? s.audio.path : title)}">${s && s.audio ? `<button type="button" class="track-title-btn" data-info-path="${esc(s.audio.path)}">${esc(title)}</button>` : esc(title)}</div>
          <div class="pd-sub" title="${esc([artist, dur].filter(Boolean).join(" · "))}"><span class="pd-sub-text">${artist ? esc(artist) + (dur ? " · " + esc(dur) : "") : (missing ? "File not currently on share" : esc(dur))}</span>${s ? otherPlaylistsHtml(s.id, pl.id) : ""}</div>
        </div>
        <div class="pd-row-btns">
          <button type="button" class="icon-mini play" data-play-song="${esc(t.song_id)}" title="Play from this song" ${missing ? "disabled" : ""}>&#9654;</button>
          <button type="button" class="icon-mini move-btn" data-move-up="${idx}" title="Move up" ${idx === 0 || state.busy ? "disabled" : ""}>&#8593;</button>
          <button type="button" class="icon-mini move-btn" data-move-down="${idx}" title="Move down" ${idx >= tracks.length - 1 || state.busy ? "disabled" : ""}>&#8595;</button>
          <button type="button" class="icon-mini del" data-remove-idx="${idx}" title="Remove from playlist (keeps MP3 file)" ${state.busy ? "disabled" : ""}>&#10005;</button>
        </div>
      </div>`;
  }).join("");

  updatePlayHighlight();
}

// ---------------------------------------------------------- right picker

function renderPicker() {
  const pl = getActivePlaylist();
  const targetLabel = $("picker-target-label");
  targetLabel.textContent = pl ? `Adding to: ${pl.name}` : "Select a playlist first";

  const inputsEnabled = Boolean(pl) && !state.busy;
  $("pick-filter").disabled = !inputsEnabled;
  $("pick-status").disabled = !inputsEnabled;

  if (!pl) {
    $("pick-results").innerHTML = `<div class="empty">Select or create a playlist on the left first.</div>`;
    $("pick-more").hidden = true;
    $("pick-select-all").disabled = true;
    $("pick-select-all").checked = false;
    $("pick-add-selected-btn").disabled = true;
    $("pick-add-visible-btn").disabled = true;
    $("pick-selected-count").textContent = "0 selected";
    return;
  }

  const inCurrent = new Set(getTrackIndices(pl).map((t) => t.song_id));
  // Prune selectedAddIds to songs still addable.
  const validSel = [...state.selectedAddIds].filter((sid) => !inCurrent.has(sid) && state.songsById.has(sid));
  state.selectedAddIds = new Set(validSel);

  const q = ($("pick-filter").value || "").trim().toLowerCase();
  const status = $("pick-status").value || "not-in";

  const visible = [];
  const addableVisible = [];
  for (const s of state.songs) {
    const already = inCurrent.has(s.id);
    if (status === "not-in" && already) continue;
    if (status === "unmatched" && s.library && s.library.matched) continue;
    if (status === "matched" && !(s.library && s.library.matched)) continue;
    if (q) {
      const title = String(s.title || "").toLowerCase();
      const artist = String(s.artist || "").toLowerCase();
      const fn = String((s.audio && s.audio.filename) || "").toLowerCase();
      if (!title.includes(q) && !artist.includes(q) && !fn.includes(q)) continue;
    }
    visible.push({ s, already });
    if (!already) addableVisible.push(s);
  }

  const selCount = state.selectedAddIds.size;
  $("pick-selected-count").textContent = `${selCount} selected`;

  const selAll = $("pick-select-all");
  const addableSelectedCount = addableVisible.filter((s) => state.selectedAddIds.has(s.id)).length;
  selAll.disabled = !inputsEnabled || addableVisible.length === 0;
  selAll.checked = addableVisible.length > 0 && addableSelectedCount === addableVisible.length;
  selAll.indeterminate = addableSelectedCount > 0 && addableSelectedCount < addableVisible.length;

  const addSelBtn = $("pick-add-selected-btn");
  addSelBtn.disabled = !inputsEnabled || selCount === 0;
  addSelBtn.textContent = selCount > 0 ? `Add selected (${selCount})` : "Add selected";

  const addVisBtn = $("pick-add-visible-btn");
  addVisBtn.disabled = !inputsEnabled || addableVisible.length === 0;
  addVisBtn.textContent = `Add all visible (${addableVisible.length})`;

  const box = $("pick-results");
  if (!visible.length) {
    box.innerHTML = `<div class="empty">${status === "not-in" && inCurrent.size > 0 ? "All matching songs are already in this playlist. Switch filter to 'All songs' to see them." : "No songs match the current filter."}</div>`;
    $("pick-more").hidden = true;
    return;
  }

  box.innerHTML = visible.map(({ s, already }) => {
    const checked = !already && state.selectedAddIds.has(s.id) ? "checked" : "";
    const dur = s.audio ? fmtTrackDur(s.audio.duration) : "";
    const extraBadges = otherPlaylistsHtml(s.id, pl.id);
    return `
      <div class="pick-row${already ? " already-in" : ""}" data-pick-sid="${esc(s.id)}" title="${already ? "Already in this playlist" : "Click to select/deselect"}">
        <button type="button" class="track-play pick-play-btn" data-preview-sid="${esc(s.id)}" title="Play preview" aria-label="Play ${esc(s.title || s.id)}">
          <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" fill="currentColor"/></svg>
        </button>
        <input type="checkbox" class="pick-check" data-sid="${esc(s.id)}" ${checked} ${already ? "disabled" : ""} aria-label="Select ${esc(s.title || s.id)}">
        <div class="pick-info">
          <div class="pd-title"><button type="button" class="track-title-btn" title="Click to view metadata — ${esc(s.title || s.audio.filename)}" data-info-path="${esc(s.audio.path)}">${esc(s.title || s.audio.filename)}</button></div>
          <div class="pd-sub" title="${esc([s.artist, dur].filter(Boolean).join(" · "))}"><span class="pd-sub-text">${esc([s.artist, dur].filter(Boolean).join(" · "))}</span>${already ? `<span class="in-pl-chip">In playlist ✓</span>` : ""}${extraBadges}</div>
        </div>
      </div>`;
  }).join("");

  $("pick-more").hidden = true;
  updatePlayHighlight();
}

// ---------------------------------------------------------- actions

function setBusy(val) {
  state.busy = val;
}

async function createPlaylist(ev) {
  ev.preventDefault();
  const errBox = $("create-pl-error");
  errBox.hidden = true;
  const name = $("new-pl-name").value.trim();
  const desc = $("new-pl-desc").value.trim();
  if (!name) {
    errBox.textContent = "Enter a playlist name.";
    errBox.hidden = false;
    return;
  }
  if (state.busy) return;
  setBusy(true);
  try {
    const created = await api("/api/v1/playlists", {
      method: "POST",
      body: { name, description: desc || null },
    });
    $("new-pl-name").value = "";
    $("new-pl-desc").value = "";
    state.activePlaylistId = created.id;
    await loadPlaylists();
    renderAll();
    showToast(`Created playlist "${created.name}".`);
  } catch (err) {
    errBox.textContent = err.message;
    errBox.hidden = false;
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function saveEdit() {
  const pl = getActivePlaylist();
  if (!pl || state.busy) return;
  const name = $("pd-edit-name").value.trim();
  const desc = $("pd-edit-desc").value.trim();
  const tags = $("pd-edit-tags").value.split(",").map((s) => s.trim()).filter(Boolean);
  const errBox = $("pd-edit-error");
  errBox.hidden = true;
  if (!name) {
    errBox.textContent = "Playlist name cannot be empty.";
    errBox.hidden = false;
    return;
  }
  setBusy(true);
  try {
    await api(`/api/v1/playlists/${encodeURIComponent(pl.id)}`, {
      method: "PATCH",
      body: { name, description: desc || null, tags },
    });
    $("pd-edit-panel").hidden = true;
    await loadPlaylists();
    renderAll();
    showToast("Playlist updated.");
  } catch (err) {
    errBox.textContent = err.message;
    errBox.hidden = false;
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function deleteActivePlaylist() {
  const pl = getActivePlaylist();
  if (!pl || state.busy) return;
  setBusy(true);
  const name = pl.name;
  try {
    await api(`/api/v1/playlists/${encodeURIComponent(pl.id)}`, { method: "DELETE" });
    await loadPlaylists();
    if (state.activePlaylistId === pl.id) {
      state.activePlaylistId = state.playlists.length ? state.playlists[0].id : null;
    }
    renderAll();
    showToast(`Deleted playlist "${name}". MP3 files are untouched.`);
  } catch (err) {
    showToast(`Could not delete playlist: ${err.message}`, "error");
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function moveTrack(fromIdx, dir) {
  const pl = getActivePlaylist();
  if (!pl || state.busy) return;
  const tracks = getTrackIndices(pl);
  const toIdx = fromIdx + dir;
  if (fromIdx < 0 || fromIdx >= tracks.length || toIdx < 0 || toIdx >= tracks.length) return;

  const ids = tracks.map((t) => t.song_id);
  const tmp = ids[fromIdx];
  ids[fromIdx] = ids[toIdx];
  ids[toIdx] = tmp;

  setBusy(true);
  try {
    await api(`/api/v1/playlists/${encodeURIComponent(pl.id)}/songs`, {
      method: "PUT",
      body: { song_ids: ids },
    });
    await loadPlaylists();
    renderDetail();
  } catch (err) {
    showToast(`Could not reorder: ${err.message}`, "error");
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function removeTrackIndices(idxSet, confirmMsg = null) {
  const pl = getActivePlaylist();
  if (!pl || state.busy || !idxSet.size) return;
  const tracks = getTrackIndices(pl);
  const removedCount = [...idxSet].filter((i) => i >= 0 && i < tracks.length).length;
  if (!removedCount) return;
  if (confirmMsg && !window.confirm(confirmMsg)) return;

  const remaining = tracks.filter((_t, i) => !idxSet.has(i)).map((t) => t.song_id);
  setBusy(true);
  try {
    await api(`/api/v1/playlists/${encodeURIComponent(pl.id)}/songs`, {
      method: "PUT",
      body: { song_ids: remaining },
    });
    state.selectedTrackIdx.clear();
    await loadPlaylists();
    renderAll();
    showToast(`Removed ${removedCount} track(s) from playlist. MP3 files kept.`);
  } catch (err) {
    showToast(`Could not remove tracks: ${err.message}`, "error");
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function addSongsToActive(songIds) {
  const pl = getActivePlaylist();
  if (!pl || state.busy || !songIds.length) return;
  const beforeCount = getTrackIndices(pl).length;
  setBusy(true);
  try {
    const updated = await api(`/api/v1/playlists/${encodeURIComponent(pl.id)}/songs`, {
      method: "POST",
      body: { song_ids: songIds },
    });
    state.selectedAddIds.clear();
    await loadPlaylists();
    renderAll();
    const addedCount = (updated.tracks ? updated.tracks.length : 0) - beforeCount;
    if (addedCount > 0) {
      showToast(`Added ${addedCount} song${addedCount === 1 ? "" : "s"} to "${pl.name}".`);
    } else {
      showToast("Those songs are already in the playlist.", "warn");
    }
  } catch (err) {
    showToast(`Could not add songs: ${err.message}`, "error");
  } finally {
    setBusy(false);
    renderAll();
  }
}

// ---------------------------------------------------------- playback

function buildQueue() {
  const pl = getActivePlaylist();
  if (!pl) return [];
  const out = [];
  for (const t of getTrackIndices(pl)) {
    const s = state.songsById.get(t.song_id);
    if (s && s.audio && (s.audio.stream_url || s.audio.path)) out.push(s);
  }
  return out;
}

function startPlaylistPlayback(songIdStart = null) {
  const pl = getActivePlaylist();
  if (!pl) return;
  const q = buildQueue();
  if (!q.length) {
    showToast("No playable tracks in this playlist.", "warn");
    return;
  }
  state.playQueue = q;
  state.playPlName = pl.name;
  state.playSource = "playlist";
  state.playIndex = 0;
  if (songIdStart) {
    const idx = q.findIndex((s) => s.id === songIdStart);
    if (idx >= 0) state.playIndex = idx;
  }
  playCurrentTrack();
}

function playCurrentTrack() {
  if (state.playIndex < 0 || state.playIndex >= state.playQueue.length) return;
  const s = state.playQueue[state.playIndex];
  const audio = $("pl-audio");
  audio.src = s.audio.stream_url || "/media/" + String(s.audio.path).split("/").map(encodeURIComponent).join("/");
  $("pl-player-bar").hidden = false;
  document.body.classList.add("player-open");
  $("pl-player-title").textContent = s.title || s.audio.filename;
  $("pl-player-sub").textContent = `${state.playPlName} · ${state.playIndex + 1} of ${state.playQueue.length}`;
  audio.play().catch(() => {});
  updatePlayHighlight();
}

function stepTrack(delta) {
  const nextIdx = state.playIndex + delta;
  if (nextIdx < 0 || nextIdx >= state.playQueue.length) return;
  state.playIndex = nextIdx;
  playCurrentTrack();
}

const PLAY_SVG = `<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" fill="currentColor"/></svg>`;
const PAUSE_SVG = `<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><rect x="6" y="5" width="4" height="14" fill="currentColor"/><rect x="14" y="5" width="4" height="14" fill="currentColor"/></svg>`;

function updatePlayHighlight() {
  const current = state.playQueue[state.playIndex];
  const audio = $("pl-audio");
  const audioPlaying = Boolean(current && audio && !audio.paused);
  document.querySelectorAll(".pd-track-row").forEach((row) => {
    row.classList.toggle("playing", Boolean(audioPlaying && row.dataset.trackSid === current.id));
  });
  document.querySelectorAll(".pick-row").forEach((row) => {
    const isThis = Boolean(current && row.dataset.pickSid === current.id);
    const isPlayingThis = audioPlaying && isThis;
    row.classList.toggle("playing", isPlayingThis);
    const btn = row.querySelector(".pick-play-btn");
    if (btn) {
      btn.innerHTML = isPlayingThis ? PAUSE_SVG : PLAY_SVG;
      btn.title = isPlayingThis ? "Pause preview" : "Play preview";
      btn.setAttribute("aria-label", (isPlayingThis ? "Pause " : "Play ") + (isThis ? current.title || "" : ""));
    }
  });
  if ($("pl-prev-btn")) $("pl-prev-btn").disabled = state.playIndex <= 0;
  if ($("pl-next-btn")) $("pl-next-btn").disabled = state.playIndex < 0 || state.playIndex >= state.playQueue.length - 1;
}

function togglePickerPreview(songId) {
  const audio = $("pl-audio");
  // Clicking the already-playing preview song toggles pause/play.
  if (state.playSource === "preview" && state.playQueue[state.playIndex] && state.playQueue[state.playIndex].id === songId && !$("pl-player-bar").hidden) {
    if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
    updatePlayHighlight();
    return;
  }

  // Build preview queue from visible picker rows in on-screen order (supports next/prev & auto-advance).
  const ids = [...document.querySelectorAll("#pick-results .pick-row")].map((r) => r.dataset.pickSid);
  const queue = ids.map((id) => state.songsById.get(id)).filter((s) => s && s.audio && s.audio.path);
  if (!queue.length) return;
  state.playQueue = queue;
  state.playIndex = Math.max(0, queue.findIndex((s) => s.id === songId));
  state.playPlName = "Preview (Add songs)";
  state.playSource = "preview";
  playCurrentTrack();
}

function bindAudioEvents() {
  const audio = $("pl-audio");
  audio.addEventListener("ended", () => {
    if (state.playIndex >= 0 && state.playIndex + 1 < state.playQueue.length) {
      stepTrack(1);
    } else {
      updatePlayHighlight();
    }
  });
  audio.addEventListener("play", updatePlayHighlight);
  audio.addEventListener("pause", updatePlayHighlight);
}

// ---------------------------------------------------------- events

function bindEvents() {
  $("create-pl-form").addEventListener("submit", createPlaylist);
  $("pl-list-filter").addEventListener("input", renderPlaylistList);

  $("pl-list").addEventListener("click", (ev) => {
    const row = ev.target.closest("[data-pl-select]");
    if (!row) return;
    const id = row.dataset.plSelect;
    if (id !== state.activePlaylistId) {
      state.activePlaylistId = id;
      renderAll();
    }
  });
  $("pl-list").addEventListener("keydown", (ev) => {
    if ((ev.key === "Enter" || ev.key === " ") && ev.target.classList.contains("pl-item")) {
      ev.preventDefault();
      ev.target.click();
    }
  });

  // Detail buttons
  $("pd-edit-btn").addEventListener("click", () => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const panel = $("pd-edit-panel");
    panel.hidden = !panel.hidden;
    $("pd-delete-panel").hidden = true;
    if (!panel.hidden) {
      $("pd-edit-name").value = pl.name || "";
      $("pd-edit-desc").value = pl.description || "";
      $("pd-edit-tags").value = (pl.tags || []).join(", ");
      $("pd-edit-error").hidden = true;
      $("pd-edit-name").focus();
    }
  });
  $("pd-cancel-edit-btn").addEventListener("click", () => { $("pd-edit-panel").hidden = true; });
  $("pd-save-btn").addEventListener("click", saveEdit);

  $("pd-delete-btn").addEventListener("click", () => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const panel = $("pd-delete-panel");
    panel.hidden = !panel.hidden;
    $("pd-edit-panel").hidden = true;
    if (!panel.hidden) $("pd-delete-name").textContent = pl.name;
  });
  $("pd-cancel-delete-btn").addEventListener("click", () => { $("pd-delete-panel").hidden = true; });
  $("pd-confirm-delete-btn").addEventListener("click", deleteActivePlaylist);

  $("pd-track-filter").addEventListener("input", renderDetail);

  $("pd-select-all").addEventListener("change", (ev) => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const tracks = getTrackIndices(pl);
    const q = ($("pd-track-filter").value || "").trim().toLowerCase();
    tracks.forEach((t, idx) => {
      const s = state.songsById.get(t.song_id);
      const title = s ? (s.title || t.song_id) : `Missing (${t.song_id})`;
      const artist = s ? (s.artist || "") : "";
      const visible = !q || `${title} ${artist}`.toLowerCase().includes(q);
      if (visible) {
        if (ev.target.checked) state.selectedTrackIdx.add(idx);
        else state.selectedTrackIdx.delete(idx);
      }
    });
    renderDetail();
  });

  $("pd-remove-selected-btn").addEventListener("click", () => {
    removeTrackIndices(new Set(state.selectedTrackIdx));
  });
  $("pd-remove-visible-btn").addEventListener("click", () => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const tracks = getTrackIndices(pl);
    const q = ($("pd-track-filter").value || "").trim().toLowerCase();
    const idxSet = new Set();
    tracks.forEach((t, idx) => {
      const s = state.songsById.get(t.song_id);
      const title = s ? (s.title || t.song_id) : `Missing (${t.song_id})`;
      const artist = s ? (s.artist || "") : "";
      if (!q || `${title} ${artist}`.toLowerCase().includes(q)) idxSet.add(idx);
    });
    const msg = q
      ? `Remove all ${idxSet.size} matching tracks from this playlist? MP3 files will NOT be deleted.`
      : `Remove ALL ${idxSet.size} tracks from this playlist? MP3 files will NOT be deleted.`;
    removeTrackIndices(idxSet, msg);
  });

  $("pd-tracks").addEventListener("change", (ev) => {
    const cb = ev.target.closest(".pd-check");
    if (!cb) return;
    const idx = Number(cb.dataset.idx);
    if (cb.checked) state.selectedTrackIdx.add(idx);
    else state.selectedTrackIdx.delete(idx);
    renderDetail();
  });

  $("pd-tracks").addEventListener("click", (ev) => {
    const playBtn = ev.target.closest("[data-play-song]");
    if (playBtn) { startPlaylistPlayback(playBtn.dataset.playSong); return; }
    const upBtn = ev.target.closest("[data-move-up]");
    if (upBtn) { moveTrack(Number(upBtn.dataset.moveUp), -1); return; }
    const downBtn = ev.target.closest("[data-move-down]");
    if (downBtn) { moveTrack(Number(downBtn.dataset.moveDown), 1); return; }
    const rmBtn = ev.target.closest("[data-remove-idx]");
    if (rmBtn) { removeTrackIndices(new Set([Number(rmBtn.dataset.removeIdx)])); return; }
  });

  $("pd-play-btn").addEventListener("click", () => startPlaylistPlayback(null));

  // Picker events
  $("pick-filter").addEventListener("input", renderPicker);
  $("pick-status").addEventListener("change", renderPicker);

  $("pick-select-all").addEventListener("change", (ev) => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const inCurrent = new Set(getTrackIndices(pl).map((t) => t.song_id));
    document.querySelectorAll(".pick-check:not(:disabled)").forEach((cb) => {
      const sid = cb.dataset.sid;
      if (inCurrent.has(sid)) return;
      cb.checked = ev.target.checked;
      if (ev.target.checked) state.selectedAddIds.add(sid);
      else state.selectedAddIds.delete(sid);
    });
    renderPicker();
  });

  $("pick-results").addEventListener("change", (ev) => {
    const cb = ev.target.closest(".pick-check");
    if (!cb || cb.disabled) return;
    const sid = cb.dataset.sid;
    if (cb.checked) state.selectedAddIds.add(sid);
    else state.selectedAddIds.delete(sid);
    renderPicker();
  });

  $("pick-results").addEventListener("click", (ev) => {
    const playBtn = ev.target.closest("[data-preview-sid]");
    if (playBtn) {
      ev.stopPropagation();
      togglePickerPreview(playBtn.dataset.previewSid);
      return;
    }
    const row = ev.target.closest(".pick-row");
    if (!row || row.classList.contains("already-in")) return;
    if (ev.target.tagName === "INPUT" || ev.target.closest("[data-info-path]")) return; // handled by 'change' listener
    const cb = row.querySelector(".pick-check");
    if (!cb || cb.disabled) return;
    cb.checked = !cb.checked;
    const sid = cb.dataset.sid;
    if (cb.checked) state.selectedAddIds.add(sid);
    else state.selectedAddIds.delete(sid);
    renderPicker();
  });

  $("pick-add-selected-btn").addEventListener("click", () => addSongsToActive([...state.selectedAddIds]));
  $("pick-add-visible-btn").addEventListener("click", () => {
    const pl = getActivePlaylist();
    if (!pl) return;
    const inCurrent = new Set(getTrackIndices(pl).map((t) => t.song_id));
    const q = ($("pick-filter").value || "").trim().toLowerCase();
    const status = $("pick-status").value || "not-in";
    const ids = [];
    for (const s of state.songs) {
      if (inCurrent.has(s.id)) continue;
      if (status === "unmatched" && s.library && s.library.matched) continue;
      if (status === "matched" && !(s.library && s.library.matched)) continue;
      if (q) {
        const title = String(s.title || "").toLowerCase();
        const artist = String(s.artist || "").toLowerCase();
        const fn = String((s.audio && s.audio.filename) || "").toLowerCase();
        if (!title.includes(q) && !artist.includes(q) && !fn.includes(q)) continue;
      }
      ids.push(s.id);
    }
    addSongsToActive(ids);
  });

  // Audio player buttons
  $("pl-prev-btn").addEventListener("click", () => stepTrack(-1));
  $("pl-next-btn").addEventListener("click", () => stepTrack(1));
  $("pl-close-player").addEventListener("click", () => {
    const audio = $("pl-audio");
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    $("pl-player-bar").hidden = true;
    document.body.classList.remove("player-open");
    state.playIndex = -1;
    updatePlayHighlight();
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      $("pd-edit-panel").hidden = true;
      $("pd-delete-panel").hidden = true;
    }
  });

  bindAudioEvents();
}

document.addEventListener("DOMContentLoaded", async () => {
  const refreshSongsAfterEdit = async () => {
    await loadSongs();
    state.playQueue = state.playQueue.map((s) => state.songsById.get(s.id) || s);
    if (state.playIndex >= 0 && state.playQueue[state.playIndex]) {
      const cur = state.playQueue[state.playIndex];
      $("pl-player-title").textContent = cur.title || cur.audio.filename;
    }
    renderDetail();
    renderPicker();
  };

  if (window.BragiManualMatch) {
    window.BragiManualMatch.init({ onMatched: refreshSongsAfterEdit });
  }

  if (window.BragiMetadataModal) {
    window.BragiMetadataModal.init({
      showManualMatch: true,
      onManualMatch: (songId) => {
        if (window.BragiManualMatch) window.BragiManualMatch.open(songId);
      },
      onDeleted: async (relPath) => {
        const audio = $("pl-audio");
        const cur = state.playQueue[state.playIndex];
        if (relPath && cur && cur.audio && cur.audio.path === relPath) {
          if (audio) { audio.pause(); audio.removeAttribute("src"); audio.load(); }
          $("pl-player-bar").hidden = true;
          document.body.classList.remove("player-open");
          state.playIndex = -1;
        }
        await Promise.all([loadSongs(), loadPlaylists()]);
        renderAll();
      },
      onChanged: refreshSongsAfterEdit,
    });
  }
  bindEvents();
  renderAll();
  await loadConfigInfo();
  try {
    await Promise.all([loadSongs(), loadPlaylists()]);
    if (!state.activePlaylistId && state.playlists.length) {
      state.activePlaylistId = state.playlists[0].id;
    }
  } catch (err) {
    showToast(`Could not load data: ${err.message}`, "error");
  }
  renderAll();
});
