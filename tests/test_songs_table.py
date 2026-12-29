from __future__ import annotations

from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from library import LibraryStore

from test_enrich import write_test_song


@pytest.fixture
def songs_page_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    for i, name in enumerate(["Alpha Song", "Beta Song", "Gamma Song"]):
        write_test_song(music, f"{name}.mp3", name, f"Band {i}", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    alpha = store.get_song_by_path("Alpha Song.mp3")
    store.update_song(
        alpha["id"],
        {
            "title": "Alpha Song",
            "artist": "Band 0",
            "album": "Debut",
            "year": 2020,
            "library": {"matched": True, "match_sources": ["deezer"]},
            "extra": {"enrichment": {"status": "matched", "score": 0.92, "sources": ["deezer"]}},
        },
        sync_id3=False,
    )

    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    return {"client": app.test_client(), "store": store, "music": music}


def test_songs_table_page_and_shared_navigation(songs_page_env):
    c = songs_page_env["client"]
    r = c.get("/songs")
    assert r.status_code == 200
    html = r.data.decode("utf-8")
    assert 'class="songs-page-layout"' in html
    assert 'id="songs-table"' in html
    assert 'id="st-columns-btn"' in html and 'id="st-columns-panel"' in html
    assert 'id="st-col-list"' in html
    assert 'id="st-search"' in html and 'id="st-status"' in html and 'id="st-playlist"' in html
    assert 'id="st-player-bar"' in html and 'id="st-audio"' in html
    assert 'href="/songs" class="nav-link active"' in html
    # Shared metadata modal partial + scripts with cache-busting.
    assert 'id="metadata-modal"' in html
    assert "metadata-modal.js" in html and "songs-table.js" in html
    assert "static/app.js" not in html and "playlists.js" not in html

    for path in ("/", "/playlists"):
        other = c.get(path).data.decode("utf-8")
        assert '<a href="/songs" class="nav-link">Songs table</a>' in other

    js = c.get("/static/songs-table.js")
    assert js.status_code == 200
    assert b"BragiSongsTable" in js.data
    assert b"bragi_songs_table_columns_v1" in js.data


def test_songs_table_api_data_supports_columns(songs_page_env):
    c = songs_page_env["client"]
    data = c.get("/api/v1/songs?limit=10000").get_json()
    assert data["total"] == 3 and len(data["songs"]) == 3
    by_title = {s["title"]: s for s in data["songs"]}
    alpha = by_title["Alpha Song"]
    assert alpha["artist"] == "Band 0" and alpha["album"] == "Debut" and alpha["year"] == 2020
    assert alpha["library"]["matched"] is True
    assert alpha["audio"]["stream_url"].startswith("/media/")
    assert alpha["audio"]["filename"] == "Alpha Song.mp3"
