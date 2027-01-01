from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from library import LibraryStore
from options_store import OptionsStore, normalize_cors_origins

from test_enrich import write_test_song


# ------------------------------------------------------------ normalization unit tests

def test_normalize_cors_origins_validation_and_dedupe():
    assert normalize_cors_origins(["http://a.local:5173/", "https://b.com", "HTTP://A.LOCAL:5173"]) == [
        "http://a.local:5173",
        "https://b.com",
    ]
    assert normalize_cors_origins("http://a:1, https://b.com/\nhttp://c:3000") == [
        "http://a:1",
        "https://b.com",
        "http://c:3000",
    ]
    assert normalize_cors_origins("*") == ["*"]
    assert normalize_cors_origins([]) == []

    for bad in ["ftp://x.com", "https://x.com/path", "https://user:pw@x.com", "not-a-url", "http://x.com:99999", "javascript:alert(1)"]:
        with pytest.raises(ValueError):
            normalize_cors_origins([bad])


@pytest.fixture
def cors_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp3 = write_test_song(music, "Song.mp3", "Song", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    settings = Settings(music_dir=music)
    app = create_app(settings=settings, store=store, background_scan=False)
    app.testing = True
    return {"app": app, "client": app.test_client(), "music": music, "song": mp3, "store": store, "settings": settings}


def test_options_page_and_nav_links(cors_env):
    c = cors_env["client"]
    r = c.get("/options")
    assert r.status_code == 200
    html = r.data.decode("utf-8")
    assert 'id="cors-option-card"' in html
    assert 'id="cors-add-input"' in html
    assert 'id="cors-origins-list"' in html
    assert 'id="cors-save-btn"' in html
    assert 'id="enrichment-option-card"' in html
    assert 'id="enrichment-src-deezer"' in html
    assert 'id="enrichment-src-musicbrainz"' in html
    assert 'id="enrichment-src-discogs"' in html
    assert 'id="discogs-token-input"' in html
    assert "options-page.js" in html
    assert '<a href="/options" class="nav-link active">Options</a>' in html

    for path in ("/", "/playlists", "/songs"):
        other = c.get(path).data.decode("utf-8")
        assert '<a href="/options" class="nav-link">Options</a>' in other

    js = c.get("/static/options-page.js")
    assert js.status_code == 200 and b"BragiOptions" in js.data


def test_cors_disabled_by_default_and_live_enabling(cors_env):
    c, music, store, song = cors_env["client"], cors_env["music"], cors_env["store"], cors_env["song"]
    origin = "http://192.168.68.50:5173"

    # Default GET options is empty list, CORS headers absent when unconfigured.
    r0 = c.get("/api/v1/options")
    assert r0.status_code == 200 and r0.get_json()["cors_origins"] == []
    assert "Access-Control-Allow-Origin" not in c.get("/api/v1/songs", headers={"Origin": origin}).headers


    # Enable two origins via PUT (trailing slash normalized).
    r1 = c.put("/api/v1/options", json={"cors_origins": [origin + "/", "https://player.example.com"]})
    assert r1.status_code == 200
    assert r1.get_json()["cors_origins"] == [origin, "https://player.example.com"]

    # File persisted on share.
    opt_file = music / ".bragisrv" / "options.json"
    assert opt_file.exists()
    assert json.loads(opt_file.read_text(encoding="utf-8"))["cors_origins"] == [origin, "https://player.example.com"]

    # Allowed origin on GET -> header present.
    r2 = c.get("/api/v1/songs", headers={"Origin": origin})
    assert r2.headers.get("Access-Control-Allow-Origin") == origin
    assert "Origin" in (r2.headers.get("Vary") or "")
    assert "Content-Range" in (r2.headers.get("Access-Control-Expose-Headers") or "")

    # Subpath Origin string (trailing slash request origin) also matches.
    assert c.get("/api/v1/songs", headers={"Origin": origin + "/"}).headers.get("Access-Control-Allow-Origin") == origin + "/"

    # Disallowed origin -> no header (browser blocks).
    r3 = c.get("/api/v1/songs", headers={"Origin": "http://evil.example.com"})
    assert "Access-Control-Allow-Origin" not in r3.headers

    # Error responses (404) also carry CORS headers so browser apps can read the JSON error!
    r404 = c.get("/api/v1/songs/not-a-real-song", headers={"Origin": origin})
    assert r404.status_code == 404 and r404.headers.get("Access-Control-Allow-Origin") == origin

    # Preflight OPTIONS with PATCH + Content-Type on song update endpoint.
    sid = store.list_songs()[0][0]["id"]
    pre = c.options(
        f"/api/v1/songs/{sid}",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert pre.status_code in (200, 204)
    assert pre.headers.get("Access-Control-Allow-Origin") == origin
    assert "PATCH" in (pre.headers.get("Access-Control-Allow-Methods") or "")
    assert "content-type" in (pre.headers.get("Access-Control-Allow-Headers") or "").lower()

    # Audio media Range request + Range preflight.
    media_pre = c.options(
        f"/media/{song.name}",
        headers={"Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "range"},
    )
    assert media_pre.headers.get("Access-Control-Allow-Origin") == origin
    assert "range" in (media_pre.headers.get("Access-Control-Allow-Headers") or "").lower()

    media_res = c.get(f"/media/{song.name}", headers={"Origin": origin, "Range": "bytes=0-63"})
    assert media_res.status_code in (200, 206)
    assert media_res.headers.get("Access-Control-Allow-Origin") == origin

    # Disabling CORS via empty list takes effect immediately without restart.
    r_off = c.put("/api/v1/options", json={"cors_origins": []})
    assert r_off.status_code == 200
    assert "Access-Control-Allow-Origin" not in c.get("/api/v1/songs", headers={"Origin": origin}).headers


def test_metadata_service_options_keep_discogs_token_private(cors_env):
    client, music = cors_env["client"], cors_env["music"]
    before = client.get("/api/v1/options").get_json()
    assert before["enrichment_sources"] == {
        "deezer": True,
        "musicbrainz": True,
        "discogs": False,
    }
    assert before["discogs_token_configured"] is False
    assert "discogs_token" not in before

    token = "private-discogs-token"
    saved = client.patch("/api/v1/options", json={
        "enrichment_sources": {"deezer": False, "musicbrainz": True, "discogs": True},
        "discogs_token": token,
    })
    assert saved.status_code == 200
    assert saved.get_json()["enrichment_sources"] == {
        "deezer": False,
        "musicbrainz": True,
        "discogs": True,
    }
    assert saved.get_json()["discogs_token_configured"] is True
    assert token not in saved.get_data(as_text=True)
    assert token not in client.get("/api/v1/options").get_data(as_text=True)
    assert json.loads((music / ".bragisrv" / "options.json").read_text(encoding="utf-8"))["discogs_token"] == token

    disabled = client.post("/api/v1/enrich/search", json={"query": "song", "sources": ["deezer"]})
    assert disabled.status_code == 400
    assert "enabled in Options" in disabled.get_json()["error"]

    bad = client.patch("/api/v1/options", json={"enrichment_sources": {"discogs": "yes"}})
    assert bad.status_code == 400
    assert client.get("/api/v1/options").get_json()["discogs_token_configured"] is True


def test_cors_wildcard_and_validation_and_persistence_across_restart(cors_env, monkeypatch):
    c, music, settings = cors_env["client"], cors_env["music"], cors_env["settings"]

    # Invalid payloads return 400 and do not modify stored options.
    for bad in ({"cors_origins": ["ftp://x.com"]}, {"cors_origins": [123]}, {"cors_origins": None}, {"not_an_option": 1}):
        bad_r = c.put("/api/v1/options", json=bad)
        assert bad_r.status_code == 400, bad_r.data
    assert c.get("/api/v1/options").get_json()["cors_origins"] == []

    # Wildcard mode
    r = c.put("/api/v1/options", json={"cors_origins": ["*"]})
    assert r.status_code == 200
    res = c.get("/api/v1/songs", headers={"Origin": "https://anywhere.example"})
    assert res.headers.get("Access-Control-Allow-Origin") == "*"
    assert "Access-Control-Allow-Credentials" not in res.headers

    # Persistence across a brand-new create_app instance (simulating container restart)
    app2 = create_app(settings=settings, store=LibraryStore(music), background_scan=False)
    app2.testing = True
    c2 = app2.test_client()
    assert c2.get("/api/v1/options").get_json()["cors_origins"] == ["*"]
    assert c2.get("/api/v1/songs", headers={"Origin": "https://fresh.example"}).headers.get("Access-Control-Allow-Origin") == "*"

    # Env var CORS_ALLOWED_ORIGINS used as initial default when options.json is absent.
    (music / ".bragisrv" / "options.json").unlink()
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://env-origin.example, http://192.168.68.50:5173")
    os_store = OptionsStore(music)
    assert os_store.cors_origins() == ["https://env-origin.example", "http://192.168.68.50:5173"]
