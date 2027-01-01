from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from library import LibraryStore

from test_enrich import write_test_song


@pytest.fixture
def auth_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp3 = write_test_song(music, "Song.mp3", "Song", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    settings = Settings(music_dir=music)
    app = create_app(settings=settings, store=store, background_scan=False)
    app.testing = True
    return {
        "client": app.test_client(),
        "app": app,
        "music": music,
        "settings": settings,
        "store": store,
        "mp3": mp3,
    }


def _basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def test_auth_disabled_by_default_and_login_redirects_home(auth_env):
    c = auth_env["client"]
    assert c.get("/").status_code == 200
    assert c.get("/api/v1/songs").status_code == 200
    assert c.get("/options").status_code == 200
    # /login when disabled redirects to /
    r = c.get("/login")
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    # GET auth config returns disabled + empty users
    cfg = c.get("/api/v1/auth").get_json()
    assert cfg == {"enabled": False, "protect_api": False, "users": []}


def test_enable_users_cleartext_json_login_logout_and_pages(auth_env):
    c, music, settings, store = auth_env["client"], auth_env["music"], auth_env["settings"], auth_env["store"]

    # Enable via API before login (bootstrap when disabled).
    r = c.put("/api/v1/auth", json={
        "enabled": True,
        "protect_api": True,
        "users": [{"username": "alice", "password": "CleartextPass!42"}, {"username": "bob", "password": "bobpw"}],
    })
    assert r.status_code == 200, r.get_json()

    # File exists and literally contains cleartext password (no hashing).
    auth_file = music / ".bragisrv" / "auth.json"
    raw_text = auth_file.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    assert data["enabled"] is True
    assert {"username": "alice", "password": "CleartextPass!42"} in data["users"]
    assert "CleartextPass!42" in raw_text

    # Unauthenticated HTML pages redirect to /login with next= preserved.
    r_home = c.get("/playlists?x=1")
    assert r_home.status_code == 302 and "/login?next=" in r_home.headers["Location"]
    r_root = c.get("/")
    assert r_root.status_code == 302 and "next=/" in r_root.headers["Location"]

    # API returns 401 JSON with WWW-Authenticate header, not HTML redirect.
    r_api = c.get("/api/v1/songs")
    assert r_api.status_code == 401 and r_api.is_json
    assert "WWW-Authenticate" in r_api.headers

    # Exempt paths remain open: healthz (Docker healthcheck!), static CSS, CORS preflight.
    assert c.get("/healthz").status_code == 200
    assert c.get("/static/style.css").status_code == 200
    pre = c.options("/api/v1/songs", headers={"Origin": "https://app.example", "Access-Control-Request-Method": "GET"})
    assert pre.status_code in (200, 204)

    # Wrong password -> 401 with clear message, no session.
    bad = c.post("/login", data={"username": "alice", "password": "wrong", "next": "/"})
    assert bad.status_code == 401
    assert b"Invalid username or password" in bad.data
    assert c.get("/").status_code == 302

    # Open redirect protection: external next URLs are ignored.
    bad_next = c.post("/login", data={"username": "alice", "password": "CleartextPass!42", "next": "https://evil.example"})
    assert bad_next.status_code == 302
    loc = bad_next.headers["Location"]
    assert not loc.startswith("http") and loc.startswith("/")
    # Already logged in now -> /login GET redirects straight away.
    assert c.get("/login").status_code == 302

    # Session works for pages and API + Log out pill shown on page.
    home = c.get("/")
    assert home.status_code == 200 and b'href="/logout"' in home.data
    assert c.get("/api/v1/songs").status_code == 200
    assert c.get("/options").status_code == 200

    # Logout clears session -> /login accessible again and pages protected.
    out = c.get("/logout")
    assert out.status_code == 302 and "/login" in out.headers["Location"]
    assert c.get("/").status_code == 302
    assert c.get("/login").status_code == 200 and b"Sign in" in c.get("/login").data

    # Correct login to /songs with next=/songs redirects back to /songs.
    ok = c.post("/login", data={"username": "bob", "password": "bobpw", "next": "/songs"})
    assert ok.status_code == 302 and ok.headers["Location"].endswith("/songs")
    assert c.get("/songs").status_code == 200

    # Persistence across new create_app instance + surviving restarts.
    app2 = create_app(settings=settings, store=store, background_scan=False)
    app2.testing = True
    c2 = app2.test_client()
    assert c2.get("/api/v1/songs").status_code == 401  # fresh client not logged in
    assert c2.post("/login", data={"username": "alice", "password": "CleartextPass!42"}).status_code == 302
    assert c2.get("/api/v1/songs").status_code == 200


def test_basic_auth_and_cors_preflight_with_login_enabled(auth_env):
    c, mp3, music, settings, store = auth_env["client"], auth_env["mp3"], auth_env["music"], auth_env["settings"], auth_env["store"]
    c.put("/api/v1/options", json={"cors_origins": ["https://webplayer.example"]})
    c.put("/api/v1/auth", json={"enabled": True, "protect_api": True, "users": [{"username": "extapp", "password": "apppass"}]})

    # Preflight with Authorization header is exempt from login -> includes CORS headers.
    pre = c.options(
        "/api/v1/songs",
        headers={
            "Origin": "https://webplayer.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert pre.status_code in (200, 204)
    assert pre.headers.get("Access-Control-Allow-Origin") == "https://webplayer.example"
    assert "authorization" in (pre.headers.get("Access-Control-Allow-Headers") or "").lower()

    # Actual API call with Basic auth (no session cookie!) + Origin -> 200 + CORS header.
    r = c.get(
        "/api/v1/songs",
        headers={"Origin": "https://webplayer.example", "Authorization": _basic_header("extapp", "apppass")},
    )
    assert r.status_code == 200
    assert r.headers.get("Access-Control-Allow-Origin") == "https://webplayer.example"

    # Media streaming with Basic auth works too (for external player apps).
    m = c.get(f"/media/{mp3.name}", headers={"Authorization": _basic_header("extapp", "apppass")})
    assert m.status_code == 200

    # Wrong Basic credentials rejected with 401.
    bad = c.get("/api/v1/songs", headers={"Authorization": _basic_header("extapp", "wrong")})
    assert bad.status_code == 401


def test_lockout_guard_and_session_invalidation_and_manual_file_edit(auth_env):
    c, music, settings = auth_env["client"], auth_env["music"], auth_env["settings"]

    # Cannot enable login with zero users.
    r_bad = c.put("/api/v1/auth", json={"enabled": True, "users": []})
    assert r_bad.status_code == 400
    # Cannot save empty password or duplicate username.
    assert c.put("/api/v1/auth", json={"enabled": True, "users": [{"username": "a", "password": ""}]}).status_code == 400
    assert c.put("/api/v1/auth", json={"enabled": True, "users": [{"username": "a", "password": "1"}, {"username": "A", "password": "2"}]}).status_code == 400

    # Set up alice, log in as alice, then remove alice -> session invalidated immediately.
    c.put("/api/v1/auth", json={"enabled": True, "users": [{"username": "alice", "password": "pass1"}]})
    assert c.post("/login", data={"username": "alice", "password": "pass1"}).status_code == 302
    assert c.get("/").status_code == 200
    c.put("/api/v1/auth", json={"enabled": True, "users": [{"username": "bob", "password": "bobpass"}]})
    assert c.get("/").status_code == 302  # alice session no longer valid

    # Disable login via API from alice? Can't (401) — must use Basic auth or disable from file.
    # Manual JSON file edit on share (hand-edited shorthand dict, enabled omitted -> auto-enables on save with users):
    auth_file = music / ".bragisrv" / "auth.json"
    auth_file.write_text(json.dumps({"protect_api": True, "users": {"handuser": "handpass"}}), encoding="utf-8")

    # Hot-reloads from file without restart: old Basic creds rejected, new accepted.
    assert c.get("/api/v1/songs", headers={"Authorization": _basic_header("bob", "bobpass")}).status_code == 401
    assert c.get("/api/v1/songs", headers={"Authorization": _basic_header("handuser", "handpass")}).status_code == 200
    cfg = c.get("/api/v1/auth", headers={"Authorization": _basic_header("handuser", "handpass")}).get_json()
    assert cfg["enabled"] is True and cfg["protect_api"] is True and cfg["users"] == [{"username": "handuser", "password": "handpass"}]

    # Setting enabled=false directly in JSON disables login immediately -> open access again.
    auth_file.write_text(json.dumps({"enabled": False, "users": [{"username": "handuser", "password": "handpass"}]}), encoding="utf-8")
    assert c.get("/").status_code == 200
    assert c.get("/api/v1/songs").status_code == 200


def test_default_admin_admin_created_and_enforced_on_fresh_share(tmp_path, base_mp3_bytes, monkeypatch):
    monkeypatch.setenv("AUTH_DEFAULT_ENABLED", "1")
    music = tmp_path / "fresh_music"
    mp3 = write_test_song(music, "Song.mp3", "Song", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    c = app.test_client()

    # auth.json auto-created with cleartext admin/admin enabled.
    auth_file = music / ".bragisrv" / "auth.json"
    assert auth_file.exists()
    raw = auth_file.read_text(encoding="utf-8")
    assert '"admin"' in raw
    cfg = json.loads(raw)
    assert cfg == {"enabled": True, "protect_api": False, "users": [{"username": "admin", "password": "admin"}]}

    # Site and API require auth out of the box.
    assert c.get("/").status_code == 302 and "/login" in c.get("/").headers["Location"]
    assert c.get("/api/v1/auth").status_code == 401
    assert c.get("/api/v1/songs").status_code == 200  # phone API open by default (protect_api=false)
    assert c.get("/healthz").status_code == 200

    # Log in with initial admin/admin -> works.
    r_login = c.post("/login", data={"username": "admin", "password": "admin"})
    assert r_login.status_code == 302
    assert c.get("/").status_code == 200 and c.get("/api/v1/songs").status_code == 200

    # Changing password in JSON file works live (Basic auth verifies against new cleartext password).
    auth_file.write_text(json.dumps({"enabled": True, "users": [{"username": "admin", "password": "changed123"}]}), encoding="utf-8")
    c_clean = app.test_client()  # no session cookie — tests Basic auth directly
    # Test Basic auth enforcement on protected auth endpoint (always protected) or with protect_api=true:
    c_clean.put("/api/v1/auth", json={"protect_api": True}, headers={"Authorization": _basic_header("admin", "changed123")})
    assert c_clean.get("/api/v1/songs", headers={"Authorization": _basic_header("admin", "admin")}).status_code == 401
    assert c_clean.get("/api/v1/songs", headers={"Authorization": _basic_header("admin", "changed123")}).status_code == 200
    # New logins also require the new password now.
    assert c_clean.post("/login", data={"username": "admin", "password": "admin"}).status_code == 401
    assert c_clean.post("/login", data={"username": "admin", "password": "changed123"}).status_code == 302


def test_existing_auth_json_never_overwritten_by_default(tmp_path, base_mp3_bytes, monkeypatch):
    monkeypatch.setenv("AUTH_DEFAULT_ENABLED", "1")
    music = tmp_path / "existing_music"
    write_test_song(music, "Song.mp3", "Song", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    auth_file = music / ".bragisrv" / "auth.json"
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    custom = {"enabled": False, "users": [{"username": "customuser", "password": "custompw"}]}
    auth_file.write_text(json.dumps(custom), encoding="utf-8")

    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    c = app.test_client()
    # Login stays disabled (as saved in JSON) and file untouched.
    assert c.get("/api/v1/songs").status_code == 200
    assert json.loads(auth_file.read_text(encoding="utf-8")) == custom


def test_protect_api_false_keeps_website_protected_but_phone_api_open(auth_env):
    c, app, music, mp3, store = auth_env["client"], auth_env["app"], auth_env["music"], auth_env["mp3"], auth_env["store"]
    r = c.put("/api/v1/auth", json={
        "enabled": True,
        "protect_api": False,
        "users": [{"username": "admin", "password": "sitepass"}],
    })
    assert r.status_code == 200
    assert r.get_json()["protect_api"] is False
    disk = json.loads((music / ".bragisrv" / "auth.json").read_text(encoding="utf-8"))
    assert disk["protect_api"] is False

    # Fresh cookie-less client acting as a phone app (never logs in).
    phone = app.test_client()

    # Website pages redirect to login.
    for page in ("/", "/playlists", "/songs", "/options"):
        res = phone.get(page)
        assert res.status_code == 302 and "/login" in res.headers["Location"], page

    # API catalog, songs, playlists, artwork & audio streaming all work without login.
    assert phone.get("/api/v1/songs").status_code == 200
    assert phone.get("/api/v1/catalog").status_code == 200
    assert phone.get("/api/v1/playlists").status_code == 200
    assert phone.get(f"/media/{mp3.name}").status_code == 200
    # Non-GET API like played counter also works for sync from phone.
    sid = store.list_songs()[0][0]["id"]
    assert phone.post(f"/api/v1/songs/{sid}/played", json={"increment": 1}).status_code == 200

    # Sensitive user-settings API stays protected even when API is open.
    assert phone.get("/api/v1/auth").status_code == 401
    assert phone.put("/api/v1/auth", json={"enabled": False, "users": []}).status_code == 401

    # Toggle protect_api on via authenticated API -> API now requires credentials too.
    assert c.post("/login", data={"username": "admin", "password": "sitepass"}).status_code == 302
    r_on = c.put("/api/v1/auth", json={"protect_api": True})
    assert r_on.status_code == 200
    assert phone.get("/api/v1/songs").status_code == 401
    assert phone.get(f"/media/{mp3.name}").status_code == 401
    # Still open immediately when switched back off by editing JSON directly.
    auth_file = music / ".bragisrv" / "auth.json"
    data = json.loads(auth_file.read_text(encoding="utf-8"))
    data["protect_api"] = False
    auth_file.write_text(json.dumps(data), encoding="utf-8")
    assert phone.get("/api/v1/songs").status_code == 200
