from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mutagen.id3 import (
    APIC,
    TALB,
    TBPM,
    TCON,
    TDRC,
    TIT2,
    TKEY,
    TPE1,
    TPE2,
    TRCK,
    TSRC,
    USLT,
    ID3,
    POPM,
)
from referencing import Registry, Resource

from app import create_app
from library import LibraryNotFoundError, LibraryStore
from metadata import CATALOG_FILENAME, META_DIR_NAME, SCHEMA_VERSION

SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"
FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIFfake-cover-bytes\xff\xd9"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def validators():
    song_schema = _load_json(SCHEMAS_DIR / "song.schema.json")
    pl_schema = _load_json(SCHEMAS_DIR / "playlist.schema.json")
    cat_schema = _load_json(SCHEMAS_DIR / "catalog.schema.json")

    registry = Registry().with_resources(
        [
            ("song.schema.json", Resource.from_contents(song_schema)),
            ("playlist.schema.json", Resource.from_contents(pl_schema)),
        ]
    )
    return {
        "song": Draft202012Validator(song_schema, registry=registry),
        "playlist": Draft202012Validator(pl_schema, registry=registry),
        "catalog": Draft202012Validator(cat_schema, registry=registry),
    }


def make_mp3_with_id3(path: Path, title: str, artists: list[str], with_cover: bool = True, **extra_tags) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 4096 + b"audio-payload-" + path.name.encode("utf-8"))

    tags = ID3()
    tags.add(TIT2(encoding=3, text=[title]))
    tags.add(TPE1(encoding=3, text=artists))
    tags.add(TALB(encoding=3, text=[extra_tags.get("album", "Discovery")]))
    tags.add(TPE2(encoding=3, text=[extra_tags.get("album_artist", artists[0])]))
    tags.add(TRCK(encoding=3, text=[extra_tags.get("track", "2/14")]))
    tags.add(TCON(encoding=3, text=extra_tags.get("genres", ["Electronic", "House"])))
    tags.add(TDRC(encoding=3, text=[extra_tags.get("date", "2001-03-12")]))
    tags.add(TBPM(encoding=3, text=["123"]))
    tags.add(TKEY(encoding=3, text=["F#m"]))
    tags.add(TSRC(encoding=3, text=[extra_tags.get("isrc", "GBDUW0100012")]))
    tags.add(USLT(encoding=3, lang="eng", desc="", text="One more time\nWe're gonna celebrate"))
    tags.add(POPM(email="otherplayer", rating=196, count=7))
    if with_cover:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=FAKE_JPEG))
    tags.save(str(path), v2_version=4, v1=0)
    return path


@pytest.fixture
def store(tmp_path) -> LibraryStore:
    return LibraryStore(tmp_path / "music")


@pytest.fixture
def client(tmp_path):
    from downloader import Settings

    settings = Settings(music_dir=tmp_path / "music", max_workers=2)
    app = create_app(settings=settings, background_scan=False)
    app.testing = True
    return app.test_client(), settings


# ------------------------------------------------------- Schema & ID3 import


def test_scan_imports_existing_mp3_tags_and_validates_schema(store, validators):
    mp3 = make_mp3_with_id3(store.music_dir / "Daft Punk - One More Time.mp3", "One More Time", ["Daft Punk", "Guest"])
    stats = store.scan()

    assert stats["songs"] == 1
    sidecar = store.music_dir / "Daft Punk - One More Time.mp3.json"
    assert sidecar.exists(), "Sidecar JSON should be written next to the audio file"

    on_disk = _load_json(sidecar)
    validators["song"].validate(on_disk)

    song = store.list_songs()[0][0]
    assert song["id"] == on_disk["id"]
    assert song["kind"] == "song" and song["schema_version"] == SCHEMA_VERSION
    assert song["title"] == "One More Time"
    assert song["artist"] == "Daft Punk, Guest"
    assert song["artists"] == ["Daft Punk", "Guest"]
    assert song["album"] == "Discovery"
    assert song["track_number"] == 2
    assert song["genres"] == ["Electronic", "House"]
    assert song["year"] == 2001
    assert song["release_date"] == "2001-03-12"
    assert song["bpm"] == 123
    assert song["musical_key"] == "F#m"
    assert song["isrc"] == "GBDUW0100012"
    assert "One more time" in song["lyrics"]["plain"]
    assert song["library"]["rating"] == 4  # 196 POPM -> 4 stars
    assert song["artwork"]["embedded"] is True
    assert song["artwork"]["mime_type"] == "image/jpeg"
    assert song["audio"]["path"] == "Daft Punk - One More Time.mp3"
    assert song["audio"]["size_bytes"] == mp3.stat().st_size
    assert song["source"]["provider"] is None  # Scanned local file, not tied to YouTube

    # Catalog snapshot exists, validates, and references matching song.
    catalog = _load_json(store.music_dir / CATALOG_FILENAME)
    validators["catalog"].validate(catalog)
    assert catalog["kind"] == "catalog"
    assert len(catalog["songs"]) == 1


