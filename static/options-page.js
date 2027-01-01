"use strict";

/**
 * Options page (/options).
 * Card 1: CORS origins. Card 2: simple cleartext username/password login users.
 * Structured so additional option cards can be added cleanly.
 * Exposes window.BragiOptions for inspection/tests.
 */
(function () {
  function clone(v) { return JSON.parse(JSON.stringify(v)); }

  const state = {
    saved: { cors_origins: [] },
    draft: { cors_origins: [] },
    saving: false,
    loaded: false,

    authSaved: { enabled: false, protect_api: false, users: [] },
    authDraft: { enabled: false, protect_api: false, users: [] },
    authSaving: false,
    authLoaded: false,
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

  function authIsDirty() {
    return JSON.stringify(state.authSaved) !== JSON.stringify(state.authDraft);
  }

  function isValidOriginClient(origin) {
    if (origin === "*") return true;
    try {
      const u = new URL(origin);
      if (u.protocol !== "http:" && u.protocol !== "https:") return false;
      if (!u.host || u.username || u.password) return false;
      return u.pathname === "/" && !u.search && !u.hash;
    } catch (_err) {
      return false;
    }
  }

  function normalizeClient(raw) {
    const items = String(raw || "").split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean);
    const rejected = [];
    for (let s of items) {
      if (s !== "*") s = s.replace(/\/+$/, "");
      if (!isValidOriginClient(s)) {
        rejected.push(s);
        continue;
      }
      const exists = state.draft.cors_origins.some((x) => x.toLowerCase() === s.toLowerCase());
      if (!exists) state.draft.cors_origins.push(s);
    }
    return { rejected };
  }

  function showCorsFeedback(text, kind = "ok") {
    const box = $("cors-feedback");
    box.textContent = text;
    box.className = `cors-feedback ${kind === "error" ? "form-error" : "cors-ok"}`;
    box.hidden = false;
  }

  function hideCorsFeedback() {
    const box = $("cors-feedback");
    box.hidden = true;
  }

  function showAuthFeedback(text, kind = "ok") {
    const box = $("auth-feedback");
    box.textContent = text;
    box.className = `cors-feedback ${kind === "error" ? "form-error" : "cors-ok"}`;
    box.hidden = false;
  }

  function hideAuthFeedback() {
    const box = $("auth-feedback");
    box.hidden = true;
  }

  function renderStatusChrome() {
    // CORS badge + controls
    const origins = state.draft.cors_origins;
    const badge = $("cors-status-badge");
    badge.style.color = "";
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
    }

    $("cors-save-btn").disabled = !isDirty() || state.saving || !state.loaded;
    $("cors-reset-btn").disabled = !isDirty() || state.saving || !state.loaded;

    const exampleOrigin = origins.find((o) => o !== "*") || origins[0] || "http://192.168.68.50:5173";
    const base = location.origin;
    $("cors-example-code").textContent =
      `// From web app hosted at ${exampleOrigin}\n` +
      `const r = await fetch("${base}/api/v1/songs?limit=20&compact=1");\n` +
      `const { songs } = await r.json();`;

    // Auth badge + controls
    const ab = $("auth-status-badge");
    ab.style.color = "";
    const effectiveOn = Boolean(state.authDraft.enabled && state.authDraft.users.length);
    const suffix = authIsDirty() ? " (unsaved)" : "";
    if (effectiveOn) {
      ab.textContent = `Login required (${state.authDraft.users.length})${suffix}`;
      ab.className = "st-badge st-matched";
    } else {
      ab.textContent = (state.authDraft.enabled ? "Login off (0 users)" : "Login disabled") + suffix;
      ab.className = "st-badge st-unmatched";
    }

    $("auth-enabled").checked = Boolean(state.authDraft.enabled);
    $("auth-protect-api").checked = Boolean(state.authDraft.protect_api);
    $("auth-save-btn").disabled = !authIsDirty() || state.authSaving || !state.authLoaded;
    $("auth-reset-btn").disabled = !authIsDirty() || state.authSaving || !state.authLoaded;

    // Topbar overall save pill reflects either card.
    const anyDirty = isDirty() || authIsDirty();
    const anySaving = state.saving || state.authSaving;
    const savePill = $("opt-save-pill");
    savePill.textContent = anySaving ? "Saving…" : (anyDirty ? "Unsaved changes" : "Saved ✓");
    savePill.classList.toggle("ok", !anyDirty && !anySaving);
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

  function renderAuthUsersList() {
    const box = $("auth-users-list");
    const users = state.authDraft.users;
    if (!users.length) {
      box.innerHTML = `<div class="empty" style="padding:12px;font-size:0.82rem;">No users yet — add one below. Login stays off while there are no users.</div>`;
    } else {
      box.innerHTML = users.map((u, idx) => `
        <div class="auth-user-row">
          <div class="auth-user-name" title="${esc(u.username)}">${esc(u.username)}</div>
          <input type="text" class="auth-pw-input" data-user-idx="${idx}" value="${esc(u.password)}" aria-label="Password for ${esc(u.username)}" title="Password (saved in cleartext in auth.json)" autocomplete="off" spellcheck="false">
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-rm-user="${idx}" title="Remove user ${esc(u.username)}" aria-label="Remove user ${esc(u.username)}">&#10005;</button>
        </div>
      `).join("");
    }
    renderStatusChrome();
  }

  async function saveOptions() {
    if (state.saving || !isDirty()) return;
    state.saving = true;
    hideCorsFeedback();
    renderStatusChrome();
    try {
      const updated = await api("/api/v1/options", {
        method: "PUT",
        body: { cors_origins: state.draft.cors_origins },
      });
      state.saved.cors_origins = (updated.cors_origins || []).slice();
      state.draft.cors_origins = (updated.cors_origins || []).slice();
      renderOriginsList();
      showCorsFeedback(
        state.saved.cors_origins.length
          ? `Saved! CORS headers are now active for ${state.saved.cors_origins.join(", ")} — no restart needed.`
          : "Saved! CORS is now disabled — cross-origin browser requests are blocked."
      );
    } catch (err) {
      showCorsFeedback(err.message, "error");
    } finally {
      state.saving = false;
      renderStatusChrome();
    }
  }

  async function saveAuth() {
    if (state.authSaving || !authIsDirty()) return;
    if (state.authDraft.enabled && !state.authDraft.users.length) {
      showAuthFeedback("Add at least one user before enabling login (or untick Require login).", "error");
      return;
    }
    for (const u of state.authDraft.users) {
      if (!u.password) {
        showAuthFeedback(`Password for '${u.username}' cannot be empty.`, "error");
        return;
      }
    }

    state.authSaving = true;
    hideAuthFeedback();
    renderStatusChrome();
    try {
      const updated = await api("/api/v1/auth", {
        method: "PUT",
        body: {
          enabled: Boolean(state.authDraft.enabled),
          protect_api: Boolean(state.authDraft.protect_api),
          users: clone(state.authDraft.users),
        },
      });
      state.authSaved = clone({ enabled: updated.enabled, protect_api: Boolean(updated.protect_api), users: updated.users || [] });
      state.authDraft = clone(state.authSaved);
      renderAuthUsersList();
      showAuthFeedback(
        state.authSaved.enabled
          ? "Saved to .bragisrv/auth.json — active immediately. You can sign in or switch user here: "
          : "Saved to .bragisrv/auth.json — login is now disabled (open access)."
      );
      if (state.authSaved.enabled) {
        const link = document.createElement("a");
        link.href = "/login";
        link.className = "auth-open-login-link";
        link.textContent = "Open login page →";
        link.style.fontWeight = "700";
        link.style.textDecoration = "underline";
        $("auth-feedback").appendChild(link);
      }
    } catch (err) {
      showAuthFeedback(err.message, "error");
    } finally {
      state.authSaving = false;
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
      showCorsFeedback(`Could not load options: ${err.message}`, "error");
    }

    api("/api/v1/info").then((info) => {
      if (info && info.music_dir) $("opt-dir-pill").textContent = info.music_dir;
    }).catch(() => { $("opt-dir-pill").textContent = "Music share"; });
  }

  async function loadAuth() {
    try {
      const data = await api("/api/v1/auth");
      state.authSaved = clone({ enabled: Boolean(data.enabled), protect_api: Boolean(data.protect_api), users: data.users || [] });
      state.authDraft = clone(state.authSaved);
      state.authLoaded = true;
      renderAuthUsersList();
    } catch (err) {
      showAuthFeedback(`Could not load users: ${err.message}`, "error");
    }
  }

  function bindEvents() {
    // CORS events
    $("cors-add-btn").addEventListener("click", () => {
      const input = $("cors-add-input");
      const { rejected } = normalizeClient(input.value);
      if (rejected.length) showCorsFeedback(`Skipped invalid origin(s): ${rejected.join(", ")}`, "error");
      else hideCorsFeedback();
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
        hideCorsFeedback();
        renderOriginsList();
      }
    });

    $("cors-add-current-btn").addEventListener("click", () => {
      normalizeClient(location.origin);
      hideCorsFeedback();
      renderOriginsList();
    });

    $("cors-allow-all-btn").addEventListener("click", () => {
      state.draft.cors_origins = ["*"];
      hideCorsFeedback();
      renderOriginsList();
      showCorsFeedback("Draft set to '*' (allow all). Click Save CORS settings to apply.");
    });

    $("cors-clear-btn").addEventListener("click", () => {
      state.draft.cors_origins = [];
      hideCorsFeedback();
      renderOriginsList();
    });

    $("cors-save-btn").addEventListener("click", saveOptions);

    $("cors-reset-btn").addEventListener("click", () => {
      state.draft.cors_origins = state.saved.cors_origins.slice();
      hideCorsFeedback();
      renderOriginsList();
    });

    // Auth events
    $("auth-enabled").addEventListener("change", (ev) => {
      state.authDraft.enabled = Boolean(ev.target.checked);
      hideAuthFeedback();
      renderStatusChrome();
    });

    $("auth-protect-api").addEventListener("change", (ev) => {
      state.authDraft.protect_api = Boolean(ev.target.checked);
      hideAuthFeedback();
      renderStatusChrome();
    });

    $("auth-users-list").addEventListener("input", (ev) => {
      const inp = ev.target.closest(".auth-pw-input");
      if (!inp) return;
      const idx = Number(inp.dataset.userIdx);
      if (idx >= 0 && idx < state.authDraft.users.length) {
        state.authDraft.users[idx].password = inp.value;
        renderStatusChrome(); // update Save state without touching input focus
      }
    });

    $("auth-users-list").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-rm-user]");
      if (!btn) return;
      const idx = Number(btn.dataset.rmUser);
      if (idx >= 0 && idx < state.authDraft.users.length) {
        state.authDraft.users.splice(idx, 1);
        hideAuthFeedback();
        renderAuthUsersList();
      }
    });

    $("auth-add-user-btn").addEventListener("click", () => {
      const uInput = $("auth-new-username");
      const pInput = $("auth-new-password");
      const username = uInput.value.trim();
      const password = pInput.value;
      if (!username || !password) {
        showAuthFeedback("Enter both a username and a password.", "error");
        return;
      }
      if (state.authDraft.users.some((u) => u.username.toLowerCase() === username.toLowerCase())) {
        showAuthFeedback(`User '${username}' already exists. Edit the password in the list above or remove it first.`, "error");
        return;
      }
      const wasEmpty = state.authDraft.users.length === 0;
      state.authDraft.users.push({ username, password });
      if (wasEmpty && !state.authDraft.enabled) {
        state.authDraft.enabled = true; // convenience: adding first user turns login on by default
      }
      uInput.value = "";
      pInput.value = "";
      hideAuthFeedback();
      renderAuthUsersList();
      showAuthFeedback(`Added '${username}' to draft. Click Save users & login settings to apply.`);
      uInput.focus();
    });

    $("auth-new-password").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        $("auth-add-user-btn").click();
      }
    });

    $("auth-save-btn").addEventListener("click", saveAuth);

    $("auth-reset-btn").addEventListener("click", () => {
      state.authDraft = clone(state.authSaved);
      hideAuthFeedback();
      renderAuthUsersList();
    });

    document.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
        ev.preventDefault();
        if (isDirty()) saveOptions();
        if (authIsDirty()) saveAuth();
      }
    });
  }

  window.BragiOptions = {
    reload: () => { loadOptions(); loadAuth(); },
    save: saveOptions,
    saveAuth: saveAuth,
    getDraft: () => state.draft.cors_origins.slice(),
    getSaved: () => state.saved.cors_origins.slice(),
    isDirty,
    getAuthDraft: () => clone(state.authDraft),
  };

  bindEvents();
  loadOptions();
  loadAuth();
})();
