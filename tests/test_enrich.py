from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from jsonschema import Draft202012Validator
from mutagen.id3 import ID3

from app import create_app
from enrich import (
    HttpRequestError,
    MetadataEnricher,
    RateLimiter,
    clean_query_title,
    score_candidate,
    text_similarity,
)
from library import LibraryStore
from tags_io import read_artwork, read_tags_and_audio

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SONG_SCHEMA = json.loads((PROJECT_ROOT / "schemas/song.schema.json").read_text(encoding="utf-8"))
SONG_VALIDATOR = Draft202012Validator(SONG_SCHEMA)

# Valid minimal JPEG header + payload >= 64 bytes (embed_artwork does not decode pixels).
FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\xab" * 200 + b"\xff\xd9"

COVER_URL = "https://cdn-images.dzcdn.net/cover/test-1000x1000.jpg"


def write_test_song(music_dir: Path, filename: str, title: str, artist: str | None, base_bytes: bytes) -> Path:
    p = music_dir / filename
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(base_bytes)
    tags = ID3()
    from mutagen.id3 import TIT2, TPE1, TCON, TDRC

    tags.add(TIT2(encoding=3, text=[title]))
    if artist:
        tags.add(TPE1(encoding=3, text=[artist]))
    tags.add(TCON(encoding=3, text=["Music"]))
    tags.add(TDRC(encoding=3, text=["2009-10-25"]))  # YouTube upload date placeholder
    tags.save(str(p), v2_version=4, v1=0)
    return p


class FakeEnrichHttp:
    """Deterministic in-memory HTTP transport mimicking Deezer + MusicBrainz responses."""

    def __init__(self):
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.deezer_search_items: list[dict] = [make_deezer_item()]
        self.deezer_detail = make_deezer_detail()
        self.deezer_details_by_id: dict[int, dict] = {}
        self.mb_isrc_data = {"isrc": "GBARL0600786", "recordings": [make_mb_isrc_recording()]}
        self.mb_search_data = {
            "recordings": [
                {
                    "id": "mb-rec-1",
                    "title": "Never Gonna Give You Up",
                    "score": 100,
                    "first-release-date": "1987-11-16",
                    "length": 211000,
                    "artist-credit": [
                        {"name": "Rick Astley", "joinphrase": "", "artist": {"id": "mb-artist-1", "name": "Rick Astley"}}
                    ],
                }
            ]
        }
        self.mb_detail_data = make_mb_detail()
        self.mb_details_by_id: dict[str, dict] = {}
        self.fail_mb = False
        self.no_deezer_results = False
        self.deezer_quota_errors_remaining = 0
        self.cover_url = COVER_URL

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        self.calls.append((url, headers))
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        if "musicbrainz.org" in url:
            if self.fail_mb:
                raise HttpRequestError("HTTP 503 busy", status=503)
            # Verify required User-Agent header is sent.
            assert any(k.lower() == "user-agent" and "BragiSrv" in v for k, v in headers.items())
            if parsed.path.startswith("/ws/2/isrc/"):
                isrc = parsed.path.rsplit("/", 1)[-1]
                if isinstance(self.mb_isrc_data, Exception):
                    raise self.mb_isrc_data
                if self.mb_isrc_data is None or isrc != "GBARL0600786" and isrc not in str(self.mb_isrc_data):
                    return 404, b'{"error": "Not found"}', {"Content-Type": "application/json"}
                payload = self.mb_isrc_data
            elif parsed.path == "/ws/2/recording/":
                payload = self.mb_search_data
            elif parsed.path.startswith("/ws/2/recording/"):
                mbid = parsed.path.rsplit("/", 1)[-1]
                if mbid in self.mb_details_by_id:
                    payload = self.mb_details_by_id[mbid]
                else:
                    payload = self.mb_detail_data
            else:
                return 400, b"{}", {}
            return 200, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}

        if "api.deezer.com" in url:
            if self.no_deezer_results:
                return 200, b'{"data": [], "total": 0}', {"Content-Type": "application/json"}
            if self.deezer_quota_errors_remaining > 0:
                self.deezer_quota_errors_remaining -= 1
                return 200, json.dumps({"error": {"type": "OAuthException", "message": "Quota limit exceeded"}}).encode(), {}
            if parsed.path == "/search":
                import re

                q_str = qs.get("q", [""])[0]
                m_art = re.search(r'artist:"([^"]+)"', q_str)
                m_trk = re.search(r'track:"([^"]+)"', q_str)
                if m_art and m_trk:
                    item = make_deezer_item()
                    item["title"] = m_trk.group(1)
                    item["title_short"] = m_trk.group(1)
                    item["duration"] = 5
                    item["artist"] = {"id": 6160, "name": m_art.group(1)}
                    return 200, json.dumps({"data": [item], "total": 1}).encode(), {}
                return 200, json.dumps({"data": self.deezer_search_items, "total": len(self.deezer_search_items)}).encode(), {}
            if parsed.path.startswith("/track/"):
                tid = int(parsed.path.rsplit("/", 1)[-1])
                if tid in self.deezer_details_by_id:
                    return 200, json.dumps(self.deezer_details_by_id[tid]).encode(), {}
                d = dict(self.deezer_detail)
                d["id"] = tid
                # Match duration/artists to last requested search item if synthesized.
                last_q = next((parse_qs(urlparse(u).query).get("q", [""])[0] for u, _ in reversed(self.calls) if "/search" in u), "")
                import re

                m_art = re.search(r'artist:"([^"]+)"', last_q)
                m_trk = re.search(r'track:"([^"]+)"', last_q)
                if m_art and m_trk:
                    d["title"] = m_trk.group(1)
                    d["title_short"] = m_trk.group(1)
                    d["duration"] = 5
                    d["artist"] = {"id": 6160, "name": m_art.group(1)}
                    d["contributors"] = [{"id": 6160, "name": m_art.group(1), "role": "Main"}]
                return 200, json.dumps(d).encode(), {}

        # Image download URLs.
        return 200, FAKE_JPEG, {"Content-Type": "image/jpeg"}