def test_scan_is_idempotent_and_preserves_custom_and_external_edits(store, validators):
    make_mp3_with_id3(store.music_dir / "Song.mp3", "Original Title", ["Artist"])
    store.scan()
    sc_path = store.sidecar_path(store.music_dir / "Song.mp3")

    original_mtime_ns = sc_path.stat().st_mtime_ns
    # Re-scanning with no changes must not rewrite sidecar files on NFS.
    store.scan()
    assert sc_path.stat().st_mtime_ns == original_mtime_ns

    # Another app adds custom fields directly to the JSON sidecar on the share.
    data = _load_json(sc_path)
    sid = data["id"]
    data["extra"]["bass_eq"] = 7
    data["extra"]["my_custom_list"] = [1, 2, 3]
    data["future_top_level_field"] = {"hello": "world"}
    sc_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    store.scan()

    song = store.get_song(sid)
    assert song["extra"]["bass_eq"] == 7
    assert song["extra"]["my_custom_list"] == [1, 2, 3]
    assert song["future_top_level_field"] == {"hello": "world"}

    # API PATCH to unrelated fields must preserve custom fields too.
    patched = store.update_song(sid, {"album": "New Album", "extra": {"another_key": True}})
    assert patched["album"] == "New Album"
    assert patched["extra"] == {"bass_eq": 7, "my_custom_list": [1, 2, 3], "another_key": True}
    assert patched["future_top_level_field"] == {"hello": "world"}
    validators["song"].validate(patched)


def test_duplicate_sidecar_ids_are_separated(store):
    a = make_mp3_with_id3(store.music_dir / "A.mp3", "A", ["X"])
    store.scan()
    sid_a = store.list_songs()[0][0]["id"]

    # Simulate user copying both audio and sidecar file.
    b_audio = store.music_dir / "B.mp3"
    b_audio.write_bytes(a.read_bytes())
    sc_a = store.sidecar_path(a).read_text(encoding="utf-8")
    store.sidecar_path(b_audio).write_text(sc_b := sc_a, encoding="utf-8")
    store.scan()

    songs = store.list_songs()[0]
    ids = {s["id"] for s in songs}
    assert len(ids) == 2, "Two distinct files must not share a song_id"
    assert sid_a in ids
    # Both on-disk sidecars persisted with their unique IDs.
    disk_ids = {(_load_json(sc))["id"] for sc in [store.sidecar_path(a), store.sidecar_path(b_audio)]}
    assert disk_ids == ids


def test_file_rename_preserves_song_id_and_playlists(store):
    mp3 = make_mp3_with_id3(store.music_dir / "Song.mp3", "Keep My ID", ["Artist"])
    store.scan()
    song_id = store.list_songs()[0][0]["id"]
    pl = store.create_playlist("Favorites", song_ids=[song_id])

    renamed = store.music_dir / "Brand New Name.mp3"
    mp3.rename(renamed)
    store.scan()

    assert store.get_song(song_id)["audio"]["path"] == "Brand New Name.mp3"
    assert (store.music_dir / "Brand New Name.mp3.json").exists()
    assert not (store.music_dir / "Song.mp3.json").exists()
    assert store.get_playlist(pl["id"])["tracks"][0]["song_id"] == song_id


