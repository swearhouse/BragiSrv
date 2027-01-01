from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from app import create_app
from enrich import MetadataEnricher
from library import LibraryStore
from tags_io import read_artwork

from test_enrich import FakeEnrichHttp, make_deezer_item, make_mb_detail, store_settings, write_test_song

SONG_VALIDATOR = Draft202012Validator(
    json.loads((Path(__file__).resolve().parent.parent / "schemas/song.schema.json").read_text(encoding="utf-8"))
)


class MultiCandidateHttp(FakeEnrichHttp):
    """Adds multiple distinct candidates so tests can pick a non-first one manually."""

    def __init__(self):
        super().__init__()
        self.dz_alt_id = 7777
        self.mb_alt_id = "mb-rec-alt"

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        if parsed.path.startswith("/ws/2/recording/") and parsed.path != "/ws/2/recording/":
            mbid = parsed.path.rsplit("/", 1)[-1]
            if mbid == self.mb_alt_id:
                alt = make_mb_detail()
                alt["id"] = self.mb_alt_id
                alt["title"] = "Alternate Version Title"
                alt["genres"] = [{"name": "Rock", "count": 3}]
                alt["releases"] = [
                    {
                        "id": "mb-rel-alt",
                        "title": "Alternate Studio Album",
                        "date": "1995-05-05",
                        "status": "Official",
                        "release-group": {"id": "rg-alt", "primary-type": "Album", "secondary-types": []},
                    }
                ]
                return 200, json.dumps(alt).encode(), {}
            return super().__call__(url, headers, timeout)

        if parsed.path == "/ws/2/recording/":
            # Return two different MB recordings for manual search.
            r1 = {
                "id": "mb-rec-1",
                "title": "Never Gonna Give You Up",
                "score": 100,
                "first-release-date": "1987-11-16",
                "length": 211000,
                "artist-credit": [{"name": "Rick Astley", "artist": {"id": "mb-artist-1", "name": "Rick Astley"}}],
            }
            r2 = {
                "id": self.mb_alt_id,
                "title": "Alternate Version Title",
                "score": 90,
                "first-release-date": "1995",
                "length": 200000,
                "artist-credit": [{"name": "Other Artist", "artist": {"id": "mb-artist-2", "name": "Other Artist"}}],
            }
            return 200, json.dumps({"recordings": [r1, r2]}).encode(), {}

        if parsed.path.startswith("/track/"):
            tid = int(parsed.path.rsplit("/", 1)[-1])
            if tid == self.dz_alt_id:
                return 200, json.dumps(
                    {
                        "id": self.dz_alt_id,
                        "title": "Deezer Manual Choice",
                        "duration": 190,
                        "isrc": "DZALT999",
                        "bpm": 140,
                        "track_position": 4,
                        "disk_number": 1,
                        "artist": {"id": 99, "name": "Deezer Picked Artist"},
                        "album": {
                            "id": 888,
                            "title": "Deezer Picked Album",
                            "cover_xl": self.cover_url,
                            "cover_big": self.cover_url,
                            "cover_medium": self.cover_url,
                            "artist": {"id": 99, "name": "Deezer Picked Artist"},
                        },
                    }
                ).encode(), {}
            if parsed.path == "/album/888":
                return 200, json.dumps(
                    {
                        "id": 888,
                        "title": "Deezer Picked Album",
                        "release_date": "2010-06-01",
                    }
                ).encode(), {}
        return super().__call__(url, headers, timeout)


