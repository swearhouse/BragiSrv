from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mutagen.id3 import ID3

from app import create_app
from downloader import Settings
from enrich import EnrichJob, MetadataEnricher
from library import LibraryStore

from test_enrich import FakeEnrichHttp, write_test_song

SONG_VALIDATOR = Draft202012Validator(
    json.loads((Path(__file__).resolve().parent.parent / "schemas/song.schema.json").read_text(encoding="utf-8"))
)


@pytest.fixture
def ignore_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    mp1 = write_test_song(music, "trk_ign1.mp3", "Never Gonna Give You Up", "Rick Astley", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    fake = FakeEnrichHttp()
    enricher = MetadataEnricher(store, http_get=fake, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(0.0,))
    app = create_app(settings=Settings(music_dir=music), store=store, enricher=enricher, background_scan=False)
    app.testing = True
    return {
        "client": app.test_client(),
        "store": store,
        "enricher": enricher,
        "fake": fake,
        "mp": mp1,
        "id": store.get_song_by_path(mp1.name)["id"],
    }


def wait_job(client, jid: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = client.get(f"/api/v1/enrich/{jid}").get_json()
        if j["status"] in ("completed", "cancelled", "error"):
            return j
        time.sleep(0.02)
    raise AssertionError("job timeout")


def test_ignore_endpoint_saves_sidecar_txxx_and_toggles(ignore_env):
    client, store, mp, sid = ignore_env["client"], ignore_env["store"], ignore_env["mp"], ignore_env["id"]

    r = client.post(f"/api/v1/songs/{sid}/ignore", json={"ignored": True})
    assert r.status_code == 200
    body = r.get_json()
    SONG_VALIDATOR.validate(body)
    assert body["library"]["enrich_ignored"] is True

    # Sidecar on disk & TXXX BRAGI_IGNORE inside MP3.
    sc_data = json.loads(store.sidecar_path(mp).read_text(encoding="utf-8"))
    assert sc_data["library"]["enrich_ignored"] is True
    descs = [t.desc for t in ID3(str(mp)).getall("TXXX")]
    assert "BRAGI_IGNORE" in descs

    # Unignore removes TXXX from MP3 too.
    r2 = client.post(f"/api/v1/songs/{sid}/ignore", json={"ignored": False})
    assert r2.status_code == 200 and r2.get_json()["library"]["enrich_ignored"] is False
    descs_after = [t.desc for t in ID3(str(mp)).getall("TXXX")]
    assert "BRAGI_IGNORE" not in descs_after

    # Invalid body rejected.
    assert client.post(f"/api/v1/songs/{sid}/ignore", json={"ignored": "yes"}).status_code == 400
    assert client.post("/api/v1/songs/nope/ignore", json={"ignored": True}).status_code == 404


def test_ignored_flag_survives_without_sidecar_via_txxx(ignore_env):
    store, mp, sid = ignore_env["store"], ignore_env["mp"], ignore_env["id"]
    store.update_song(sid, {"library": {"enrich_ignored": True}})
    sc = store.sidecar_path(mp)
    sc.unlink()
    store.scan()
    reloaded = store.get_song_by_path(mp.name)
    assert reloaded["library"]["enrich_ignored"] is True


def test_bulk_enrich_skips_ignored_even_with_only_unenriched_false(ignore_env):
    client, store, fake, sid = ignore_env["client"], ignore_env["store"], ignore_env["fake"], ignore_env["id"]
    client.post(f"/api/v1/songs/{sid}/ignore", json={"ignored": True})

    r = client.post("/api/v1/enrich", json={"sources": ["deezer"], "only_unenriched": False, "fetch_artwork": False})
    assert r.status_code == 201
    j = wait_job(client, r.get_json()["id"])
    assert j["total"] == 0, f"Bulk job should have 0 target songs when only song is ignored, got {j['total']}"
    assert j["matched_count"] == 0

    # Runtime check: manually built bulk job containing ignored song skips without API requests.
    runtime_enr = MetadataEnricher(store, http_get=fake, start_worker=False)
    fake.calls.clear()
    rjob = EnrichJob(
        id="rt_ign",
        song_ids=[sid],
        overwrite=False,
        fetch_artwork=False,
        sources=["deezer"],
        min_score=0.65,
        only_unenriched=False,
        is_bulk=True,
        apply=False,
    )
    runtime_enr._run_job(rjob)
    assert rjob.skipped_count == 1 and rjob.processed == 1 and rjob.matched_count == 0
    assert fake.calls == [], f"Ignored song triggered API requests: {fake.calls}"

    # Explicit per-song enrich STILL works on ignored song (manual override allowed).
    r2 = client.post(f"/api/v1/songs/{sid}/enrich", json={"sources": ["deezer"], "fetch_artwork": False, "overwrite": True})
    assert r2.status_code == 201
    j2 = wait_job(client, r2.get_json()["id"])
    assert j2["matched_count"] == 1, "Explicit single-song enrich should still propose a match for an ignored song"


def test_ignore_clears_pending_proposals_and_query_filter(ignore_env):
    client, sid = ignore_env["client"], ignore_env["id"]

    # Submit a review proposal for this song.
    r = client.post(f"/api/v1/songs/{sid}/enrich", json={"sources": ["deezer"], "fetch_artwork": False, "overwrite": True})
    assert wait_job(client, r.get_json()["id"])["status"] == "completed"
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 1

    # Ignoring removes its pending proposal from the review queue immediately.
    client.post(f"/api/v1/songs/{sid}/ignore", json={"ignored": True})
    assert client.get("/api/v1/enrich/proposals").get_json()["count"] == 0

    # Filter endpoints & /api/library field.
    assert client.get("/api/v1/songs?enrich_ignored=true").get_json()["total"] == 1
    assert client.get("/api/v1/songs?enrich_ignored=false").get_json()["total"] == 0
    lib_files = client.get("/api/library").get_json()["files"]
    assert next(f for f in lib_files if f.get("id") == sid)["enrich_ignored"] is True