# ------------------------------------------------------ Tag write-back & API


def test_patch_syncs_id3_and_protects_audio_path(client, validators):
    client_obj, settings = client
    mp3 = make_mp3_with_id3(settings.music_dir / "track.mp3", "Old Title", ["Old Artist"])
    store = client_obj.application.extensions["library_store"]
    store.scan()
    song_id = store.list_songs()[0][0]["id"]

    r = client_obj.patch(
        f"/api/v1/songs/{song_id}",
        json={
            "title": "New Title",
            "artists": ["Artist One", "Artist Two"],
            "album": "New Album",
            "genres": ["Synthwave"],
            "tags": ["late-night", "drive"],
            "library": {"rating": 5, "favorite": True, "notes": "Great bassline"},
            "lyrics": {"plain": "New lyrics line"},
            "extra": {"my_app_setting": 42},
            "audio": {"path": "HACKED.mp3", "replaygain_track_gain_db": -5.5},
            "id": "attempted-hijack",
        },
    )
    assert r.status_code == 200
    body = r.get_json()
    validators["song"].validate(body)

    assert body["title"] == "New Title"
    assert body["artist"] == "Artist One, Artist Two"
    assert body["library"]["rating"] == 5
    assert body["extra"]["my_app_setting"] == 42
    assert body["audio"]["path"] == "track.mp3", "audio.path cannot be changed via PATCH"
    assert body["audio"]["stream_url"] == "/media/track.mp3"
    assert body["id"] == song_id

    # Verify ID3 tags inside the MP3 were updated.
    tags = ID3(str(mp3))
    assert str(tags["TIT2"]) == "New Title"
    assert list(tags["TPE1"].text) == ["Artist One", "Artist Two"]
    assert str(tags["TALB"]) == "New Album"
    assert "Synthwave" in list(tags["TCON"].genres)
    own_popm = [p for p in tags.getall("POPM") if p.email == "bragisrv"][0]
    assert own_popm.rating == 255
    # Other apps' POPM ratings are not wiped.
    assert any(p.email == "otherplayer" for p in tags.getall("POPM"))
    assert any("New lyrics line" in u.text for u in tags.getall("USLT"))

    # Artwork endpoint serves embedded JPEG bytes.
    art = client_obj.get(f"/api/v1/songs/{song_id}/artwork")
    assert art.status_code == 200
    assert art.data == FAKE_JPEG
    assert art.content_type.startswith("image/jpeg")

    # HTTP Range support for audio seeking from external player apps.
    full = mp3.read_bytes()
    r_range = client_obj.get("/media/track.mp3", headers={"Range": "bytes=10-29"})
    assert r_range.status_code == 206
    assert r_range.data == full[10:30]

    # Invalid field values -> 400, unknown song -> 404.
    assert client_obj.patch(f"/api/v1/songs/{song_id}", json={"library": {"rating": 99}}).status_code == 400
    assert client_obj.patch(f"/api/v1/songs/{song_id}", json={"title": ""}).status_code == 400
    assert client_obj.get("/api/v1/songs/does-not-exist").status_code == 404


def test_artwork_404_when_absent_and_schema_endpoint(client):
    client_obj, settings = client
    make_mp3_with_id3(settings.music_dir / "nocover.mp3", "No Cover", ["A"], with_cover=False)
    store = client_obj.application.extensions["library_store"]
    store.scan()
    sid = store.list_songs()[0][0]["id"]

    r = client_obj.get(f"/api/v1/songs/{sid}/artwork")
    assert r.status_code == 404

    s = client_obj.get("/schemas/song.schema.json")
    assert s.status_code == 200
    assert s.get_json()["title"] == "BragiSrv Song Metadata"
    assert client_obj.get("/schemas/other.json").status_code == 404


# ------------------------------------------------------ Many-to-many playlists


