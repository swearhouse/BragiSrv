"use strict";

/**
 * Options page (/options).
 * Currently hosts the CORS origins editor; structured so additional option cards
 * can be added cleanly. Exposes window.BragiOptions for inspection/tests.
 */
(function () {
  const state = {
    saved: { cors_origins: [] },
    draft: { cors_origins: [] },
    saving: false,
    loaded: false,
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
    try { data = await res.json(); } catch (_err) {}
    if (!res.ok) {
      throw new Error((data && data.error) || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

  function isDirty() {
    return JSON.stringify(state.saved.cors_origins) !== JSON.stringify(state.draft.cors_origins);
  }

  function isValidOriginClient(origin) {
    if (origin === "*") return true;
    try {
      const u = new URL(origin);
      if (u.protocol !== "http:" && u.protocol !== "https:") return false;
      if (!u.host || u.username || u.password) return false;
      // Only origin allowed (pathname "/" after trimming is fine)
      return u.pathname === "/" && !u.search && !u.hash;
    } catch (_err) {
      return false;
    }
  }

  function normalizeClient(raw) {
    const items = String(raw || "").split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean);
    const added = [];
    const rejected = [];
    for (let s of items) {
      if (s !== "*") s = s.replace(/\/+$/, "");
      if (!isValidOriginClient(s)) {
        rejected.push(s);
        continue;
      }
      const exists = state.draft.cors_origins.some((x) => x.toLowerCase() === s.toLowerCase());
      if (!exists) {
        state.draft.cors_origins.push(s);
        added.push(s);
      }
    }
    return { added, rejected };
  }

  function showFeedback(text, kind = "ok") {
    const box = $("cors-feedback");
    box.textContent = text;
    box.className = `cors-feedback ${kind === "error" ? "form-error" : "cors-ok"}`;
    box.hidden = false;
  }

  function hideFeedback() {
    const box = $("cors-feedback");
    box.hidden = true;
  }

  function renderStatusChrome() {
    const origins = state.draft.cors_origins;
    const badge = $("cors-status-badge");
    if (!origins.length) {
      badge.textContent = "CORS disabled";
      badge.className = "st-badge st-unmatched";
    } else if (origins.includes("*")) {
      badge.textContent = "CORS: allow all (*)";
      badge.className = "st-badge st-ignored";
      badge.style.color = "var(--accent)";
    } else {
      badge.textContent = `CORS enabled (${origins.length})`;
      badge.className = "st-badge st-matched";
      badge.style.color = "";
    }

    const dirty = isDirty();
    const savePill = $("opt-save-pill");
    savePill.textContent = state.saving ? "Saving…" : (dirty ? "Unsaved changes" : "Saved ✓");
    savePill.classList.toggle("ok", !dirty && !state.saving);

    $("cors-save-btn").disabled = !dirty || state.saving || !state.loaded;
    $("cors-reset-btn").disabled = !dirty || state.saving || !state.loaded;

    const exampleOrigin = origins.find((o) => o !== "*") || origins[0] || "http://192.168.68.50:5173";
    const base = location.origin;
    $("cors-example-code").textContent =
      `// From web app hosted at ${exampleOrigin}\n` +
      `const r = await fetch("${base}/api/v1/songs?limit=20&compact=1");\n` +
      `const { songs } = await r.json();`;
  }

  function renderOriginsList() {
    const list = $("cors-origins-list");
    const origins = state.draft.cors_origins;
    if (!origins.length) {
      list.innerHTML = `<div class="empty" style="padding:14px;font-size:0.82rem;">No origins configured — cross-origin browser requests are blocked by CORS.</div>`;
    } else {
      list.innerHTML = origins.map((origin, idx) => `
        <div class="cors-origin-item">
          <span class="cors-origin-text ${origin === "*" ? "cors-wildcard" : ""}">${esc(origin)}</span>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-rm-idx="${idx}" title="Remove ${esc(origin)}" aria-label="Remove ${esc(origin)}" ${state.saving ? "disabled" : ""}>&#10005;</button>
        </div>
      `).join("");
    }
    renderStatusChrome();
  }

  async function saveOptions() {
    if (state.saving || !isDirty()) return;
    state.saving = true;
    hideFeedback();
    renderStatusChrome();
    try {
      const updated = await api("/api/v1/options", {
        method: "PUT",
        body: { cors_origins: state.draft.cors_origins },
      });
      state.saved.cors_origins = (updated.cors_origins || []).slice();
      state.draft.cors_origins = (updated.cors_origins || []).slice();
      renderOriginsList();
      showFeedback(
        state.saved.cors_origins.length
          ? `Saved! CORS headers are now active for ${state.saved.cors_origins.join(", ")} — no restart needed.`
          : "Saved! CORS is now disabled — cross-origin browser requests are blocked."
      );
    } catch (err) {
      showFeedback(err.message, "error");
    } finally {
      state.saving = false;
      renderStatusChrome();
    }
  }

  async function loadOptions() {
    try {
      const data = await api("/api/v1/options");
      state.saved.cors_origins = (data.cors_origins || []).slice();
      state.draft.cors_origins = (data.cors_origins || []).slice();
      state.loaded = true;
      renderOriginsList();
    } catch (err) {
      showFeedback(`Could not load options: ${err.message}`, "error");
    }

    api("/api/v1/info").then((info) => {
      if (info && info.music_dir) $("opt-dir-pill").textContent = info.music_dir;
    }).catch(() => { $("opt-dir-pill").textContent = "Music share"; });
  }

  function bindEvents() {
    $("cors-add-btn").addEventListener("click", () => {
      const input = $("cors-add-input");
      const { rejected } = normalizeClient(input.value);
      if (rejected.length) {
        showFeedback(`Skipped invalid origin(s): ${rejected.join(", ")}`, "error");
      } else {
        hideFeedback();
      }
      input.value = "";
      renderOriginsList();
      input.focus();
    });

    $("cors-add-input").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        $("cors-add-btn").click();
      }
    });

    $("cors-origins-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-rm-idx]");
      if (!btn) return;
      const idx = Number(btn.dataset.rmIdx);
      if (idx >= 0 && idx < state.draft.cors_origins.length) {
        state.draft.cors_origins.splice(idx, 1);
        hideFeedback();
        renderOriginsList();
      }
    });

    $("cors-add-current-btn").addEventListener("click", () => {
      normalizeClient(location.origin);
      hideFeedback();
      renderOriginsList();
    });

    $("cors-allow-all-btn").addEventListener("click", () => {
      state.draft.cors_origins = ["*"];
      hideFeedback();
      renderOriginsList();
      showFeedback("Draft set to '*' (allow all). Click Save CORS settings to apply.");
    });

    $("cors-clear-btn").addEventListener("click", () => {
      state.draft.cors_origins = [];
      hideFeedback();
      renderOriginsList();
    });

    $("cors-save-btn").addEventListener("click", saveOptions);

    $("cors-reset-btn").addEventListener("click", () => {
      state.draft.cors_origins = state.saved.cors_origins.slice();
      hideFeedback();
      renderOriginsList();
    });

    document.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        ev.preventDefault();
        saveOptions();
      }
    });
  }

  window.BragiOptions = {
    reload: loadOptions,
    save: saveOptions,
    getDraft: () => state.draft.cors_origins.slice(),
    getSaved: () => state.saved.cors_origins.slice(),
    isDirty,
  };

  bindEvents();
  loadOptions();
})();