def make_deezer_item(dz_id: int = 1001) -> dict:
    return {
        "id": dz_id,
        "title": "Never Gonna Give You Up",
        "title_short": "Never Gonna Give You Up",
        "duration": 213,
        "isrc": "GBARL0600786",
        "link": f"https://www.deezer.com/track/{dz_id}",
        "artist": {"id": 6160, "name": "Rick Astley"},
        "album": {
            "id": 303,
            "title": "Whenever You Need Somebody",
            "cover_xl": COVER_URL,
            "cover_big": COVER_URL,
        },
    }


def make_deezer_detail() -> dict:
    d = make_deezer_item()
    d.update(
        {
            "bpm": 113.3,
            "gain": -10.9,
            "track_position": 1,
            "disk_number": 1,
            "release_date": "1987-11-12",
            "contributors": [
                {"id": 6160, "name": "Rick Astley", "role": "Main"},
                {"id": 9999, "name": "Featured Guest", "role": "Featured"},
            ],
            "preview": "https://cdn-preview.dzcdn.net/preview.mp3",
        }
    )
    d["album"] = {**d["album"], "artist": {"id": 6160, "name": "Rick Astley"}}
    return d


def make_mb_isrc_recording() -> dict:
    return {
        "id": "mb-rec-1",
        "title": "Never Gonna Give You Up",
        "length": 211000,
        "first-release-date": "1987-11-16",
        "artist-credit": [
            {"name": "Rick Astley", "joinphrase": "", "artist": {"id": "mb-artist-1", "name": "Rick Astley"}}
        ],
    }


