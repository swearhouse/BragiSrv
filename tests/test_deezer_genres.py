from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mutagen.id3 import ID3

from app import create_app
from downloader import Settings
from enrich import MetadataEnricher
from library import LibraryStore
from metadata import new_song_document

from test_enrich import write_test_song


def _mk_song(title="+ sargasso +", artist="Vildhjarta", genres=None, dur=216.0) -> dict:
    doc = new_song_document("trk_vild.mp3", title=title)
    doc["artist"] = artist
    doc["artists"] = [artist]
    doc["genres"] = genres or []
    doc["audio"]["duration"] = dur
    return doc


# ------------------------------------------------------------- _build_patch rules

@pytest.mark.parametrize(
    "dz,mb,cur,overwrite,expected",
    [
        ({"genres": ["Rock", "Metal"]}, None, [], False, ["Rock", "Metal"]),
        ({"genres": ["Rock", "Metal"]}, {"genres": []}, [], False, ["Rock", "Metal"]),
        ({"genres": ["Rock", "Metal"]}, {"genres": ["djent", "progressive metal"]}, [], False, ["djent", "progressive metal"]),
        ({"genres": ["Rock", "Metal"]}, None, ["Pop"], False, None),
        ({"genres": ["Rock", "Metal"]}, None, ["Music"], False, ["Rock", "Metal"]),
        ({"genres": ["Rock", "Metal"]}, None, ["Pop"], True, ["Rock", "Metal"]),
        (None, {"genres": ["Metal"]}, [], False, ["Metal"]),
    ],
)
def test_build_patch_genre_priority_and_overwrite(dz, mb, cur, overwrite, expected):
    song = _mk_song(genres=cur)
    patch, _ = MetadataEnricher._build_patch(song, dz, mb, overwrite)
    if expected is None:
        assert "genres" not in patch
    else:
        assert patch.get("genres") == expected


# ------------------------------------------------------------- fake HTTP for Deezer album genres

class VildhjartaFakeHttp:
    """Fake HTTP returning realistic Deezer track + album genre payloads, no MusicBrainz."""

    def __init__(self, album_status: int = 200):
        self.calls: list[str] = []
        self.album_status = album_status
        self.album_calls = 0

    def __call__(self, url: str, headers: dict, timeout: float):
        self.calls.append(url)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        hdrs = {"Content-Type": "application/json"}

        if "musicbrainz.org" in url:
            raise AssertionError(f"MusicBrainz should NOT be called in Deezer-only test: {url}")

        if "api.deezer.com" in url:
            if parsed.path == "/search":
                q = qs.get("q", [""])[0].lower()
                if "sargasso" in q:
                    return 200, json.dumps({
                        "data": [{
                            "id": 3243282631,
                            "title": "+ sargasso +",
                            "title_short": "+ sargasso +",
                            "duration": 216,
                            "artist": {"id": 471299, "name": "Vildhjarta"},
                            "album": {"id": 716231071, "title": "+ där skogen sjunger under evighetens granar +"},
                        }]
                    }).encode("utf-8"), hdrs
                return 200, b'{"data": []}', hdrs

            if parsed.path.startswith("/track/"):
                return 200, json.dumps({
                    "id": 3243282631,
                    "title": "+ sargasso +",
                    "title_short": "+ sargasso +",
                    "duration": 216,
                    "isrc": "GBDHC2443206",
                    "track_position": 3,
                    "disk_number": 1,
                    "release_date": "2025-05-30",
                    "bpm": 0,
                    "artist": {"id": 471299, "name": "Vildhjarta"},
                    "contributors": [{"id": 471299, "name": "Vildhjarta", "role": "Main"}],
                    "album": {
                        "id": 716231071,
                        "title": "+ där skogen sjunger under evighetens granar +",
                        "artist": {"id": 471299, "name": "Vildhjarta"},
                        "release_date": "2025-05-30",
                    },
                }).encode("utf-8"), hdrs

            if parsed.path.startswith("/album/"):
                self.album_calls += 1
                if self.album_status != 200:
                    return self.album_status, b'{"error": "boom"}', hdrs
                return 200, json.dumps({
                    "id": 716231071,
                    "title": "+ där skogen sjunger under evighetens granar +",
                    "genres": {
                        "data": [
                            {"id": 152, "name": "Rock"},
                            {"id": 464, "name": "Metal"},
                        ]
                    },
                }).encode("utf-8"), hdrs

        # Cover image / other URLs
        return 200, b"", {}


