"use strict";

/**
 * Songs metadata table (/songs).
 * Lists every song with selectable columns (persisted in localStorage),
 * click-to-sort headers, search/status/playlist filters, shared metadata modal
 * (click a title) and bottom-bar audio playback (click play).
 * Exposes window.BragiSongsTable for inspection / integration tests.
 */
(function () {
  const STORAGE_KEY = "bragi_songs_table_columns_v1";

  const state = {
    songs: [],
    songsById: new Map(),
    playlists: [],
    memberships: new Map(), // song_id -> Set(playlist name)
    visibleCols: new Set(),
    sortKey: "title",
    sortDir: "asc",
    search: "",
    statusFilter: "all",
    playlistFilter: "",
    filtered: [],
    loading: false,
    playQueue: [],
    playIndex: -1,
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
    const res = await fetch(url, options);
    let data = null;
    try { data = await res.json(); } catch (_err) {}
    if (!res.ok) {
      throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

  // ------------------------------------------------------------ formatters

  function fmtDur(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "";
    const s = Math.max(0, Math.round(Number(sec)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
    return `${m}:${String(r).padStart(2, "0")}`;
  }

  function fmtBytes(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return "";
    let n = Math.max(0, Number(bytes));
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i === 0 ? 0 : n >= 100 ? 0 : 1)} ${units[i]}`;
  }

  function fmtDateFromIso(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtDateOnlyFromIso(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  function fmtEpoch(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "";
    return fmtDateOnlyFromIso(new Date(Number(sec) * 1000).toISOString());
  }

  function fmtUploadDate(raw) {
    const s = String(raw || "");
    if (/^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
    return s;
  }

  function lib(s) { return s.library || {}; }
  function aud(s) { return s.audio || {}; }
  function src(s) { return s.source || {}; }
  function ext(s) { return s.external_ids || {}; }

  function statusInfo(s) {
    const l = lib(s);
    if (l.matched) return { label: "Matched", cls: "st-matched", rank: 2 };
    if (l.enrich_ignored) return { label: "Ignored", cls: "st-ignored", rank: 0 };
    return { label: "Unmatched", cls: "st-unmatched", rank: 1 };
  }

  function playlistNamesFor(songId) {
    const set = state.memberships.get(songId);
    return set ? [...set].sort((a, b) => a.localeCompare(b)) : [];
  }

  // ------------------------------------------------------------ columns

  function col(key, label, group, opts) {
    const o = opts || {};
    const text = o.text || ((s) => {
      const v = o.get ? o.get(s) : s[key];
      return v == null ? "" : String(v);
    });
    let defaultSort;
    if (o.sortVal) {
      defaultSort = o.sortVal;
    } else if (o.numeric && o.get) {
      defaultSort = (s) => {
        const v = o.get(s);
        if (v === null || v === undefined || v === "") return null;
        const n = Number(v);
        return Number.isNaN(n) ? null : n;
      };
    } else {
      defaultSort = (s) => {
        const t = text(s);
        return t === "" ? null : t;
      };
    }
    return {
      key,
      label,
      group,
      def: Boolean(o.def),
      align: o.align || "left",
      title: o.title || label,
      text,
      sortVal: defaultSort,
      cell: o.cell || ((s) => {
        const t = text(s);
        if (t === "") return `<span class="st-muted-cell"></span>`;
        return `<span title="${esc(t)}">${esc(t)}</span>`;
      }),
      numeric: Boolean(o.numeric),
    };
  }

  const COLUMNS = [
    // Track
    col("title", "Title", "Track", {
      def: true,
      get: (s) => s.title || aud(s).filename || "",
      cell: (s) => `<button type="button" class="track-title-btn" title="${esc(s.title || aud(s).filename)} — click to view metadata" data-info-path="${esc(aud(s).path)}">${esc(s.title || aud(s).filename || "Untitled")}</button>`,
    }),
    col("artist", "Artist", "Track", { def: true, get: (s) => s.artist }),
    col("album", "Album", "Track", { def: true, get: (s) => s.album }),
    col("album_artist", "Album artist", "Track", { get: (s) => s.album_artist }),
    col("track_number", "Track #", "Track", { get: (s) => s.track_number, numeric: true, align: "right" }),
    col("disc_number", "Disc #", "Track", { get: (s) => s.disc_number, numeric: true, align: "right" }),
    col("year", "Year", "Track", { def: true, get: (s) => s.year, numeric: true, align: "right" }),
    col("release_date", "Release date", "Track", { get: (s) => s.release_date }),
    col("genres", "Genres", "Track", { def: true, text: (s) => (s.genres || []).join(", ") }),
    col("tags", "Tags", "Track", { text: (s) => (s.tags || []).join(", ") }),
    col("mood", "Mood", "Track", { text: (s) => (s.mood || []).join(", ") }),
    col("bpm", "BPM", "Track", { get: (s) => s.bpm, numeric: true, align: "right" }),
    col("musical_key", "Key", "Track", { get: (s) => s.musical_key }),
    col("language", "Language", "Track", { get: (s) => s.language }),
    col("isrc", "ISRC", "Track", { get: (s) => s.isrc }),

    // Status & library
    col("status", "Status", "Status & library", {
      def: true,
      text: (s) => statusInfo(s).label,
      sortVal: (s) => statusInfo(s).rank,
      cell: (s) => {
        const st = statusInfo(s);
        return `<span class="st-badge ${st.cls}">${st.label}</span>`;
      },
    }),
    col("match_sources", "Match sources", "Status & library", { text: (s) => (lib(s).match_sources || []).join(", ") }),
    col("match_score", "Match score", "Status & library", {
      numeric: true,
      align: "right",
      text: (s) => {
        const sc = ((s.extra || {}).enrichment || {}).score;
        return sc == null ? "" : `${Math.round(Number(sc) * 100)}%`;
      },
      sortVal: (s) => {
        const sc = ((s.extra || {}).enrichment || {}).score;
        return sc == null ? null : Number(sc);
      },
    }),
    col("matched_at", "Matched at", "Status & library", {
      text: (s) => fmtDateFromIso(lib(s).matched_at),
      sortVal: (s) => lib(s).matched_at || null,
    }),
    col("favorite", "Favorite", "Status & library", {
      align: "center",
      text: (s) => (lib(s).favorite ? "Yes" : ""),
      sortVal: (s) => (lib(s).favorite ? 1 : 0),
      cell: (s) => (lib(s).favorite ? `<span title="Favorite" style="color:var(--accent);">&#9733;</span>` : `<span class="st-muted-cell">—</span>`),
    }),
    col("rating", "Rating", "Status & library", {
      numeric: true,
      align: "right",
      get: (s) => lib(s).rating,
    }),
    col("play_count", "Plays", "Status & library", { get: (s) => lib(s).play_count, numeric: true, align: "right" }),
    col("skip_count", "Skips", "Status & library", { get: (s) => lib(s).skip_count, numeric: true, align: "right" }),
    col("last_played_at", "Last played", "Status & library", {
      text: (s) => fmtDateFromIso(lib(s).last_played_at),
      sortVal: (s) => lib(s).last_played_at || null,
    }),
    col("date_added", "Date added", "Status & library", {
      text: (s) => fmtDateOnlyFromIso(lib(s).date_added),
      sortVal: (s) => lib(s).date_added || null,
    }),
    col("notes", "Notes", "Status & library", { get: (s) => lib(s).notes }),
    col("lyrics", "Lyrics", "Status & library", {
      text: (s) => {
        const l = s.lyrics || {};
        if (l.synced && l.synced.length) return "Synced";
        if (l.plain) return "Plain";
        return "";
      },
      sortVal: (s) => {
        const l = s.lyrics || {};
        if (l.synced && l.synced.length) return 2;
        if (l.plain) return 1;
        return null;
      },
    }),

    // Audio & file
    col("duration", "Duration", "Audio & file", {
      def: true,
      align: "right",
      text: (s) => fmtDur(aud(s).duration),
      sortVal: (s) => (aud(s).duration == null ? null : Number(aud(s).duration)),
    }),
    col("bitrate", "Bitrate", "Audio & file", {
      def: true,
      align: "right",
      text: (s) => (aud(s).bitrate ? `${Math.round(Number(aud(s).bitrate) / 1000)} kbps` : ""),
      sortVal: (s) => (aud(s).bitrate == null ? null : Number(aud(s).bitrate)),
    }),
    col("format", "Format", "Audio & file", {
      text: (s) => String(aud(s).codec || aud(s).container || "").toUpperCase(),
    }),
    col("sample_rate", "Sample rate", "Audio & file", {
      align: "right",
      text: (s) => (aud(s).sample_rate ? `${(Number(aud(s).sample_rate) / 1000).toFixed(Number(aud(s).sample_rate) % 1000 ? 1 : 0)} kHz` : ""),
      sortVal: (s) => (aud(s).sample_rate == null ? null : Number(aud(s).sample_rate)),
    }),
    col("channels", "Channels", "Audio & file", { get: (s) => aud(s).channels, numeric: true, align: "right" }),
    col("size", "File size", "Audio & file", {
      align: "right",
      text: (s) => fmtBytes(aud(s).size_bytes),
      sortVal: (s) => (aud(s).size_bytes == null ? null : Number(aud(s).size_bytes)),
    }),
    col("lossless", "Lossless", "Audio & file", {
      text: (s) => (aud(s).lossless ? "Yes" : "No"),
      sortVal: (s) => (aud(s).lossless ? 1 : 0),
    }),
    col("filename", "Filename", "Audio & file", { def: true, get: (s) => aud(s).filename }),
    col("path", "Relative path", "Audio & file", { get: (s) => aud(s).path }),
    col("mtime", "File modified", "Audio & file", {
      text: (s) => fmtEpoch(aud(s).mtime),
      sortVal: (s) => (aud(s).mtime == null ? null : Number(aud(s).mtime)),
    }),
    col("artwork", "Cover art", "Audio & file", {
      align: "center",
      text: (s) => (s.artwork && (s.artwork.embedded || s.artwork.path) ? "Yes" : "No"),
      sortVal: (s) => (s.artwork && (s.artwork.embedded || s.artwork.path) ? 1 : 0),
    }),

    // Playlists, source & external IDs
    col("playlists", "Playlists", "Source & IDs", {
      def: true,
      text: (s) => playlistNamesFor(s.id).join(", "),
      cell: (s) => {
        const names = playlistNamesFor(s.id);
        if (!names.length) return `<span class="st-muted-cell">—</span>`;
        return `<span title="${esc(names.join(", "))}">${esc(names.join(", "))}</span>`;
      },
    }),
    col("source_title", "Original source title", "Source & IDs", { get: (s) => src(s).title }),
    col("source_channel", "Channel", "Source & IDs", { get: (s) => src(s).channel }),
    col("upload_date", "Upload date", "Source & IDs", {
      text: (s) => fmtUploadDate(src(s).upload_date),
      sortVal: (s) => fmtUploadDate(src(s).upload_date) || null,
    }),
    col("source_url", "Source link", "Source & IDs", {
      text: (s) => src(s).url || "",
      cell: (s) => {
        const u = src(s).url;
        if (!u) return `<span class="st-muted-cell">—</span>`;
        return `<a class="st-link" href="${esc(u)}" target="_blank" rel="noopener noreferrer">Open link &#8599;</a>`;
      },
    }),
    col("source_tags", "Source tags", "Source & IDs", { text: (s) => (src(s).tags || []).join(", ") }),
    col("mb_recording", "MusicBrainz recording ID", "Source & IDs", { get: (s) => ext(s).musicbrainz_recording }),
    col("deezer_track", "Deezer track ID", "Source & IDs", { get: (s) => ext(s).deezer_track }),
    col("id", "Song ID (UUID)", "Source & IDs", {
      get: (s) => s.id,
      cell: (s) => `<span class="st-mono" title="${esc(s.id)}">${esc(String(s.id).slice(0, 8))}…</span>`,
    }),
  ];

  const COLUMN_MAP = new Map(COLUMNS.map((c) => [c.key, c]));
  const DEFAULT_COLS = COLUMNS.filter((c) => c.def).map((c) => c.key);

  const PLAY_SVG = `<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true"><path d="M7 4.5v15l12-7.5z" fill="currentColor"/></svg>`;
  const PAUSE_SVG = `<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true"><rect x="6" y="5" width="4" height="14" fill="currentColor"/><rect x="14" y="5" width="4" height="14" fill="currentColor"/></svg>`;

  // ------------------------------------------------------------ persistence

  function loadColumnPrefs() {
    let keys = null;
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) keys = parsed;
      }
    } catch (_err) {}
    if (keys) {
      state.visibleCols = new Set(keys.filter((k) => COLUMN_MAP.has(k)));
    } else {
      state.visibleCols = new Set(DEFAULT_COLS);
    }
  }

  function saveColumnPrefs() {
    try {
      // Persist in canonical column order for deterministic layout.
      const ordered = COLUMNS.filter((c) => state.visibleCols.has(c.key)).map((c) => c.key);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(ordered));
    } catch (_err) {}
  }

  function visibleColumnDescriptors() {
    return COLUMNS.filter((c) => state.visibleCols.has(c.key));
  }

  // ------------------------------------------------------------ column picker UI

  function renderColumnPanelList() {
    const groups = [];
    const byGroup = new Map();
    for (const c of COLUMNS) {
      if (!byGroup.has(c.group)) {
        byGroup.set(c.group, []);
        groups.push(c.group);
      }
      byGroup.get(c.group).push(c);
    }
    $("st-col-list").innerHTML = groups.map((g) => `
      <div class="st-col-group-title">${esc(g)}</div>
      ${byGroup.get(g).map((c) => `
        <label class="st-col-option">
          <input type="checkbox" class="st-col-toggle" data-col-key="${esc(c.key)}" ${state.visibleCols.has(c.key) ? "checked" : ""}>
          <span>${esc(c.label)}</span>
        </label>
      `).join("")}
    `).join("");
    syncColumnPanelChrome();
  }

  function syncColumnPanelChrome() {
    const n = state.visibleCols.size;
    $("st-col-count").textContent = String(n);
    $("st-col-panel-count").textContent = `${n} shown`;
    document.querySelectorAll("#st-col-list .st-col-toggle").forEach((cb) => {
      cb.checked = state.visibleCols.has(cb.dataset.colKey);
    });
  }

  function setColumns(keys) {
    const valid = Array.isArray(keys) ? keys.filter((k) => COLUMN_MAP.has(k)) : [];
    state.visibleCols = new Set(valid);
    saveColumnPrefs();
    syncColumnPanelChrome();
    renderTable();
  }

  function setColumnsOpen(open) {
    const panel = $("st-columns-panel");
    panel.hidden = !open;
    $("st-columns-btn").setAttribute("aria-expanded", open ? "true" : "false");
  }

  function isColumnsOpen() {
    return !$("st-columns-panel").hidden;
  }

  // ------------------------------------------------------------ filtering & sorting

  function songMatchesSearch(s, q) {
    if (!q) return true;
    const l = lib(s);
    const parts = [
      s.title, s.artist, (s.artists || []).join(" "), s.album, s.album_artist,
      (s.genres || []).join(" "), (s.tags || []).join(" "), (s.mood || []).join(" "),
      s.isrc, s.language, s.musical_key, l.notes,
      aud(s).filename, aud(s).path,
      src(s).title, src(s).channel, (src(s).tags || []).join(" "),
      playlistNamesFor(s.id).join(" "),
    ];
    return parts.some((p) => p && String(p).toLowerCase().includes(q));
  }

  function computeFiltered() {
    const q = state.search.trim().toLowerCase();
    const sf = state.statusFilter;
    const pf = state.playlistFilter;
    const plMap = pf ? (state.playlistMembersByPlaylistId.get(pf) || null) : null;

    const out = state.songs.filter((s) => {
      if (sf === "matched" && !lib(s).matched) return false;
      if (sf === "unmatched" && (lib(s).matched || lib(s).enrich_ignored)) return false;
      if (sf === "ignored" && !lib(s).enrich_ignored) return false;
      if (sf === "favorite" && !lib(s).favorite) return false;
      if (plMap && !plMap.has(s.id)) return false;
      return songMatchesSearch(s, q);
    });

    const descriptor = COLUMN_MAP.get(state.sortKey) || COLUMN_MAP.get("title");
    const dir = state.sortDir === "desc" ? -1 : 1;
    const decorated = out.map((s, idx) => ({ s, idx, v: descriptor.sortVal(s) }));
    decorated.sort((a, b) => {
      const av = a.v;
      const bv = b.v;
      const aEmpty = av === null || av === undefined || av === "";
      const bEmpty = bv === null || bv === undefined || bv === "";
      if (aEmpty && bEmpty) return a.idx - b.idx;
      if (aEmpty) return 1; // blanks always last
      if (bEmpty) return -1;
      let cmp = 0;
      if (typeof av === "number" && typeof bv === "number") {
        cmp = av - bv;
      } else {
        const as = String(av).toLowerCase();
        const bs = String(bv).toLowerCase();
        if (as < bs) cmp = -1;
        else if (as > bs) cmp = 1;
      }
      if (cmp === 0) return a.idx - b.idx;
      return cmp * dir;
    });
    state.filtered = decorated.map((d) => d.s);
  }

  // ------------------------------------------------------------ table rendering

  function renderTable() {
    computeFiltered();

    const cols = visibleColumnDescriptors();
    $("st-thead").innerHTML = `<tr>
      <th class="st-col-play" title="Play song"></th>
      ${cols.map((c) => {
        const sorted = state.sortKey === c.key;
        const arrow = sorted ? (state.sortDir === "asc" ? "&#9650;" : "&#9660;") : "&#8597;";
        const ariaSort = sorted ? (state.sortDir === "asc" ? "ascending" : "descending") : "none";
        const cls = [c.align === "right" ? "st-num" : c.align === "center" ? "st-center" : "", "st-sortable", sorted ? "sorted" : ""].filter(Boolean).join(" ");
        return `<th class="${cls}" data-sort-key="${esc(c.key)}" aria-sort="${ariaSort}" title="Sort by ${esc(c.label)}">${esc(c.label)}<span class="st-sort-arrow">${arrow}</span></th>`;
      }).join("")}
    </tr>`;

    if (!state.filtered.length) {
      $("st-tbody").innerHTML = `<tr class="st-empty-row"><td colspan="${cols.length + 1}">${state.songs.length ? "No songs match the current search/filters." : "No songs found on the music share yet."}</td></tr>`;
    } else {
      const rowsHtml = state.filtered.map((s) => {
        const sid = esc(s.id);
        const tds = cols.map((c) => {
          const cls = [
            c.align === "right" || c.numeric ? "st-num" : "",
            c.align === "center" ? "st-center" : "",
            c.key === "title" ? "st-title-cell" : "",
          ].filter(Boolean).join(" ");
          return `<td${cls ? ` class="${cls}"` : ""}>${c.cell(s)}</td>`;
        }).join("");
        return `<tr data-song-id="${sid}">
          <td class="st-col-play"><button type="button" class="st-play-btn" data-st-play="${sid}" title="Play ${esc(s.title || aud(s).filename)}" aria-label="Play ${esc(s.title || aud(s).filename)}">${PLAY_SVG}</button></td>
          ${tds}
        </tr>`;
      }).join("");
      $("st-tbody").innerHTML = rowsHtml;
    }

    $("st-showing-label").textContent = `Showing ${state.filtered.length} of ${state.songs.length} songs · ${cols.length} metadata column${cols.length === 1 ? "" : "s"}`;
    updatePlayHighlight();
  }

  function populatePlaylistFilter() {
    const sel = $("st-playlist");
    const current = state.playlistFilter;
    const sorted = [...state.playlists].sort((a, b) => String(a.name || "").localeCompare(String(b.name || "")));
    sel.innerHTML = `<option value="">All playlists</option>` + sorted.map((pl) =>
      `<option value="${esc(pl.id)}">${esc(pl.name)} (${(pl.tracks || []).length})</option>`
    ).join("");
    sel.value = current && state.playlists.some((p) => p.id === current) ? current : "";
    state.playlistFilter = sel.value;
  }

  // ------------------------------------------------------------ playback

  function streamUrlFor(s) {
    if (aud(s).stream_url) return aud(s).stream_url;
    return "/media/" + String(aud(s).path || "").split("/").map(encodeURIComponent).join("/");
  }

  function togglePlaySong(songId) {
    const audio = $("st-audio");
    const current = state.playQueue[state.playIndex];
    if (current && current.id === songId && !$("st-player-bar").hidden) {
      if (audio.paused) audio.play().catch(() => {});
      else audio.pause();
      updatePlayHighlight();
      return;
    }
    const queue = state.filtered.filter((s) => aud(s).path);
    if (!queue.length) return;
    const idx = queue.findIndex((s) => s.id === songId);
    state.playQueue = queue;
    state.playIndex = idx >= 0 ? idx : 0;
    playCurrentTrack();
  }

  function playCurrentTrack() {
    if (state.playIndex < 0 || state.playIndex >= state.playQueue.length) return;
    const s = state.playQueue[state.playIndex];
    const audio = $("st-audio");
    audio.src = streamUrlFor(s);
    $("st-player-bar").hidden = false;
    document.body.classList.add("player-open");
    $("st-player-title").textContent = s.title || aud(s).filename || "Untitled";
    $("st-player-sub").textContent = `Songs table · ${state.playIndex + 1} of ${state.playQueue.length}${s.artist ? " · " + s.artist : ""}`;
    audio.play().catch(() => {});
    updatePlayHighlight();
  }

  function stepTrack(delta) {
    const next = state.playIndex + delta;
    if (next < 0 || next >= state.playQueue.length) return;
    state.playIndex = next;
    playCurrentTrack();
  }

  function closePlayer() {
    const audio = $("st-audio");
    audio.pause();
    audio.removeAttribute("src");
    try { audio.load(); } catch (_err) {}
    $("st-player-bar").hidden = true;
    document.body.classList.remove("player-open");
    state.playQueue = [];
    state.playIndex = -1;
    updatePlayHighlight();
  }

  function updatePlayHighlight() {
    const current = state.playQueue[state.playIndex];
    const audio = $("st-audio");
    const playing = Boolean(current && audio && !audio.paused);
    document.querySelectorAll("#st-tbody tr[data-song-id]").forEach((row) => {
      const isThis = Boolean(current && row.dataset.songId === current.id);
      const active = playing && isThis;
      const song = state.songsById.get(row.dataset.songId) || (isThis ? current : null);
      const songName = song ? (song.title || aud(song).filename || "") : "";
      row.classList.toggle("playing", active);
      const btn = row.querySelector(".st-play-btn");
      if (btn) {
        btn.innerHTML = active ? PAUSE_SVG : PLAY_SVG;
        btn.title = active ? `Pause ${songName}` : `Play ${songName}`;
        btn.setAttribute("aria-label", (active ? "Pause " : "Play ") + songName);
      }
    });
    $("st-prev-btn").disabled = state.playIndex <= 0;
    $("st-next-btn").disabled = state.playIndex < 0 || state.playIndex >= state.playQueue.length - 1;
  }

  // ------------------------------------------------------------ data loading

  async function loadData() {
    if (state.loading) return;
    state.loading = true;
    $("st-error").hidden = true;
    $("st-reload-btn").disabled = true;
    try {
      const [songsRes, playlistsRes, info] = await Promise.all([
        api("/api/v1/songs?limit=10000"),
        api("/api/v1/playlists").catch(() => null),
        api("/api/v1/info").catch(() => null),
      ]);
      state.songs = songsRes.songs || [];
      state.songsById = new Map(state.songs.map((s) => [s.id, s]));
      state.playlists = Array.isArray(playlistsRes) ? playlistsRes : ((playlistsRes && playlistsRes.playlists) || []);
      state.playlistMembersByPlaylistId = new Map();
      state.memberships = new Map();
      for (const pl of state.playlists) {
        const memberIds = new Set();
        for (const t of (pl.tracks || [])) {
          const sid = t && t.song_id;
          if (!sid) continue;
          memberIds.add(sid);
          if (!state.memberships.has(sid)) state.memberships.set(sid, new Set());
          state.memberships.get(sid).add(pl.name || "");
        }
        state.playlistMembersByPlaylistId.set(pl.id, memberIds);
      }
      if (info && info.music_dir) {
        $("songs-dir-pill").textContent = info.music_dir;
      }
      $("songs-count-pill").textContent = `${state.songs.length} song${state.songs.length === 1 ? "" : "s"}`;
      populatePlaylistFilter();
      renderTable();
    } catch (err) {
      $("st-error").textContent = `Could not load songs: ${err.message}`;
      $("st-error").hidden = false;
    } finally {
      state.loading = false;
      $("st-reload-btn").disabled = false;
    }
  }

  function refreshOneSong(updated) {
    if (!updated || !updated.id) return;
    const idx = state.songs.findIndex((s) => s.id === updated.id);
    if (idx >= 0) state.songs[idx] = updated;
    state.songsById.set(updated.id, updated);
    renderTable();
  }

  // ------------------------------------------------------------ events & init

  function bindEvents() {
    $("st-columns-btn").addEventListener("click", (ev) => {
      ev.stopPropagation();
      setColumnsOpen(!isColumnsOpen());
    });

    document.addEventListener("click", (ev) => {
      if (!isColumnsOpen()) return;
      if (!ev.target.closest("#st-col-picker-wrap")) setColumnsOpen(false);
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && isColumnsOpen()) {
        setColumnsOpen(false);
        $("st-columns-btn").focus();
      }
    });

    $("st-col-list").addEventListener("change", (ev) => {
      const cb = ev.target.closest(".st-col-toggle");
      if (!cb) return;
      const key = cb.dataset.colKey;
      if (!COLUMN_MAP.has(key)) return;
      if (cb.checked) state.visibleCols.add(key);
      else state.visibleCols.delete(key);
      saveColumnPrefs();
      syncColumnPanelChrome();
      renderTable();
    });

    $("st-cols-default").addEventListener("click", () => setColumns(DEFAULT_COLS));
    $("st-cols-all").addEventListener("click", () => setColumns(COLUMNS.map((c) => c.key)));
    $("st-cols-none").addEventListener("click", () => setColumns([]));

    $("st-thead").addEventListener("click", (ev) => {
      const th = ev.target.closest("[data-sort-key]");
      if (!th) return;
      const key = th.dataset.sortKey;
      if (state.sortKey === key) {
        state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      } else {
        state.sortKey = key;
        state.sortDir = "asc";
      }
      renderTable();
    });

    $("st-tbody").addEventListener("click", (ev) => {
      const playBtn = ev.target.closest("[data-st-play]");
      if (playBtn) {
        ev.preventDefault();
        ev.stopPropagation();
        togglePlaySong(playBtn.dataset.stPlay);
      }
    });

    let searchTimer = null;
    $("st-search").addEventListener("input", (ev) => {
      clearTimeout(searchTimer);
      const val = ev.target.value;
      searchTimer = setTimeout(() => {
        state.search = val;
        renderTable();
      }, 90);
    });

    $("st-status").addEventListener("change", (ev) => {
      state.statusFilter = ev.target.value;
      renderTable();
    });

    $("st-playlist").addEventListener("change", (ev) => {
      state.playlistFilter = ev.target.value;
      renderTable();
    });

    $("st-reload-btn").addEventListener("click", () => loadData());

    const audio = $("st-audio");
    audio.addEventListener("ended", () => {
      if (state.playIndex >= 0 && state.playIndex + 1 < state.playQueue.length) stepTrack(1);
      else updatePlayHighlight();
    });
    audio.addEventListener("play", updatePlayHighlight);
    audio.addEventListener("pause", updatePlayHighlight);
    $("st-prev-btn").addEventListener("click", () => stepTrack(-1));
    $("st-next-btn").addEventListener("click", () => stepTrack(1));
    $("st-close-player").addEventListener("click", closePlayer);
  }

  function init() {
    state.playlistMembersByPlaylistId = new Map();
    loadColumnPrefs();
    renderColumnPanelList();
    const handleSongUpdated = (updated) => {
      refreshOneSong(updated);
      // Keep any queued playback titles in sync with edited metadata.
      state.playQueue = state.playQueue.map((s) => state.songsById.get(s.id) || s);
      if (state.playIndex >= 0 && state.playQueue[state.playIndex]) {
        const cur = state.playQueue[state.playIndex];
        $("st-player-title").textContent = cur.title || aud(cur).filename || "Untitled";
      }
    };

    if (window.BragiManualMatch) {
      window.BragiManualMatch.init({ onMatched: handleSongUpdated });
    }

    if (window.BragiMetadataModal) {
      window.BragiMetadataModal.init({
        showManualMatch: true,
        onManualMatch: (songId) => {
          if (window.BragiManualMatch) window.BragiManualMatch.open(songId);
        },
        onDeleted: () => loadData(),
        onChanged: (updated) => handleSongUpdated(updated),
      });
    }
    bindEvents();
    loadData();
  }

  window.BragiSongsTable = {
    reload: loadData,
    getVisibleColumns: () => visibleColumnDescriptors().map((c) => c.key),
    setColumns: (keys) => setColumns(keys),
    getDefaultColumns: () => [...DEFAULT_COLS],
    getAllColumns: () => COLUMNS.map((c) => ({ key: c.key, label: c.label, group: c.group })),
    getFilteredIds: () => state.filtered.map((s) => s.id),
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
