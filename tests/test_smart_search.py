from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from app import create_app
from downloader import Settings
from enrich import MetadataEnricher
from library import LibraryStore
from title_parser import build_hypotheses

from test_enrich import write_test_song

CASES = [
    (
        "Mega Tubes feat (Alena Spanger) by Moon Hooch XxSi1v3rxX",
        "XxSi1v3rxX",
        "Moon Hooch",
        "Mega Tubes",
    ),
    (
        "DJ Hazard - Machete JoeANewman",
        "JoeANewman",
        "DJ Hazard",
        "Machete",
    ),
    (
        "Otaku Boy - S3RL ft Jukebox AI S3RL",
        "AI S3RL",
        "S3RL",
        "Otaku Boy",
    ),
    (
        "Relient K - Be My Escape (Official Music Video) Gotee Records",
        "SomeUploader",
        "Relient K",
        "Be My Escape",
    ),
]


class StrictQueryFake:
    """Simulates strict search APIs that reject queries containing uploader junk or wrong artist fields."""

    def __init__(self, weak_fallback: bool = False):
        self.calls: list[str] = []
        self.weak_fallback = weak_fallback
        self.items_by_id: dict[int, dict] = {}

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        self.calls.append(url)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        if "api.deezer.com/search" in url:
            q = qs.get("q", [""])[0].lower()
            for _raw, _up, artist, title in CASES:
                a_l = artist.lower()
                t_l = title.lower()
                # Reject queries that contain uploader junk handles or wrong artist in artist: field.
                if "xxsi1v3rxx" in q or "joeanewman" in q:
                    return self._json({"data": []})
                # For Mega Tubes reject strict wrong artist 'XxSi1v3rxX'
                if 'artist:"xxsi1v3rxx"' in q:
                    return self._json({"data": []})
                if a_l in q and t_l in q:
                    if self.weak_fallback and ("gotee" in q or len(t_l) < 5):
                        # Weak partial candidate (low score, different artist/duration) for guardrail test
                        item = self._dz_item(999, "Unrelated Cover", "Someone Else", 400)
                        self.items_by_id[999] = item
                        return self._json({"data": [item]})
                    item = self._dz_item(101, title, artist, 200)
                    self.items_by_id[101] = item
                    return self._json({"data": [item]})
            # Fallback loose result when token subset matches title
            for _raw, _up, artist, title in CASES:
                if title.lower() in q:
                    item = self._dz_item(101, title, artist, 200)
                    self.items_by_id[101] = item
                    return self._json({"data": [item]})
            return self._json({"data": []})

        if "api.deezer.com/track/" in url:
            tid = int(parsed.path.rsplit("/", 1)[-1])
            base_item = self.items_by_id.get(tid) or self._dz_item(tid, "Track", "Artist", 200)
            detail = {
                **base_item,
                "bpm": 120,
                "track_position": 1,
                "disk_number": 1,
                "release_date": "2013-01-01",
            }
            return self._json(detail)

        if "musicbrainz.org" in url:
            # Simulate MusicBrainz overloaded for circuit-breaker tests when flag set.
            return self._json({"recordings": []})

        return 200, b"{}", {"Content-Type": "application/json"}

    @staticmethod
    def _dz_item(i, title, artist, dur):
        return {
            "id": i, "title": title, "title_short": title, "duration": dur, "isrc": "TESTISRC1",
            "artist": {"id": 1, "name": artist}, "album": {"id": 2, "title": title},
        }

    @staticmethod
    def _json(payload):
        return 200, json.dumps(payload).encode(), {"Content-Type": "application/json"}


@pytest.mark.parametrize("raw, uploader, exp_artist, exp_title", CASES)
def test_parser_first_hypothesis_extracts_clean_artist_title(raw, uploader, exp_artist, exp_title):
    song = {"title": raw, "artist": uploader, "source": {"title": raw, "channel": uploader}, "audio": {"filename": "trk_x.mp3"}}
    hyps = build_hypotheses(song)
    assert hyps[0]["artist"].lower() == exp_artist.lower()
    assert hyps[0]["title"].lower() == exp_title.lower()
    assert hyps[0]["fallback"] is False