def test_song_in_multiple_playlists_and_ordering(client, validators):
    client_obj, settings = client
    ids = []
    for i, name in enumerate(["Alpha", "Beta", "Gamma", "Delta"]):
        make_mp3_with_id3(settings.music_dir / f"{name}.mp3", name, ["Band"], with_cover=False)
        ids.append(None)
    store = client_obj.application.extensions["library_store"]
    store.scan()
    songs = client_obj.get("/api/v1/songs?sort=title").get_json()["songs"]
    sid_alpha, sid_beta, sid_gamma, sid_delta = [s["id"] for s in songs]

    # Create two playlists; song Alpha belongs to BOTH.
    r1 = client_obj.post("/api/v1/playlists", json={"name": "Workout", "song_ids": [sid_alpha, sid_beta], "tags": ["gym"]})
    r2 = client_obj.post("/api/v1/playlists", json={"name": "Chill", "song_ids": [sid_gamma, sid_alpha]})
    assert r1.status_code == 201 and r2.status_code == 201
    workout, chill = r1.get_json(), r2.get_json()
    validators["playlist"].validate(workout)
    validators["playlist"].validate(chill)

    # Verify files persisted to disk in .bragisrv/playlists/<id>.json.
    pl_dir = settings.music_dir / META_DIR_NAME / "playlists"
    assert (pl_dir / f"{workout['id']}.json").exists()
    assert (pl_dir / f"{chill['id']}.json").exists()

    # Playlist-specific ordering: Alpha at position 0 in Workout, position 1 in Chill.
    assert [t["song_id"] for t in workout["tracks"]] == [sid_alpha, sid_beta]
    assert [t["song_id"] for t in chill["tracks"]] == [sid_gamma, sid_alpha]
    assert [t["position"] for t in chill["tracks"]] == [0, 1]

    # Reverse lookup: playlists containing Alpha.
    containing = client_obj.get(f"/api/v1/playlists?contains={sid_alpha}").get_json()
    assert containing["count"] == 2
    names = {p["name"] for p in containing["playlists"]}
    assert names == {"Workout", "Chill"}

    # Filter songs by playlist preserves playlist order.
    workout_songs = client_obj.get(f"/api/v1/songs?playlist_id={workout['id']}").get_json()["songs"]
    assert [s["id"] for s in workout_songs] == [sid_alpha, sid_beta]

    # Expanded ordered tracks endpoint returns full playable song objects.
    tr = client_obj.get(f"/api/v1/playlists/{workout['id']}/tracks").get_json()
    assert [s["title"] for s in tr["songs"]] == ["Alpha", "Beta"]
    assert tr["songs"][0]["audio"]["stream_url"].startswith("/media/")

    # Adding duplicate song without allow_duplicates is a no-op.
    before_updated = client_obj.get(f"/api/v1/playlists/{workout['id']}").get_json()["updated_at"]
    r_dup = client_obj.post(f"/api/v1/playlists/{workout['id']}/songs", json={"song_ids": [sid_alpha]})
    assert r_dup.status_code == 200
    assert len(r_dup.get_json()["tracks"]) == 2
    assert r_dup.get_json()["updated_at"] == before_updated

    # Add more songs and reorder via full tracklist replacement.
    r_add = client_obj.post(f"/api/v1/playlists/{workout['id']}/songs", json={"song_ids": [sid_gamma, sid_delta]})
    assert len(r_add.get_json()["tracks"]) == 4

    orig_added_at = r_add.get_json()["tracks"][0]["added_at"]
    new_order = [sid_delta, sid_gamma, sid_alpha, sid_beta]
    r_order = client_obj.put(f"/api/v1/playlists/{workout['id']}/songs", json={"song_ids": new_order})
    ordered_pl = r_order.get_json()
    assert [t["song_id"] for t in ordered_pl["tracks"]] == new_order
    assert [t["position"] for t in ordered_pl["tracks"]] == [0, 1, 2, 3]
    assert ordered_pl["tracks"][2]["added_at"] == orig_added_at

    # Unknown song_id rejected cleanly (400), MP3 files never touched by playlist ops.
    assert client_obj.post(f"/api/v1/playlists/{workout['id']}/songs", json={"song_ids": ["nope"]}).status_code == 400

    # Remove Alpha from Workout only: still in Chill and still on disk.
    r_rm = client_obj.delete(f"/api/v1/playlists/{workout['id']}/songs/{sid_alpha}")
    assert [t["song_id"] for t in r_rm.get_json()["tracks"]] == [sid_delta, sid_gamma, sid_beta]
    assert [t["song_id"] for t in client_obj.get(f"/api/v1/playlists/{chill['id']}").get_json()["tracks"]] == [sid_gamma, sid_alpha]
    assert (settings.music_dir / "Alpha.mp3").exists()

    # Rename playlist and merge custom extra metadata.
    r_patch = client_obj.patch(f"/api/v1/playlists/{workout['id']}", json={"name": "Leg Day", "extra": {"color": "red"}})
    assert r_patch.get_json()["name"] == "Leg Day"
    assert r_patch.get_json()["extra"]["color"] == "red"

    # Delete playlist removes JSON file but NOT MP3 files.
    assert client_obj.delete(f"/api/v1/playlists/{workout['id']}").status_code == 200
    assert not (pl_dir / f"{workout['id']}.json").exists()
    assert (settings.music_dir / "Beta.mp3").exists()
    assert client_obj.get(f"/api/v1/playlists/{workout['id']}").status_code == 404


