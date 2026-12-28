from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import create_app
from downloader import Settings
from enrich import MetadataEnricher
from library import LibraryStore
from metadata import CATALOG_FILENAME, META_DIR_NAME

from test_enrich import FakeEnrichHttp, write_test_song


@pytest.fixture
def delete_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp1 = write_test_song(music, "trk_del111.mp3", "Delete Me", "Artist A", base_mp3_bytes)
    mp2 = write_test_song(music, "trk_keep22.mp3", "Keep Me", "Artist B", base_mp3_bytes)

    store = LibraryStore(music)
    store.scan()
    fake = FakeEnrichHttp()
    enricher = MetadataEnricher(store, http_get=fake, start_worker=False)

    app = create_app(settings=Settings(music_dir=music), store=store, manager=None, enricher=enricher, background_scan=False)
    app.testing = True
    return {
        "client": app.test_client(),
        "store": store,
        "enricher": enricher,
        "music": music,
        "mp1": mp1,
        "mp2": mp2,
        "id1": store.get_song_by_path(mp1.name)["id"],
        "id2": store.get_song_by_path(mp2.name)["id"],
    }


def test_delete_song_and_metadata_cleans_everything(delete_env):
    client, store, music = delete_env["client"], delete_env["store"], delete_env["music"]
    mp1, mp2, id1, id2 = delete_env["mp1"], delete_env["mp2"], delete_env["id1"], delete_env["id2"]
    sc = store.sidecar_path(mp1)
    assert mp1.exists() and sc.exists()

    # Two playlists reference song 1 alongside song 2.
    p1 = client.post("/api/v1/playlists", json={"name": "Mix 1", "song_ids": [id2, id1]}).get_json()
    p2 = client.post("/api/v1/playlists", json={"name": "Mix 2", "song_ids": [id1]}).get_json()

    # Pending review proposal for song 1.
    delete_env["enricher"]._proposals["prop1"] = {
        "id": "prop1",
        "song_id": id1,
        "created_at": 1.0,
        "song_snapshot": {},
        "proposal": {},
    }
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 1

    r = client.delete(f"/api/v1/songs/{id1}?delete_audio=true")
    assert r.status_code == 200
    body = r.get_json()
    assert body["deleted"] is True and body["audio_deleted"] is True and body["sidecar_deleted"] is True
    assert body["playlists_updated"] == 2

    # Audio and sidecar permanently gone from disk.
    assert not mp1.exists(), "MP3 should be deleted from share"
    assert not sc.exists(), "Sidecar JSON should be deleted"

    # Removed from library endpoints.
    assert id1 not in [s["id"] for s in client.get("/api/v1/songs").get_json()["songs"]]
    assert id1 not in [f.get("id") for f in client.get("/api/library").get_json()["files"]]
    assert client.get(f"/api/v1/songs/{id1}").status_code == 404

    # Removed from playlists, positions clean, other song still there.
    pl1 = client.get(f"/api/v1/playlists/{p1['id']}").get_json()
    assert [t["song_id"] for t in pl1["tracks"]] == [id2]
    assert [t["position"] for t in pl1["tracks"]] == [0]
    pl2 = client.get(f"/api/v1/playlists/{p2['id']}").get_json()
    assert pl2["tracks"] == []
    assert (mp2).exists(), "Other song must not be touched"

    # Catalog file on disk updated.
    catalog = json.loads((music / CATALOG_FILENAME).read_text(encoding="utf-8"))
    assert all(s["id"] != id1 for s in catalog["songs"])

    # Pending proposals for deleted song cleared.
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 0


def test_delete_without_audio_flag_keeps_mp3_file(delete_env):
    client, store, mp1, id1 = delete_env["client"], delete_env["store"], delete_env["mp1"], delete_env["id1"]
    r = client.delete(f"/api/v1/songs/{id1}")
    assert r.status_code == 200
    body = r.get_json()
    assert body["audio_deleted"] is False and body["sidecar_deleted"] is True
    assert mp1.exists(), "Audio file must NOT be deleted without delete_audio=true"
    assert not store.sidecar_path(mp1).exists()


def test_delete_unknown_song_404(delete_env):
    assert delete_env["client"].delete("/api/v1/songs/does-not-exist?delete_audio=true").status_code == 404