@pytest.mark.parametrize("apply_mode", [True, False])
@pytest.mark.parametrize("raw, uploader, exp_artist, exp_title", CASES)
def test_smart_lookup_matches_all_four_strings_offline(raw, uploader, exp_artist, exp_title, apply_mode):
    with tempfile_dir() as td:
        store = LibraryStore(Path(td))
        fake = StrictQueryFake()
        enr = MetadataEnricher(store, http_get=fake, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(0.0,), start_worker=False)
        song = {"id": "s1", "title": raw, "artist": uploader, "audio": {"filename": "t.mp3", "duration": 200}, "source": {"title": raw, "channel": uploader, "duration": 200}, "library": {}}
        res = enr.lookup_song(song, overwrite=True, fetch_artwork=False, sources=["deezer"], apply=apply_mode)
        assert res["status"] == "matched"
        assert res["patch"]["artist"].lower() == exp_artist.lower()
        assert res["patch"]["title"].lower() == exp_title.lower()


from contextlib import contextmanager
import tempfile


@contextmanager
def tempfile_dir():
    with tempfile.TemporaryDirectory() as td:
        yield td


def test_strict_apply_true_rejects_weak_fallback_but_review_mode_proposes(tmp_path):
    music = tmp_path / "music"
    mp3 = write_test_song(music, "trk_weak.mp3", "DJ Hazard - Machete JoeANewman", "DJ Hazard", b"\x00" * 100)
    # Set realistic duration via direct store doc creation instead of dummy file scan:
    store = LibraryStore(music)
    store.scan()
    sid = store.get_song_by_path(mp3.name)["id"]
    song = store.get_song(sid)
    song["audio"]["duration"] = 200.0
    song["source"] = {"title": "DJ Hazard - Machete JoeANewman", "channel": "JoeANewman", "duration": 200.0}
    song["artist"] = "DJ Hazard"
    store._songs[sid] = song

    fake = StrictQueryFake(weak_fallback=True)
    # Force strict fallback path by only returning junk title (not containing Machete) for normal queries:
    orig = fake.__call__
    def custom_http(url, headers, timeout):
        from urllib.parse import urlparse
        if "api.deezer.com/search" in url:
            q = parse_qs(urlparse(url).query).get("q", [""])[0].lower()
            # Primary queries return nothing; title-only fallback returns weak candidate score ~0.6-0.75
            if 'artist:"dj hazard"' in q or q.startswith("dj hazard machete"):
                return 200, json.dumps({"data": []}).encode(), {}
            item = StrictQueryFake._dz_item(999, "Machete Joe Something", "Other Artist", 200)
            return 200, json.dumps({"data": [item]}).encode(), {}
        if "api.deezer.com/track/" in url:
            return 200, json.dumps({"id": 999, "title": "Machete Joe Something", "duration": 200, "artist": {"id": 9, "name": "Other Artist"}, "album": {"id": 3, "title": "Other"}}).encode(), {}
        return orig(url, headers, timeout)

    enr = MetadataEnricher(store, http_get=custom_http, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(0.0,), start_worker=False)
    song = store.get_song(sid)
    # Unreviewed auto-apply must REJECT weak fallback candidate.
    strict_res = enr.lookup_song(song, overwrite=True, sources=["deezer"], apply=True)
    assert strict_res["status"] == "unmatched", f"Strict auto-apply accepted weak fallback: {strict_res}"

    # Review mode proposes it so user can Accept/Decline.
    review_res = enr.lookup_song(song, overwrite=True, sources=["deezer"], apply=False)
    assert review_res["status"] == "matched"
    assert review_res["provenance"]["apply"] is False