def test_missing_songs_reported_in_expanded_playlist(client):
    client_obj, settings = client
    make_mp3_with_id3(settings.music_dir / "keep.mp3", "Keep", ["A"], with_cover=False)
    make_mp3_with_id3(settings.music_dir / "gone.mp3", "Gone", ["A"], with_cover=False)
    store = client_obj.application.extensions["library_store"]
    store.scan()
    songs = {s["title"]: s["id"] for s in client_obj.get("/api/v1/songs").get_json()["songs"]}

    pl = client_obj.post("/api/v1/playlists", json={"name": "Mix", "song_ids": [songs["Keep"], songs["Gone"]]}).get_json()

    # Delete audio file externally (e.g. user removed from NAS).
    (settings.music_dir / "gone.mp3").unlink()
    store.scan()

    r = client_obj.get(f"/api/v1/playlists/{pl['id']}/tracks").get_json()
    assert r["count"] == 1
    assert r["songs"][0]["title"] == "Keep"
    assert r["missing_song_ids"] == [songs["Gone"]]


# -------------------------------------------------- Library stats, filters, search


def test_playback_tracking_threadsafe_and_filters(client):
    client_obj, settings = client
    for title in ["Rock Song", "Jazz Tune", "Chill Beat"]:
        make_mp3_with_id3(settings.music_dir / f"{title}.mp3", title, ["Artist"], with_cover=False)
    store = client_obj.application.extensions["library_store"]
    store.scan()
    songs = store.list_songs()[0]
    rock_id = next(s["id"] for s in songs if s["title"] == "Rock Song")
    jazz_id = next(s["id"] for s in songs if s["title"] == "Jazz Tune")

    # 20 concurrent play reports from different threads must not lose increments.
    def report_play(_):
        r = client_obj.post(f"/api/v1/songs/{rock_id}/played", json={})
        assert r.status_code == 200

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(report_play, range(20)))

    rock = client_obj.get(f"/api/v1/songs/{rock_id}").get_json()
    assert rock["library"]["play_count"] == 20
    assert rock["library"]["last_played_at"] is not None

    client_obj.patch(f"/api/v1/songs/{rock_id}", json={"genres": ["Rock"], "tags": ["loud"], "library": {"favorite": True, "rating": 5}})
    client_obj.patch(f"/api/v1/songs/{jazz_id}", json={"genres": ["Jazz"], "library": {"favorite": True, "rating": 3}})

    fav = client_obj.get("/api/v1/songs?favorite=true").get_json()
    assert fav["total"] == 2
    rock_genre = client_obj.get("/api/v1/songs?genre=rock").get_json()
    assert rock_genre["total"] == 1 and rock_genre["songs"][0]["title"] == "Rock Song"
    q_search = client_obj.get("/api/v1/songs?q=jazz").get_json()
    assert q_search["total"] == 1

    # Sorting with null values (play_count on unrated songs is 0, year is None).
    by_year = client_obj.get("/api/v1/songs?sort=year&order=desc").get_json()["songs"]
    assert by_year[0]["year"] == 2001  # imported TDRC year

    # Pagination + compact mode (keeps schema fields present, nulls heavy text).
    page = client_obj.get("/api/v1/songs?limit=1&offset=1&compact=1").get_json()
    assert page["total"] == 3 and page["count"] == 1
    assert "stream_url" in page["songs"][0]["audio"]
    assert page["songs"][0]["lyrics"] == {"plain": None, "synced": None}