def make_mb_detail() -> dict:
    return {
        "id": "mb-rec-1",
        "title": "Never Gonna Give You Up",
        "length": 211000,
        "first-release-date": "1987-11-16",
        "artist-credit": [
            {"name": "Rick Astley", "joinphrase": "", "artist": {"id": "mb-artist-1", "name": "Rick Astley"}}
        ],
        "genres": [
            {"name": "Pop", "count": 5},
            {"name": "Dance-pop", "count": 3},
            {"name": "Blue-eyed soul", "count": 1},
        ],
        "releases": [
            {
                "id": "mb-rel-comp",
                "title": "80s Party Compilation",
                "date": "1986-01-01",
                "status": "Official",
                "release-group": {"id": "rg-comp", "primary-type": "Album", "secondary-types": ["Compilation"]},
            },
            {
                "id": "mb-rel-studio",
                "title": "Whenever You Need Somebody",
                "date": "1987-11-12",
                "status": "Official",
                "release-group": {"id": "rg-studio", "primary-type": "Album", "secondary-types": []},
            },
        ],
    }


@pytest.fixture
def enrich_env(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    s1 = write_test_song(music, "trk_aaa11111111.mp3", "Never Gonna Give You Up", "Rick Astley", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    # Model a YouTube-downloaded track whose release_date was populated from upload_date.
    sid0 = store.get_song_by_path("trk_aaa11111111.mp3")["id"]
    store.update_song(sid0, {"source": {"upload_date": "2009-10-25", "provider": "youtube"}}, sync_id3=False)

    fake = FakeEnrichHttp()
    enricher = MetadataEnricher(
        store,
        http_get=fake,
        mb_min_interval=0.0,
        dz_min_interval=0.0,
        backoff_seconds=(0.0, 0.0, 0.0),
    )
    app = create_app(settings=store_settings(music), store=store, enricher=enricher, background_scan=False)
    app.testing = True
    return {"client": app.test_client(), "store": store, "enricher": enricher, "fake": fake, "mp3": s1, "music": music}


def store_settings(music: Path):
    from downloader import Settings

    return Settings(music_dir=music, max_workers=1)


def wait_enrich_job(client, job_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/v1/enrich/{job_id}")
        assert r.status_code == 200
        job = r.get_json()
        if job["status"] in ("completed", "cancelled", "error"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"Enrichment job {job_id} did not finish within {timeout}s")


# ------------------------------------------------------------- pure scoring


def test_text_similarity_and_version_penalty():
    assert text_similarity("Never Gonna Give You Up", "Never Gonna Give You Up") == 1.0
    assert clean_query_title("Rick - Song (Official Music Video)") == "Rick - Song"

    q_title, q_artist, dur = "Never Gonna Give You Up", "Rick Astley", 213
    good_score, _ = score_candidate(q_title, q_artist, dur, "Never Gonna Give You Up", ["Rick Astley"], 211)
    live_score, _ = score_candidate(q_title, q_artist, dur, "Never Gonna Give You Up (Live at Wembley)", ["Rick Astley"], 212)
    sped_score, _ = score_candidate(q_title, q_artist, dur, "Never Gonna Give You Up (Sped Up)", ["Rick Astley"], 170)
    assert good_score > 0.9
    assert live_score < good_score - 0.2
    assert sped_score < 0.65


def test_rate_limiter_spacing_and_cancel():
    rl = RateLimiter(0.08)
    t0 = time.monotonic()
    assert rl.wait()
    assert rl.wait()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.075

    ev = threading.Event()
    ev.set()
    t1 = time.monotonic()
    assert rl.wait(ev) is False
    assert (time.monotonic() - t1) < 0.05


# ------------------------------------------------------- enrichment flows


def test_combined_enrichment_fills_metadata_cover_and_validates_schema(enrich_env):
    client, store, fake = enrich_env["client"], enrich_env["store"], enrich_env["fake"]
    song_id = store.list_songs()[0][0]["id"]

    r = client.post(f"/api/v1/songs/{song_id}/enrich", json={"overwrite": False, "fetch_artwork": True, "apply": True})
    assert r.status_code == 201
    job = wait_enrich_job(client, r.get_json()["id"])
    assert job["status"] == "completed"
    assert job["matched_count"] == 1
    assert job["unmatched_count"] == 0

    song = client.get(f"/api/v1/songs/{song_id}").get_json()
    SONG_VALIDATOR.validate(song)

    # Non-overwrite keeps title/artist, fills album, genres (replaces ['Music']), BPM, ISRC, dates & IDs.
    assert song["title"] == "Never Gonna Give You Up"
    assert song["artist"] == "Rick Astley"
    assert song["album"] == "Whenever You Need Somebody"
    assert song["genres"] == ["Pop", "Dance-pop", "Blue-eyed soul"]
    assert song["bpm"] == 113.3
    assert song["isrc"] == "GBARL0600786"
    assert song["track_number"] == 1
    assert song["year"] == 1987
    assert song["release_date"] == "1987-11-12"

    ids = song["external_ids"]
    assert ids["musicbrainz_recording"] == "mb-rec-1"
    assert ids["musicbrainz_release"] == "mb-rel-studio", "Studio album must be chosen over compilation"
    assert ids["musicbrainz_artist"] == "mb-artist-1"
    assert ids["deezer_track"] == "1001"
    assert ids["deezer_album"] == "303"

    enr = song["extra"]["enrichment"]
    assert enr["status"] == "matched"
    assert set(enr["sources"]) == {"deezer", "musicbrainz"}
    assert enr["score"] > 0.8

    # Explicit library.matched flag in metadata + persisted as ID3 TXXX frame in MP3.
    assert song["library"]["matched"] is True
    assert song["library"]["matched_at"] is not None
    assert set(song["library"]["match_sources"]) == {"deezer", "musicbrainz"}
    txxx_descs = [t.desc for t in ID3(str(enrich_env["mp3"])).getall("TXXX")]
    assert "BRAGI_MATCH" in txxx_descs

    # /api/library entry for the BragiSrv UI carries matched info for the green badge.
    lib_files = client.get("/api/library").get_json()["files"]
    match_entry = next(f for f in lib_files if f["id"] == song_id)
    assert match_entry["matched"] is True
    assert match_entry["duration"] == song["audio"]["duration"]

    # Cover art embedded in real MP3 and exposed via artwork API.
    assert song["artwork"]["embedded"] is True
    art_resp = client.get(f"/api/v1/songs/{song_id}/artwork")
    assert art_resp.status_code == 200
    assert art_resp.data == FAKE_JPEG
    assert read_artwork(enrich_env["mp3"])[0] == FAKE_JPEG

    # Sidecar on disk matches and is schema-valid.
    sidecar = json.loads((enrich_env["mp3"].parent / (enrich_env["mp3"].name + ".json")).read_text("utf-8"))
    SONG_VALIDATOR.validate(sidecar)

    # Check ISRC endpoint used (exact ISRC lookup before text search).
    isrc_calls = [u for u, _ in fake.calls if "/ws/2/isrc/" in u]
    assert len(isrc_calls) >= 1


def test_overwrite_updates_title_artist_and_extra_preserved(enrich_env, base_mp3_bytes):
    store = enrich_env["store"]
    # Add another song with messy YouTube title and custom extra metadata.
    messy_mp3 = write_test_song(
        store.music_dir, "trk_bbb22222222.mp3", "Rick Astley - Never Gonna Give You Up (Official Music Video)", "Rick Astley VEVO", base_mp3_bytes
    )
    store.scan()
    messy_id = store.get_song_by_path("trk_bbb22222222.mp3")["id"]
    store.update_song(messy_id, {"extra": {"user_tag": "keep_me"}})

    # Non-overwrite run leaves messy title/artist alone.
    res1 = enrich_env["enricher"].enrich_song(store.get_song(messy_id), overwrite=False, sources=["deezer", "musicbrainz"])
    assert res1["status"] == "matched"
    after_non_overwrite = store.get_song(messy_id)
    assert after_non_overwrite["title"] == "Rick Astley - Never Gonna Give You Up (Official Music Video)"
    assert after_non_overwrite["artist"] == "Rick Astley VEVO"
    assert after_non_overwrite["album"] == "Whenever You Need Somebody"

    # Overwrite run cleans title and artist and still preserves custom extra keys.
    enrich_env["enricher"].enrich_song(store.get_song(messy_id), overwrite=True, sources=["deezer", "musicbrainz"])
    after_overwrite = store.get_song(messy_id)
    assert after_overwrite["title"] == "Never Gonna Give You Up"
    assert after_overwrite["artist"] == "Rick Astley"
    assert after_overwrite["extra"]["user_tag"] == "keep_me"


def test_source_selection_only_queries_chosen_source(enrich_env):
    enricher = enrich_env["enricher"]
    fake = enrich_env["fake"]
    store = enrich_env["store"]
    song = store.list_songs()[0][0]

    enricher.enrich_song(song, sources=["deezer"], overwrite=False)
    assert fake.calls and all("musicbrainz.org" not in u for u, _ in fake.calls)

    fake.calls.clear()
    enricher.enrich_song(song, sources=["musicbrainz"], overwrite=False, fetch_artwork=False)
    assert fake.calls and all("musicbrainz.org" in u for u, _ in fake.calls)


def test_isrc_404_falls_back_to_musicbrainz_text_search(enrich_env):
    enrich_env["fake"].mb_isrc_data = None  # simulates ISRC not found on MB (404)
    song = enrich_env["store"].list_songs()[0][0]

    res = enrich_env["enricher"].enrich_song(song, sources=["musicbrainz"], fetch_artwork=False)
    assert res["status"] == "matched"
    assert res["sources"] == ["musicbrainz"]
    search_urls = [u for u, _ in enrich_env["fake"].calls if "/ws/2/recording/?" in u]
    assert len(search_urls) >= 1


def test_mb_down_still_applies_deezer_results_with_warning(enrich_env):
    enrich_env["fake"].fail_mb = True
    song = enrich_env["store"].list_songs()[0][0]

    res = enrich_env["enricher"].enrich_song(song, sources=["deezer", "musicbrainz"], fetch_artwork=True)
    assert res["status"] == "matched"
    assert res["sources"] == ["deezer"]

    after = enrich_env["store"].get_song(song["id"])
    assert after["bpm"] == 113.3
    assert after["album"] == "Whenever You Need Somebody"
    assert after["artwork"]["embedded"] is True
    enr = after["extra"]["enrichment"]
    assert enr["sources"] == ["deezer"]
    assert enr.get("warnings"), "Expected warning noting MusicBrainz failure"


def test_deezer_quota_error_retried(enrich_env):
    enrich_env["fake"].deezer_quota_errors_remaining = 2
    song = enrich_env["store"].list_songs()[0][0]
    res = enrich_env["enricher"].enrich_song(song, sources=["deezer"], fetch_artwork=False)
    assert res["status"] == "matched"


def test_no_match_preserves_fields_and_marks_no_match(enrich_env):
    enrich_env["fake"].no_deezer_results = True
    enrich_env["fake"].mb_search_data = {"recordings": []}
    song = enrich_env["store"].list_songs()[0][0]
    before_title = song["title"]

    res = enrich_env["enricher"].enrich_song(song, sources=["deezer", "musicbrainz"], fetch_artwork=False)
    assert res["status"] == "unmatched"
    after = enrich_env["store"].get_song(song["id"])
    assert after["title"] == before_title
    assert after["extra"]["enrichment"]["status"] == "no_match"


def test_enrich_api_bulk_skip_unenriched_validation_and_cancel(enrich_env, base_mp3_bytes):
    client, store = enrich_env["client"], enrich_env["store"]

    # Add 4 more songs so a job takes long enough to cancel reliably.
    for i in range(4):
        write_test_song(store.music_dir, f"trk_extra{i}.mp3", f"Song {i}", f"Artist {i}", base_mp3_bytes)
    store.scan()

    # Validation errors.
    assert client.post("/api/v1/enrich", json={"song_ids": ["does-not-exist"]}).status_code == 400
    assert client.post("/api/v1/enrich", json={"sources": []}).status_code == 400
    assert client.post("/api/v1/enrich", json={"min_score": "bad"}).status_code == 400

    # Bulk job on all 5 songs with Deezer-only (fast, 0s limiter).
    r = client.post("/api/v1/enrich", json={"sources": ["deezer"], "fetch_artwork": False, "only_unenriched": False, "apply": True})
    assert r.status_code == 201
    job_id = r.get_json()["id"]
    done = wait_enrich_job(client, job_id)
    assert done["status"] == "completed"
    assert done["total"] == 5
    assert done["matched_count"] == 5

    # Submitting with only_unenriched=True skips all matched songs -> total == 0.
    r2 = client.post("/api/v1/enrich", json={"sources": ["deezer"], "only_unenriched": True, "apply": True})
    done2 = wait_enrich_job(client, r2.get_json()["id"])
    assert done2["total"] == 0
    assert done2["status"] == "completed"

    # Cancellation of a slower job (musicbrainz enabled with real rate limiter).
    slow_enricher = MetadataEnricher(
        store,
        http_get=enrich_env["fake"],
        mb_min_interval=0.5,
        dz_min_interval=0.0,
        backoff_seconds=(0.1,),
    )
    app2 = create_app(settings=store_settings(store.music_dir), store=store, enricher=slow_enricher, background_scan=False)
    app2.testing = True
    c2 = app2.test_client()

    r3 = c2.post("/api/v1/enrich", json={"sources": ["musicbrainz"], "only_unenriched": False, "overwrite": False, "apply": True})
    jid3 = r3.get_json()["id"]
    # Give worker time to start processing song 1, then cancel.
    time.sleep(0.1)
    assert c2.post(f"/api/v1/enrich/{jid3}/cancel").status_code == 200
    final3 = wait_enrich_job(c2, jid3, timeout=5)
    assert final3["status"] == "cancelled"
    assert final3["processed"] < final3["total"]
    assert c2.post(f"/api/v1/enrich/{jid3}/cancel").status_code == 404


def test_deezer_prefers_earlier_studio_album_over_compilation_tie(enrich_env):
    fake = enrich_env["fake"]
    # Compilation track listed FIRST in Deezer search results, studio album track second.
    comp_item = make_deezer_item(2001)
    comp_item["album"] = {"id": 901, "title": "Reeling In The Decades", "cover_xl": COVER_URL}
    comp_detail = make_deezer_detail()
    comp_detail.update({"id": 2001, "track_position": 12, "disk_number": 2, "release_date": "2011-11-04"})
    comp_detail["album"] = {"id": 901, "title": "Reeling In The Decades", "cover_xl": COVER_URL, "artist": {"id": 6160, "name": "Rick Astley"}}

    studio_item = make_deezer_item(2002)
    studio_detail = make_deezer_detail()
    studio_detail.update({"id": 2002, "track_position": 1, "disk_number": 1, "release_date": "1987-11-12"})

    fake.deezer_search_items = [comp_item, studio_item]
    fake.deezer_details_by_id = {2001: comp_detail, 2002: studio_detail}

    # Turn off fake's per-query synthesis so our explicit two-item list is used.
    orig_call = fake.__call__

    def raw_search(url, headers, timeout):
        from urllib.parse import urlparse

        if urlparse(url).path == "/search":
            fake.calls.append((url, headers))
            return 200, json.dumps({"data": [comp_item, studio_item]}).encode(), {}
        return orig_call(url, headers, timeout)

    fake_call_orig = enrich_env["enricher"].http_get
    enrich_env["enricher"].http_get = raw_search
    try:
        song = enrich_env["store"].list_songs()[0][0]
        res = enrich_env["enricher"].enrich_song(song, sources=["deezer"], overwrite=False)
        assert res["status"] == "matched"
    finally:
        enrich_env["enricher"].http_get = fake_call_orig

    after = enrich_env["store"].get_song(song["id"])
    assert after["album"] == "Whenever You Need Somebody"
    assert after["track_number"] == 1
    assert after["release_date"] == "1987-11-12"


def test_mb_isrc_prefers_earliest_recording_on_tie(enrich_env):
    fake = enrich_env["fake"]
    new_rec = make_mb_isrc_recording()
    new_rec["id"] = "mb-rec-2011"
    new_rec["first-release-date"] = "2011-11-04"

    old_rec = make_mb_isrc_recording()
    old_rec["id"] = "mb-rec-1987"
    old_rec["first-release-date"] = "1987-11-16"

    fake.mb_isrc_data = {"isrc": "GBARL0600786", "recordings": [new_rec, old_rec]}

    old_detail = make_mb_detail()
    old_detail["id"] = "mb-rec-1987"
    new_detail = make_mb_detail()
    new_detail["id"] = "mb-rec-2011"
    fake.mb_details_by_id = {"mb-rec-1987": old_detail, "mb-rec-2011": new_detail}

    store = enrich_env["store"]
    s0 = store.list_songs()[0][0]
    store.update_song(s0["id"], {"isrc": "GBARL0600786"}, sync_id3=False)
    song = store.get_song(s0["id"])
    res = enrich_env["enricher"].enrich_song(song, sources=["musicbrainz"], fetch_artwork=False)
    assert res["status"] == "matched"
    after = enrich_env["store"].get_song(song["id"])
    assert after["external_ids"]["musicbrainz_recording"] == "mb-rec-1987"


def test_bulk_conflict_cancel_all_and_zero_requests_after_cancel(enrich_env, base_mp3_bytes):
    client, store, fake = enrich_env["client"], enrich_env["store"], enrich_env["fake"]
    for i in range(5):
        write_test_song(store.music_dir, f"trk_stop{i}.mp3", "Never Gonna Give You Up", "Rick Astley", base_mp3_bytes)
    store.scan()

    # Use slow rate limiter on a dedicated enricher so job stays busy.
    slow = MetadataEnricher(store, http_get=fake, dz_min_interval=0.4, mb_min_interval=0.0, backoff_seconds=(0.05,))
    app = create_app(settings=store_settings(store.music_dir), store=store, enricher=slow, background_scan=False)
    app.testing = True
    c = app.test_client()

    r1 = c.post("/api/v1/enrich", json={"sources": ["deezer"], "fetch_artwork": False, "only_unenriched": False})
    assert r1.status_code == 201
    # Submitting a second bulk job while one is active must be rejected with 409 (no stacking).
    r2 = c.post("/api/v1/enrich", json={"sources": ["deezer"], "fetch_artwork": False, "only_unenriched": False})
    assert r2.status_code == 409

    time.sleep(0.3)
    # Cancel all queued/running jobs.
    rc = c.post("/api/v1/enrich/cancel-all")
    assert rc.status_code == 200
    assert rc.get_json()["cancelled"] >= 1

    deadline = time.time() + 3
    while time.time() < deadline:
        jobs = c.get("/api/v1/enrich").get_json()
        if jobs["active"] == 0:
            break
        time.sleep(0.05)
    assert jobs["active"] == 0

    # Once cancelled, zero further outbound enrichment API requests are made.
    time.sleep(0.3)
    count_after_cancel = len(fake.calls)
    time.sleep(0.8)
    assert len(fake.calls) == count_after_cancel, "Requests continued after cancel-all!"


def test_runtime_only_unenriched_skips_already_matched_songs(enrich_env):
    from enrich import EnrichJob

    store = enrich_env["store"]
    fake = enrich_env["fake"]
    s1 = store.list_songs()[0][0]["id"]

    # Enrich song 1 directly first so it is marked 'matched'.
    enrich_env["enricher"].enrich_song(store.get_song(s1), sources=["deezer"], fetch_artwork=False, overwrite=True)
    assert store.get_song(s1)["extra"]["enrichment"]["status"] == "matched"

    # Simulate a job created with a broader target list that only filters at runtime.
    worker_enricher = MetadataEnricher(store, http_get=fake, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(0.0,))
    # Mark only s1 already matched; add another unenriched song s2 that fake won't match (so no extra matches).
    s2 = s1  # job containing only s1 -> must be skipped at runtime with 0 new API calls
    fake.calls.clear()

    job = EnrichJob(
        id="rtjob1",
        song_ids=[s2],
        overwrite=False,
        fetch_artwork=False,
        sources=["deezer"],
        min_score=0.65,
        only_unenriched=True,
        is_bulk=True,
    )
    with worker_enricher._lock:
        worker_enricher._jobs[job.id] = job
    worker_enricher._run_job(job)

    updated = worker_enricher.get_job("rtjob1")
    assert updated["status"] == "completed"
    assert updated["skipped_count"] == 1
    assert updated["processed"] == 1
    assert updated["matched_count"] == 0
    assert fake.calls == [], f"Expected zero outbound API requests for skipped song, got {fake.calls}"


def test_discogs_manual_search_and_apply(enrich_env):
    enricher = enrich_env["enricher"]
    enricher.set_discogs_token("test-discogs-token")
    enricher.discogs_limiter = RateLimiter(0)
    calls = []

    release = {
        "id": 123,
        "title": "Whenever You Need Somebody",
        "artists": [{"name": "Rick Astley"}],
        "released": "1987-11-16",
        "genres": ["Electronic"],
        "styles": ["Synth-pop"],
        "uri": "https://www.discogs.com/release/123",
        "tracklist": [{
            "position": "1",
            "title": "Never Gonna Give You Up",
            "duration": "3:32",
        }],
    }

    def discogs_http(url, headers, timeout):
        calls.append((url, headers))
        assert headers.get("Authorization") == "Discogs token=test-discogs-token"
        if "/database/search?" in url:
            data = {"results": [{"id": 123}]}
        elif url.endswith("/releases/123"):
            data = release
        else:
            raise AssertionError(f"Unexpected Discogs request URL: {url}")
        return 200, json.dumps(data).encode("utf-8"), {"Content-Type": "application/json"}

    enricher.http_get = discogs_http
    result = enricher.manual_search(
        query="Never Gonna Give You Up Rick Astley",
        sources=["discogs"],
        limit=5,
    )
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["source"] == "discogs"
    assert candidate["candidate_id"] == "123:0"
    assert candidate["duration"] == 212
    assert candidate["year"] == 1987
    assert candidate["genres"] == ["Synth-pop", "Electronic"]

    song_id = enrich_env["store"].list_songs()[0][0]["id"]
    automatic = enricher.lookup_song(
        enrich_env["store"].get_song(song_id),
        sources=["discogs"],
        fetch_artwork=False,
        apply=False,
    )
    assert automatic["status"] == "matched"
    assert automatic["sources"] == ["discogs"]
    assert automatic["patch"]["external_ids"]["discogs_release"] == "123"

    updated = enricher.apply_candidate(song_id, "discogs", candidate["candidate_id"], fetch_artwork=False)
    assert updated["album"] == "Whenever You Need Somebody"
    assert updated["release_date"] == "1987-11-16"
    assert updated["external_ids"]["discogs_release"] == "123"
    assert updated["genres"] == ["Synth-pop", "Electronic"]
    assert len(calls) == 5  # two searches/details and a final release fetch to apply the selected track
