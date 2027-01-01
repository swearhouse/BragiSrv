"use strict";

/**
 * Self-contained Manual match modal for pages that do not load Library's review
 * modal (Playlists /playlists and Songs table /songs).
 * Exposes window.BragiManualMatch.init / open / close / isOpen.
 */
(function () {
  const state = {
    open: false,
    song: null,
    saving: false,
    token: 0,
    lastSavedSong: null,
  };
  let hooks = { onMatched: null };
  let bound = false;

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
    try { data = await res.json(); } catch (_err) {}
    if (!res.ok) {
      throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

  function basenameNoExt(relPath) {
    const name = String(relPath || "").split("/").pop() || "";
    const idx = name.lastIndexOf(".");
    return idx > 0 ? name.slice(0, idx) : name;
  }

  function fmtShortDur(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return null;
    const s = Math.max(0, Math.round(Number(sec)));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }

  function sourceBadges(sources) {
    return (sources || []).map((s) => `<span class="source-badge ${esc(s)}">${esc(s)}</span>`).join(" ");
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

  function buildDefaultQuery(song) {
    const title = (song.title && String(song.title).trim()) || basenameNoExt(song.audio && song.audio.filename);
    const artist = song.artist ? String(song.artist).trim() : "";
    return artist ? `${title} ${artist}` : title;
  }

  async function syncSources() {
    try {
      const options = await api("/api/v1/options");
      const enabled = options.enrichment_sources || {};
      for (const [source, id] of Object.entries({
        deezer: "mm-src-deezer",
        musicbrainz: "mm-src-mb",
        discogs: "mm-src-discogs",
      })) {
        const input = $(id);
        if (!input) continue;
        input.disabled = enabled[source] === false;
        if (input.disabled) input.checked = false;
      }
    } catch (_err) {}
  }

  function isOpen() {
    return state.open;
  }

  function open(songId) {
    if (!songId) return;
    const token = ++state.token;
    state.saving = false;
    state.lastSavedSong = null;

    api(`/api/v1/songs/${encodeURIComponent(songId)}`).then((song) => {
      if (token !== state.token) return;
      state.song = song;
      state.open = true;

      const labelTitle = song.title || (song.audio && song.audio.filename) || "Untitled";
      const currentDuration = fmtShortDur(song.audio && song.audio.duration);
      $("mm-target-label").innerHTML = `Matching: <strong style="color:var(--text)">${esc(labelTitle)}${song.artist ? " — " + esc(song.artist) : ""}</strong>${currentDuration ? ` · Current track duration: <strong>${esc(currentDuration)}</strong>` : ""}`;
      $("mm-sub").textContent = "Search enabled metadata services and pick the right track to apply. Genres shown on each result.";
      $("mm-query-input").value = buildDefaultQuery(song);
      $("mm-warnings").innerHTML = "";
      $("mm-results").innerHTML = `<div class="muted-inline">Review or edit the search terms above, then click <strong>Search</strong> (or press Enter) to find candidates. Nothing has been searched yet.</div>`;
      $("mm-search-view").hidden = false;
      $("mm-saved-view").hidden = true;
      $("mm-saved-view").innerHTML = "";
      $("mm-search-btn").disabled = false;

      const modal = $("manual-match-modal");
      modal.hidden = false;
      document.body.style.overflow = "hidden";

      const inp = $("mm-query-input");
      inp.focus();
      inp.select();
    }).catch((err) => {
      showToast(`Could not open manual match: ${err.message}`, "error");
    });
  }

  function close() {
    state.open = false;
    state.token++;
    const modal = $("manual-match-modal");
    if (modal) modal.hidden = true;
    if (!document.getElementById("metadata-modal") || document.getElementById("metadata-modal").hidden) {
      document.body.style.overflow = "";
    }
  }

  async function runSearch() {
    if (state.saving) return;
    const query = $("mm-query-input").value.trim();
    const sources = [];
    if ($("mm-src-deezer").checked && !$("mm-src-deezer").disabled) sources.push("deezer");
    if ($("mm-src-mb").checked && !$("mm-src-mb").disabled) sources.push("musicbrainz");
    if ($("mm-src-discogs").checked && !$("mm-src-discogs").disabled) sources.push("discogs");

    const resBox = $("mm-results");
    if (!query) {
      resBox.innerHTML = `<div class="form-error">Enter a search query first.</div>`;
      return;
    }
    if (!sources.length) {
      resBox.innerHTML = `<div class="form-error">Select at least one enabled metadata source.</div>`;
      return;
    }

    const searchBtn = $("mm-search-btn");
    searchBtn.disabled = true;
    resBox.innerHTML = `<div class="muted-inline">Searching ${esc(sources.join(" & "))}…</div>`;
    $("mm-warnings").innerHTML = "";

    try {
      const data = await api("/api/v1/enrich/search", {
        method: "POST",
        body: { query, sources, limit: 10 },
      });
      const candidates = data.candidates || [];
      if (data.warnings && data.warnings.length) {
        $("mm-warnings").innerHTML = `<div class="form-error">${data.warnings.map((w) => esc(w)).join("<br>")}</div>`;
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
          <div class="candidate-item">
            ${thumb}
            <div class="cand-info">
              <div class="cand-meta-top">${sourceBadges([c.source])}${scoreTxt ? `<span class="muted-inline">${esc(scoreTxt)}</span>` : ""}${link}</div>
              <div class="cand-title">${esc(c.title || "Untitled")}</div>
              <div class="cand-sub">${esc(subParts)}</div>
              ${genreChips}
            </div>
            <button type="button" class="btn btn-accept btn-sm" data-mm-source="${esc(c.source)}" data-mm-candidate="${esc(c.candidate_id)}">Use this match</button>
          </div>`;
      }).join("");
    } catch (err) {
      resBox.innerHTML = `<div class="form-error">${esc(err.message)}</div>`;
    } finally {
      searchBtn.disabled = false;
    }
  }

  async function applyMatch(source, candidateId) {
    if (state.saving || !state.song || !state.song.id) return;
    state.saving = true;
    const songId = state.song.id;
    const token = state.token;
    const resBox = $("mm-results");

    resBox.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    $("mm-search-btn").disabled = true;
    resBox.insertAdjacentHTML(
      "afterbegin",
      `<div class="empty" id="mm-saving-note" style="margin-bottom:10px;color:var(--accent);">Saving match &amp; downloading cover art… (this can take a few seconds)</div>`
    );

    try {
      const updated = await api(`/api/v1/songs/${encodeURIComponent(songId)}/match`, {
        method: "POST",
        body: { source, candidate_id: candidateId, fetch_artwork: true },
      });
      state.saving = false;
      state.lastSavedSong = updated;

      if (typeof hooks.onMatched === "function") {
        try { await hooks.onMatched(updated); } catch (_err) {}
      }

      if (!state.open || token !== state.token) return;

      $("mm-search-view").hidden = true;
      const savedView = $("mm-saved-view");
      savedView.hidden = false;
      savedView.innerHTML = `
        <div class="meta-section" style="border-color:rgba(74,222,128,0.45);padding:18px;text-align:center;">
          <div style="font-size:2rem;color:var(--green);line-height:1;margin-bottom:8px;">&#10003;</div>
          <div style="font-size:1.05rem;font-weight:700;margin-bottom:6px;">Saved &amp; marked as matched</div>
          <div class="muted-inline">Sidecar JSON, MP3 tags, cover art, and the green &#10003; Matched badge are updated.</div>
        </div>
        <div class="compare-card" style="margin-top:12px;">
          ${metaRow("Title", plain(updated.title))}
          ${metaRow("Artist", plain(updated.artist))}
          ${metaRow("Album", plain(updated.album))}
          ${metaRow("Year", plain(updated.year))}
          ${metaRow("Genres", chips(updated.genres))}
          ${metaRow("ISRC", plain(updated.isrc))}
          ${metaRow("BPM", plain(updated.bpm))}
          ${metaRow("Matched", yesNo(updated.library ? updated.library.matched : true))}
        </div>
        <div class="review-actions" style="justify-content:center;margin-top:14px;">
          <button type="button" class="btn btn-accept" data-mm-action="done">Done</button>
          <button type="button" class="btn btn-ghost" data-mm-action="view-meta">View saved metadata</button>
          <button type="button" class="btn btn-ghost" data-mm-action="again">Match again</button>
        </div>`;
      showToast("Manual match saved & marked as matched.");
    } catch (err) {
      state.saving = false;
      if (!state.open || token !== state.token) return;
      const note = $("mm-saving-note");
      if (note) note.remove();
      $("mm-search-btn").disabled = false;
      resBox.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      resBox.insertAdjacentHTML("afterbegin", `<div class="form-error" style="margin-bottom:10px;">${esc(err.message)}</div>`);
    }
  }

  function bindEvents() {
    if (bound) return;
    bound = true;

    $("mm-close").addEventListener("click", close);
    $("mm-search-btn").addEventListener("click", runSearch);

    $("mm-query-input").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runSearch();
      }
    });

    $("mm-results").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-mm-source]");
      if (btn && !state.saving) applyMatch(btn.dataset.mmSource, btn.dataset.mmCandidate);
    });

    $("mm-saved-view").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-mm-action]");
      if (!btn) return;
      const action = btn.dataset.mmAction;
      if (action === "done") {
        close();
      } else if (action === "view-meta") {
        const s = state.lastSavedSong || state.song;
        const path = s && s.audio ? s.audio.path : null;
        close();
        if (path && window.BragiMetadataModal) window.BragiMetadataModal.open(path);
      } else if (action === "again") {
        $("mm-saved-view").hidden = true;
        $("mm-search-view").hidden = false;
        $("mm-results").querySelectorAll("button").forEach((b) => { b.disabled = false; });
        $("mm-search-btn").disabled = false;
      }
    });

    const modalEl = $("manual-match-modal");
    let downOutside = false;
    modalEl.addEventListener("mousedown", (ev) => { downOutside = ev.target === modalEl; });
    modalEl.addEventListener("click", (ev) => {
      if (downOutside && ev.target === modalEl && !state.saving) close();
      downOutside = false;
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape" || !state.open) return;
      if (state.saving) return;
      close();
    });
  }

  window.BragiManualMatch = {
    init(options = {}) {
      hooks = Object.assign(hooks, options);
      bindEvents();
      syncSources();
    },
    open(songId) {
      open(songId);
    },
    close() {
      close();
    },
    isOpen() {
      return state.open;
    },
  };
})();