# --------------------------------------------- Download -> sidecar integration


def test_download_records_sidecar_and_source_metadata(client):
    client_obj, settings = client
    import time

    from downloader import DownloadManager
    from test_app import FakeYoutubeDL

    manager = DownloadManager(settings, ydl_factory=FakeYoutubeDL, library_store=client_obj.application.extensions["library_store"])
    app = create_app(settings=settings, manager=manager, background_scan=False)
    app.testing = True
    c = app.test_client()

    r = c.post("/api/download", json={"url": "https://www.youtube.com/watch?v=ytvid999"})
    assert r.status_code == 201
    job_id = r.get_json()["jobs"][0]["id"]

    deadline = time.time() + 5
    done = None
    while time.time() < deadline:
        jobs = c.get("/api/jobs").get_json()["jobs"]
        match = next((j for j in jobs if j["id"] == job_id), None)
        if match and match["status"] in ("completed", "error"):
            done = match
            break
        time.sleep(0.02)

    assert done and done["status"] == "completed", done
    rel_file = done["files"][0]
    assert rel_file == "trk_ytvid999.mp3", f"Expected trk_<videoId>.mp3 filename, got {rel_file}"
    sidecar_path = settings.music_dir / f"{rel_file}.json"
    assert sidecar_path.exists(), "Completed download must write a sidecar next to the MP3"

    doc = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert doc["title"] == "Song_ytvid999", "Human-readable title must come from metadata, not filename"
    assert doc["source"]["provider"] == "youtube"
    assert doc["source"]["id"] == "ytvid999"
    assert doc["source"]["url"] == "https://www.youtube.com/watch?v=ytvid999"
    assert doc["source"]["upload_date"] == "2024-01-15"
    assert doc["source"]["channel"] == "Test Channel"
    # Title "Song_ytvid999" has no " - ", so uploader channel becomes artist (without "- Topic").
    assert doc["artist"] == "Test Channel"
    assert doc["audio"]["duration"] == 195.5

    # Immediately visible via /api/v1/songs without waiting for a rescan.
    api_songs = c.get("/api/v1/songs").get_json()["songs"]
    assert len(api_songs) == 1
    assert api_songs[0]["id"] == doc["id"]
    assert api_songs[0]["source"]["provider"] == "youtube"

    # Catalog reflects downloaded song too.
    catalog = c.get("/api/v1/catalog").get_json()
    assert len(catalog["songs"]) == 1


