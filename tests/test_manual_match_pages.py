from __future__ import annotations

from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from library import LibraryStore

from test_enrich import write_test_song


@pytest.fixture
def mm_client(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    write_test_song(music, "Song X.mp3", "Song X", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    return app.test_client()


def test_manual_match_modal_available_on_playlists_and_songs_pages(mm_client):
    for path in ("/playlists", "/songs"):
        r = mm_client.get(path)
        assert r.status_code == 200
        html = r.data.decode("utf-8")
        # Shared metadata modal has the Manual match button, and our manual match dialog + script are included.
        assert 'id="metadata-match-btn"' in html
        assert 'id="manual-match-modal"' in html
        assert 'id="mm-query-input"' in html and 'id="mm-search-btn"' in html
        assert "manual-match.js" in html

    # Library keeps its own built-in manual search and does not duplicate IDs.
    home = mm_client.get("/").data.decode("utf-8")
    assert 'id="metadata-match-btn"' in home
    assert 'id="review-modal"' in home
    assert 'id="manual-match-modal"' not in home

    js = mm_client.get("/static/manual-match.js")
    assert js.status_code == 200 and b"BragiManualMatch" in js.data

    pl_js = mm_client.get("/static/playlists.js").data.decode("utf-8")
    st_js = mm_client.get("/static/songs-table.js").data.decode("utf-8")
    for page_js in (pl_js, st_js):
        assert "showManualMatch: false" not in page_js
        assert "BragiManualMatch" in page_js and "onManualMatch" in page_js
