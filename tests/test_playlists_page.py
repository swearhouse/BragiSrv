from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from library import LibraryStore
from metadata import META_DIR_NAME

from test_enrich import write_test_song


@pytest.fixture
def pl_page_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    files = []
    for name in ["Song One", "Song Two", "Song Three", "Song Four"]:
        files.append(write_test_song(music, f"{name}.mp3", name, "Band", base_mp3_bytes))
    store = LibraryStore(music)
    store.scan()
    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    return {
        "client": app.test_client(),
        "store": store,
        "music": music,
        "files": files,
        "ids": [store.get_song_by_path(f.name)["id"] for f in files],
    }


def test_playlists_page_and_navigation_routes(pl_page_env):
    c = pl_page_env["client"]
    r = c.get("/playlists")
    assert r.status_code == 200
    html = r.data.decode("utf-8")
    assert 'class="playlists-layout"' in html
    assert 'id="create-pl-form"' in html
    assert 'id="pd-remove-selected-btn"' in html
    assert 'id="pick-add-visible-btn"' in html
    assert "playlists.js" in html
    # Shared metadata modal partial included on /playlists (loaded without index's app.js).
    assert 'id="metadata-modal"' in html and 'id="metadata-delete-btn"' in html
    assert "metadata-modal.js" in html
    assert "static/app.js" not in html

    home = c.get("/").data.decode("utf-8")
    assert "metadata-modal.js" in home
    assert 'href="/playlists"' in home
    assert "/playlists" in home

    js = c.get("/static/playlists.js")
    assert js.status_code == 200 and b"addSongsToActive" in js.data
    # Rows in the scrolling flex lists must never be compressed by flex-shrink when many songs exist.
    css = c.get("/static/style.css").data.decode("utf-8")
    for selector in (".pick-row", ".pd-track-row"):
        start = css.index(selector + " {")
        block = css[start:css.index("}", start)]
        assert "flex-shrink: 0" in block and "height: 56px" in block


def test_playlist_crud_bulk_and_many_to_many_api(pl_page_env):
    c, music, files = pl_page_env["client"], pl_page_env["music"], pl_page_env["files"]
    ids = pl_page_env["ids"]

    # Create two playlists (many-to-many: shared song will go in both).
    p1 = c.post("/api/v1/playlists", json={"name": "Workout", "description": "Gym"}).get_json()
    p2 = c.post("/api/v1/playlists", json={"name": "Chill"}).get_json()

    # Bulk add 3 songs to Workout.
    r = c.post(f"/api/v1/playlists/{p1['id']}/songs", json={"song_ids": [ids[0], ids[1], ids[2]]})
    assert r.status_code == 200 and len(r.get_json()["tracks"]) == 3

    # Add overlapping songs to Chill (songs added to multiple playlists!).
    c.post(f"/api/v1/playlists/{p2['id']}/songs", json={"song_ids": [ids[1], ids[3]]})
    c.post(f"/api/v1/playlists/{p1['id']}/songs", json={"song_ids": [ids[3]]})
    assert len(c.get(f"/api/v1/playlists/{p1['id']}").get_json()["tracks"]) == 4
    assert [t["song_id"] for t in c.get(f"/api/v1/playlists/{p2['id']}").get_json()["tracks"]] == [ids[1], ids[3]]

    # Bulk remove via PUT remaining song_ids (one atomic call, reindexes position, preserves added_at).
    before_tracks = c.get(f"/api/v1/playlists/{p1['id']}").get_json()["tracks"]
    kept_added = before_tracks[1]["added_at"]  # ids[1] index 1 stays
    r_rm = c.put(f"/api/v1/playlists/{p1['id']}/songs", json={"song_ids": [ids[1], ids[2]]})
    assert r_rm.status_code == 200
    trs = r_rm.get_json()["tracks"]
    assert [t["song_id"] for t in trs] == [ids[1], ids[2]]
    assert [t["position"] for t in trs] == [0, 1]
    assert trs[0]["added_at"] == kept_added

    # Songs removed from Workout are still in Chill and MP3 files still on disk!
    assert c.get(f"/api/v1/playlists/{p2['id']}").get_json()["tracks"][0]["song_id"] == ids[1]
    for f in files:
        assert f.exists(), "Removing from playlist must never delete MP3 files"

    # Edit playlist name/description/tags via PATCH -> persisted in JSON file on disk.
    rp = c.patch(f"/api/v1/playlists/{p1['id']}", json={"name": "Heavy Workout", "description": "Updated desc", "tags": ["gym", "rock"]})
    assert rp.status_code == 200
    pl_file = music / META_DIR_NAME / "playlists" / f"{p1['id']}.json"
    on_disk = json.loads(pl_file.read_text(encoding="utf-8"))
    assert on_disk["name"] == "Heavy Workout" and on_disk["description"] == "Updated desc" and on_disk["tags"] == ["gym", "rock"]

    # Delete playlist -> JSON file deleted, MP3s untouched.
    rd = c.delete(f"/api/v1/playlists/{p1['id']}")
    assert rd.status_code == 200
    assert not pl_file.exists()
    assert c.get(f"/api/v1/playlists/{p1['id']}").status_code == 404
    for f in files:
        assert f.exists()