@pytest.fixture
def review_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp3 = write_test_song(music, "trk_review1.mp3", "Never Gonna Give You Up", "Rick Astley", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()

    fake = MultiCandidateHttp()
    enricher = MetadataEnricher(
        store,
        http_get=fake,
        mb_min_interval=0.0,
        dz_min_interval=0.0,
        backoff_seconds=(0.0,),
    )
    app = create_app(settings=store_settings(music), store=store, enricher=enricher, background_scan=False)
    app.testing = True
    return {"client": app.test_client(), "store": store, "enricher": enricher, "fake": fake, "mp3": mp3, "music": music}


def wait_job(client, job_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = client.get(f"/api/v1/enrich/{job_id}").get_json()
        if j["status"] in ("completed", "cancelled", "error"):
            return j
        time.sleep(0.02)
    raise AssertionError("Job did not finish")


# ------------------------------------------------------- review flow


def test_enrich_defaults_to_review_no_song_writes_until_accept(review_env):
    client, store, mp3 = review_env["client"], review_env["store"], review_env["mp3"]
    song_id = store.get_song_by_path(mp3.name)["id"]
    before = store.get_song(song_id)
    sidecar_mtime = store.sidecar_path(mp3).stat().st_mtime_ns

    # Submit without "apply" (default) -> review mode!
    r = client.post(f"/api/v1/songs/{song_id}/enrich", json={"overwrite": True, "fetch_artwork": True})
    assert r.status_code == 201
    job = wait_job(client, r.get_json()["id"])
    assert job["apply"] is False
    assert job["matched_count"] == 1

    # Song must be completely unchanged!
    after = store.get_song(song_id)
    assert after["album"] == before["album"]
    assert after["library"]["matched"] is False
    assert store.sidecar_path(mp3).stat().st_mtime_ns == sidecar_mtime

    props = client.get("/api/v1/enrich/proposals").get_json()
    assert props["count"] == 1
    p = props["proposals"][0]
    assert p["song_id"] == song_id
    assert p["proposal"]["score"] > 0.8
    assert p["proposal"]["patch"]["album"] == "Whenever You Need Somebody"
    assert p["song_snapshot"]["album"] == before["album"]  # current side for comparison


def test_accept_proposal_writes_sidecar_mp3_and_cover(review_env):
    client, store, mp3 = review_env["client"], review_env["store"], review_env["mp3"]
    song_id = store.get_song_by_path(mp3.name)["id"]

    r = client.post(f"/api/v1/songs/{song_id}/enrich", json={"overwrite": True, "fetch_artwork": True})
    job = wait_job(client, r.get_json()["id"])
    assert job["status"] == "completed"
    pid = client.get("/api/v1/enrich/proposals").get_json()["proposals"][0]["id"]

    ra = client.post(f"/api/v1/enrich/proposals/{pid}/accept")
    assert ra.status_code == 200
    body = ra.get_json()
    assert body["accepted"] is True and body["remaining"] == 0
    song = body["song"]
    SONG_VALIDATOR.validate(song)

    assert song["album"] == "Whenever You Need Somebody"
    assert song["library"]["matched"] is True
    assert song["bpm"] == 113.3
    assert song["artwork"]["embedded"] is True
    assert read_artwork(mp3)[0].startswith(b"\xff\xd8\xff")

    # Proposal removed from queue; re-accepting gives 404.
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 0
    assert client.post(f"/api/v1/enrich/proposals/{pid}/accept").status_code == 404


def test_decline_proposal_leaves_song_untouched_and_removes_from_queue(review_env):
    client, store, mp3 = review_env["client"], review_env["store"], review_env["mp3"]
    song_id = store.get_song_by_path(mp3.name)["id"]

    r = client.post(f"/api/v1/songs/{song_id}/enrich", json={"overwrite": True})
    wait_job(client, r.get_json()["id"])
    pid = client.get("/api/v1/enrich/proposals").get_json()["proposals"][0]["id"]

    rd = client.post(f"/api/v1/enrich/proposals/{pid}/decline")
    assert rd.status_code == 200 and rd.get_json()["remaining"] == 0
    after = store.get_song(song_id)
    assert after["album"] is None
    assert after["library"]["matched"] is False


def test_proposals_persist_across_enricher_instances(review_env):
    store, fake, music = review_env["store"], review_env["fake"], review_env["music"]
    song = store.list_songs()[0][0]
    review_env["enricher"].propose_song(song, overwrite=True, sources=["deezer"], fetch_artwork=False)

    # Simulate server restart with a fresh MetadataEnricher instance on same music folder.
    fresh = MetadataEnricher(store, http_get=fake, start_worker=False)
    props = fresh.list_proposals()
    assert len(props) == 1
    assert props[0]["song_id"] == song["id"]


def test_accept_all_proposals(review_env):
    client, store, music = review_env["client"], review_env["store"], review_env["mp3"].parent
    from test_enrich import write_test_song as wts

    mp3_bytes = review_env["mp3"].read_bytes()
    wts(music, "trk_second.mp3", "Never Gonna Give You Up", "Rick Astley", mp3_bytes)
    store.scan()
    sids = [s["id"] for s in store.list_songs()[0]]

    for sid in sids:
        review_env["enricher"].propose_song(store.get_song(sid), overwrite=True, sources=["deezer"], fetch_artwork=False)
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 2

    r = client.post("/api/v1/enrich/proposals/accept-all")
    assert r.status_code == 200
    body = r.get_json()
    assert body["accepted"] == 2 and body["remaining"] == 0
    for sid in sids:
        assert store.get_song(sid)["library"]["matched"] is True


def test_same_song_proposal_is_replaced_not_duplicated(review_env):
    enr = review_env["enricher"]
    song = review_env["store"].list_songs()[0][0]
    enr.propose_song(song, sources=["deezer"], fetch_artwork=False)
    enr.propose_song(song, sources=["deezer"], fetch_artwork=False)
    assert enr.count_proposals() == 1


# ------------------------------------------------------- manual search & match


def test_manual_search_returns_candidates_from_both_sources(review_env):
    client = review_env["client"]
    r = client.post("/api/v1/enrich/search", json={"query": "Rick Astley Never Gonna Give You Up"})
    assert r.status_code == 200
    body = r.get_json()
    sources = {c["source"] for c in body["candidates"]}
    assert sources == {"deezer", "musicbrainz"}
    for c in body["candidates"]:
        assert c["candidate_id"] and c["title"] and "score" in c

    # Empty query -> 400
    assert client.post("/api/v1/enrich/search", json={"query": ""}).status_code == 400


def test_manual_match_specific_musicbrainz_candidate(review_env):
    client, store = review_env["client"], review_env["store"]
    song_id = store.list_songs()[0][0]["id"]

    r = client.post(
        f"/api/v1/songs/{song_id}/match",
        json={"source": "musicbrainz", "candidate_id": "mb-rec-alt"},
    )
    assert r.status_code == 200
    song = r.get_json()
    SONG_VALIDATOR.validate(song)
    assert song["title"] == "Alternate Version Title"
    assert song["album"] == "Alternate Studio Album"
    assert song["release_date"] == "1995-05-05"
    assert song["year"] == 1995
    assert song["genres"] == ["Rock"]
    assert song["external_ids"]["musicbrainz_recording"] == "mb-rec-alt"
    assert song["external_ids"]["musicbrainz_release"] == "mb-rel-studio" or song["external_ids"]["musicbrainz_release"] == "mb-rel-alt"
    assert song["library"]["matched"] is True
    assert song["extra"]["enrichment"]["method"] == "manual"


def test_manual_match_specific_deezer_candidate_and_clears_pending_proposal(review_env):
    client, store, enr = review_env["client"], review_env["store"], review_env["enricher"]
    song = store.list_songs()[0][0]
    song_id = song["id"]

    # Put a review proposal on the queue for this song first.
    enr.propose_song(song, overwrite=False, sources=["deezer"], fetch_artwork=False)
    assert enr.count_proposals() == 1

    r = client.post(
        f"/api/v1/songs/{song_id}/match",
        json={"source": "deezer", "candidate_id": "7777"},
    )
    assert r.status_code == 200
    updated = r.get_json()
    assert updated["title"] == "Deezer Manual Choice"
    assert updated["artist"] == "Deezer Picked Artist"
    assert updated["album"] == "Deezer Picked Album"
    assert updated["release_date"] == "2010-06-01"
    assert updated["year"] == 2010
    assert updated["bpm"] == 140
    assert updated["isrc"] == "DZALT999"
    assert updated["external_ids"]["deezer_track"] == "7777"
    assert updated["library"]["matched"] is True
    assert updated["artwork"]["embedded"] is True

    # Pending review proposal for that song auto-cleared.
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 0

    # Unknown source -> 400, unknown song -> 404.
    assert client.post(f"/api/v1/songs/{song_id}/match", json={"source": "spotify", "candidate_id": "x"}).status_code == 400
    assert client.post("/api/v1/songs/nope/match", json={"source": "deezer", "candidate_id": "1"}).status_code == 404