def test_bulk_enrich_review_and_auto_apply_both_use_smart_search(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    for idx, (raw, uploader, _a, _t) in enumerate(CASES):
        write_test_song(music, f"trk_case{idx}.mp3", raw, uploader, base_mp3_bytes)

    store = LibraryStore(music)
    store.scan()
    # Set source.title / channel to raw YouTube strings and duration 200 for realistic matching.
    for s in store.list_songs()[0]:
        raw = next(c[0] for c in CASES if c[0] == s["title"] or c[0] == s["source"].get("title"))
        up = next(c[1] for c in CASES if c[0] == raw)
        store.update_song(s["id"], {"source": {"title": raw, "channel": up, "duration": 200}, "audio": {"duration": 200}}, sync_id3=False, refresh_catalog=False)
    store.refresh_catalog()

    fake = StrictQueryFake()
    enr = MetadataEnricher(store, http_get=fake, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(0.0,), start_worker=False)
    # Use running worker instance for API jobs:
    app = create_app(settings=Settings(music_dir=music), store=store, background_scan=False)
    app_ext_enr = app.extensions["enricher"]
    app_ext_enr.http_get = fake
    app_ext_enr.dz_limiter.min_interval = 0.0
    app_ext_enr.backoff_seconds = (0.0,)
    app.testing = True
    client = app.test_client()

    # 1) Bulk review mode (default apply=False) -> proposals for all 4 messy strings, nothing written yet.
    r = client.post("/api/v1/enrich", json={"sources": ["deezer"], "only_unenriched": False, "fetch_artwork": False, "overwrite": True})
    assert r.status_code == 201
    jid = r.get_json()["id"]
    deadline = time.time() + 8
    while time.time() < deadline:
        j = client.get(f"/api/v1/enrich/{jid}").get_json()
        if j["status"] in ("completed", "error"):
            break
        time.sleep(0.02)
    assert j["status"] == "completed" and j["matched_count"] == 4, j

    props = client.get("/api/v1/enrich/proposals").get_json()
    assert props["count"] == 4
    for s in store.list_songs()[0]:
        assert s["library"]["matched"] is False, "Review mode must not write before Accept!"

    # Accept all proposals -> metadata saved & matched=True for all 4.
    ra = client.post("/api/v1/enrich/proposals/accept-all")
    assert ra.status_code == 200 and ra.get_json()["accepted"] == 4
    matched_titles = {s["title"].lower() for s in store.list_songs()[0] if s["library"]["matched"]}
    assert {c[3].lower() for c in CASES} <= matched_titles

    # 2) Unreviewed auto-apply mode (apply=True) on a fresh messy song -> writes directly via smart ladder.
    write_test_song(music, "trk_newauto.mp3", "Relient K - Be My Escape (Official Music Video) Gotee Records", "Relient K", base_mp3_bytes)
    store.scan()
    new_song = store.get_song_by_path("trk_newauto.mp3")
    store.update_song(new_song["id"], {"source": {"title": "Relient K - Be My Escape (Official Music Video) Gotee Records", "channel": "Relient K", "duration": 200}, "audio": {"duration": 200}}, sync_id3=False)
    fake.calls.clear()

    r2 = client.post("/api/v1/enrich", json={"song_ids": [new_song["id"]], "sources": ["deezer"], "apply": True, "overwrite": True, "fetch_artwork": False})
    jid2 = r2.get_json()["id"]
    deadline = time.time() + 8
    while time.time() < deadline:
        j2 = client.get(f"/api/v1/enrich/{jid2}").get_json()
        if j2["status"] in ("completed", "error"):
            break
        time.sleep(0.02)
    assert j2["status"] == "completed" and j2["matched_count"] == 1, j2
    updated = store.get_song(new_song["id"])
    assert updated["title"] == "Be My Escape" and updated["library"]["matched"] is True


def test_mb_isrc_failure_circuit_breaks_text_search(tmp_path, base_mp3_bytes):
    from test_enrich import FakeEnrichHttp

    music = tmp_path / "music"
    write_test_song(music, "trk_cb.mp3", "Never Gonna Give You Up", "Rick Astley", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()
    song = store.list_songs()[0][0]
    store.update_song(song["id"], {"isrc": "GBARL0600786", "audio": {"duration": 211}}, sync_id3=False)

    fake = FakeEnrichHttp()
    mb_paths = []
    orig = fake.__call__
    def counting_http(url, headers, timeout):
        if "musicbrainz.org" in url:
            mb_paths.append(url)
        return orig(url, headers, timeout)

    # Make ISRC lookup fail with HttpRequestError so circuit breaker trips.
    from enrich import HttpRequestError
    def failing_http(url, headers, timeout):
        if "musicbrainz.org" in url:
            mb_paths.append(url)
            raise HttpRequestError("HTTP 503", status=503)
        return orig(url, headers, timeout)

    enr = MetadataEnricher(store, http_get=failing_http, dz_min_interval=0.0, mb_min_interval=0.0, backoff_seconds=(), start_worker=False)
    song = store.get_song(song["id"])
    res = enr.lookup_song(song, sources=["deezer", "musicbrainz"], fetch_artwork=False, apply=False)
    # Deezer still matches; only ISRC attempt touched MusicBrainz (no text-search storm on overloaded server).
    assert res["status"] == "matched"
    assert res["sources"] == ["deezer"]
    isrc_calls = [u for u in mb_paths if "/ws/2/isrc/" in u]
    text_search_calls = [u for u in mb_paths if "/ws/2/recording/?" in u]
    assert len(isrc_calls) == 1  # backoff_seconds=() -> 0 retries -> exactly 1 ISRC attempt
    assert len(text_search_calls) == 0, "Should NOT fire text search after ISRC circuit breaker tripped!"