def test_external_app_writes_playlist_file_directly(client, validators):
    """Another local app drops a playlist JSON on the share -> BragiSrv discovers it."""
    client_obj, settings = client
    make_mp3_with_id3(settings.music_dir / "one.mp3", "One", ["A"], with_cover=False)
    make_mp3_with_id3(settings.music_dir / "two.mp3", "Two", ["B"], with_cover=False)
    store = client_obj.application.extensions["library_store"]
    store.scan()
    song_ids = [s["id"] for s in client_obj.get("/api/v1/songs").get_json()["songs"]]

    pl_dir = settings.music_dir / META_DIR_NAME / "playlists"
    pl_dir.mkdir(parents=True, exist_ok=True)
    external_pl = {
        "kind": "playlist",
        "schema_version": 1,
        "id": "external-pl-1234",
        "name": "Written By Another App",
        # Shorthand string entries are normalized on scan.
        "tracks": song_ids,
        "extra": {"creator": "my-custom-player"},
    }
    (pl_dir / "external-pl-1234.json").write_text(json.dumps(external_pl), encoding="utf-8")

    store.scan()
    fetched = client_obj.get("/api/v1/playlists/external-pl-1234").get_json()
    assert fetched["name"] == "Written By Another App"
    assert [t["song_id"] for t in fetched["tracks"]] == song_ids
    assert [t["position"] for t in fetched["tracks"]] == [0, 1]
    assert fetched["extra"]["creator"] == "my-custom-player"
    validators["playlist"].validate(fetched)

    # Mutations via API on an externally created playlist also persist cleanly.
    r = client_obj.patch("/api/v1/playlists/external-pl-1234", json={"name": "Renamed Together"})
    assert r.status_code == 200 and r.get_json()["name"] == "Renamed Together"
    on_disk = json.loads((pl_dir / "external-pl-1234.json").read_text(encoding="utf-8"))
    assert on_disk["name"] == "Renamed Together"


def test_write_sidecars_disabled(tmp_path):
    from downloader import Settings

    music = tmp_path / "music"
    make_mp3_with_id3(music / "s.mp3", "S", ["A"], with_cover=False)
    store = LibraryStore(music, write_sidecars=False)
    store.scan()
    assert store.list_songs()[0][0]["title"] == "S"
    assert not (music / "s.mp3.json").exists()


def test_matched_flag_backfill_manual_unmatch_and_id3_roundtrip(tmp_path):
    from mutagen.id3 import TXXX

    from downloader import Settings

    music = tmp_path / "music"
    mp3 = make_mp3_with_id3(music / "trk_m1.mp3", "Song M", ["Artist M"])
    store = LibraryStore(music)
    store.scan()
    sid = store.get_song_by_path("trk_m1.mp3")["id"]

    # Simulate legacy enriched sidecar without explicit library.matched key.
    sc = store.sidecar_path(mp3)
    data = json.loads(sc.read_text(encoding="utf-8"))
    data["extra"]["enrichment"] = {"status": "matched", "sources": ["deezer"], "enriched_at": "2026-12-28T12:00:00Z"}
    data["library"].pop("matched", None)
    sc.write_text(json.dumps(data), encoding="utf-8")
    future_t = time.time() + 5
    os.utime(sc, (future_t, future_t))  # ensure distinct mtime even on coarse filesystems

    store.scan()
    song = store.get_song(sid)
    assert song["library"]["matched"] is True
    assert song["library"]["match_sources"] == ["deezer"]
    assert song["library"]["matched_at"] == "2026-12-28T12:00:00Z"
    # Persisted to sidecar file on disk.
    on_disk = json.loads(sc.read_text(encoding="utf-8"))
    assert on_disk["library"]["matched"] is True

    # Manual unmatch via update_song persists and is NOT undone by subsequent scans.
    store.update_song(sid, {"library": {"matched": False}})
    store.scan()
    assert store.get_song(sid)["library"]["matched"] is False

    # Write matched=True via update_song -> writes TXXX into MP3.
    store.update_song(sid, {"library": {"matched": True, "match_sources": ["musicbrainz"]}})
    tags = ID3(str(mp3))
    match_txxx = [t for t in tags.getall("TXXX") if t.desc == "BRAGI_MATCH"]
    assert len(match_txxx) == 1 and "musicbrainz" in match_txxx[0].text[0]

    # Delete sidecar -> fresh scan imports match flag from MP3's own TXXX tag!
    sc.unlink()
    store.scan()
    reimported = store.get_song_by_path("trk_m1.mp3")
    assert reimported["library"]["matched"] is True

    # Filter /api/v1/songs?matched=true
    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app.testing = True
    c = app.test_client()
    matched_only = c.get("/api/v1/songs?matched=true").get_json()
    assert matched_only["total"] == 1
    unmatched_only = c.get("/api/v1/songs?matched=false").get_json()
    assert unmatched_only["total"] == 0