@pytest.fixture
def dz_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp3 = write_test_song(music, "trk_vild.mp3", "+ sargasso +", "Vildhjarta", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    song = store.get_song_by_path("trk_vild.mp3")
    store.update_song(song["id"], {"title": "+ sargasso +", "artist": "Vildhjarta"}, sync_id3=False)
    # Ensure clean duration so candidate scoring is unambiguous.
    doc = store.get_song(song["id"])
    doc["audio"]["duration"] = 216.0
    doc["genres"] = []
    with store._lock:
        store._songs[doc["id"]] = doc
        store._persist_song_locked(doc, sync_id3=False)
    store.refresh_catalog()

    fake = VildhjartaFakeHttp()
    enricher = MetadataEnricher(
        store,
        http_get=fake,
        dz_min_interval=0.0,
        mb_min_interval=0.0,
        backoff_seconds=(0.0,),
        start_worker=True,
    )
    app = create_app(settings=Settings(music_dir=music), store=store, enricher=enricher, background_scan=False)
    app.testing = True
    return {
        "client": app.test_client(),
        "store": store,
        "sid": song["id"],
        "mp3": Path(mp3) if not isinstance(mp3, Path) else mp3,
        "fake": fake,
        "enricher": enricher,
        "music": music,
    }


def _wait_job(c, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = c.get(f"/api/v1/enrich/{job_id}").get_json()
        if job["status"] in ("completed", "cancelled", "error"):
            return job
        time.sleep(0.03)
    raise AssertionError("Enrichment job timed out")


def test_deezer_only_auto_apply_saves_deezer_genres_to_library_and_mp3(dz_env):
    e = dz_env
    c, sid = e["client"], e["sid"]
    r = c.post(
        f"/api/v1/songs/{sid}/enrich",
        json={"sources": ["deezer"], "apply": True, "overwrite": False, "fetch_artwork": False},
    )
    assert r.status_code == 201, r.get_json()
    job = _wait_job(c, r.get_json()["id"])
    assert job["status"] == "completed" and job["matched_count"] == 1, job

    updated = c.get(f"/api/v1/songs/{sid}").get_json()
    assert updated["genres"] == ["Rock", "Metal"], updated["genres"]
    assert updated["library"]["match_sources"] == ["deezer"]
    assert updated["album"] == "+ där skogen sjunger under evighetens granar +"
    assert updated["isrc"] == "GBDHC2443206"
    # MusicBrainz never queried
    assert not any("musicbrainz.org" in u for u in e["fake"].calls), e["fake"].calls
    assert e["fake"].album_calls >= 1


def test_deezer_only_proposal_review_keeps_genres_in_patch(dz_env):
    e = dz_env
    enr, store, sid = e["enricher"], e["store"], e["sid"]
    song = store.get_song(sid)
    # apply=False is review proposal mode; patch should contain Deezer genres without MusicBrainz
    res = enr.lookup_song(song, overwrite=False, fetch_artwork=False, sources=["deezer"], apply=False)
    assert res["status"] == "matched", res
    assert res["sources"] == ["deezer"]
    assert res["patch"]["genres"] == ["Rock", "Metal"]


def test_manual_deezer_match_saves_genres_overwriting_existing(dz_env):
    e = dz_env
    c, store, sid = e["client"], e["store"], e["sid"]
    store.update_song(sid, {"genres": ["Pop"]}, sync_id3=False)

    r = c.post(f"/api/v1/songs/{sid}/match", json={"source": "deezer", "candidate_id": "3243282631", "fetch_artwork": False})
    assert r.status_code == 200, r.get_json()
    updated = r.get_json()
    assert updated["genres"] == ["Rock", "Metal"], updated["genres"]
    assert not any("musicbrainz.org" in u for u in e["fake"].calls)

    # Embedded MP3 TCON tags also updated (sync_id3 default True)
    tags = ID3(str(e["music"] / "trk_vild.mp3"))
    tcon = str(tags["TCON"]) if tags.get("TCON") else ""
    assert "Rock" in tcon and "Metal" in tcon, tcon


def test_album_genre_fetch_failure_still_matches_without_genres(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    write_test_song(music, "trk_vild.mp3", "+ sargasso +", "Vildhjarta", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    song = store.get_song_by_path("trk_vild.mp3")
    store.update_song(song["id"], {"title": "+ sargasso +", "artist": "Vildhjarta"}, sync_id3=False)
    doc = store.get_song(song["id"])
    doc["audio"]["duration"] = 216.0
    with store._lock:
        store._songs[doc["id"]] = doc
    store.refresh_catalog()

    fake = VildhjartaFakeHttp(album_status=500)
    enr = MetadataEnricher(store, http_get=fake, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(), start_worker=False)
    song = store.get_song(song["id"])
    res = enr.lookup_song(song, sources=["deezer"], apply=True, fetch_artwork=False)
    assert res["status"] == "matched", res
    assert "genres" not in res["patch"]
    assert res["patch"].get("isrc") == "GBDHC2443206"
