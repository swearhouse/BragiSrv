from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

from enrich import MetadataEnricher
from library import LibraryStore
from downloader import Settings
from app import create_app

from test_enrich import write_test_song


class SearchGenresHttp:
    def __init__(self):
        self.album_urls: list[str] = []

    def __call__(self, url: str, headers: dict, timeout: float):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)

        if "api.deezer.com" in url:
            if parsed.path == "/search":
                return 200, json.dumps({
                    "data": [
                        {
                            "id": 5001,
                            "title": "+ sargasso +",
                            "title_short": "+ sargasso +",
                            "duration": 216,
                            "artist": {"id": 1, "name": "Vildhjarta"},
                            "album": {"id": 801, "title": "Album One"},
                        },
                        {
                            "id": 5002,
                            "title": "+ sargasso + (alt)",
                            "duration": 215,
                            "artist": {"id": 1, "name": "Vildhjarta"},
                            "album": {"id": 802, "title": "Album Two"},
                        },
                    ]
                }).encode("utf-8"), {"Content-Type": "application/json"}

            if parsed.path.startswith("/album/"):
                self.album_urls.append(url)
                aid = parsed.path.rsplit("/", 1)[-1]
                if aid == "801":
                    return 200, json.dumps({
                        "id": 801,
                        "genres": {"data": [{"id": 152, "name": "Rock"}, {"id": 464, "name": "Metal"}, {"id": 464, "name": "Metal"}]},
                        "release_date": "2013-04-04",
                    }).encode("utf-8"), {"Content-Type": "application/json"}
                # Simulate failure / non-JSON for album 802 -> genres should be [] without erroring search
                return 200, b"\xff\xd8\xff\xe0not-json", {"Content-Type": "image/jpeg"}

        if parsed.path == "/ws/2/recording/":
            return 200, json.dumps({
                "recordings": [
                    {
                        "id": "mb-g1",
                        "title": "+ sargasso +",
                        "score": 98,
                        "length": 216000,
                        "first-release-date": "2012-01-02",
                        "artist-credit": [{"name": "Vildhjarta", "artist": {"id": "a1", "name": "Vildhjarta"}}],
                        "genres": [{"name": "metal", "count": 2}, {"name": "djent", "count": 6}],
                    },
                    {
                        "id": "mb-g2",
                        "title": "+ sargasso + (tags only)",
                        "score": 80,
                        "length": 216000,
                        "artist-credit": [{"name": "Vildhjarta", "artist": {"id": "a1", "name": "Vildhjarta"}}],
                        "tags": [
                            {"name": "seen live", "count": 9},
                            {"name": "progressive metal", "count": 4},
                            {"name": "djent", "count": 3},
                        ],
                    },
                    {
                        "id": "mb-g3",
                        "title": "+ sargasso + (none)",
                        "score": 50,
                        "length": 216000,
                        "artist-credit": [{"name": "Someone", "artist": {"id": "a2", "name": "Someone"}}],
                    },
                ]
            }).encode("utf-8"), {"Content-Type": "application/json"}

        return 404, b"", {}


def test_manual_search_returns_genres_for_both_sources(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    write_test_song(music, "trk_1.mp3", "sargasso", "Vildhjarta", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()

    fake = SearchGenresHttp()
    enr = MetadataEnricher(
        store,
        http_get=fake,
        dz_min_interval=0.0,
        mb_min_interval=0.0,
        backoff_seconds=(0.0,),
        start_worker=False,
    )
    app = create_app(settings=Settings(music_dir=music), store=store, enricher=enr, background_scan=False)
    app.testing = True
    c = app.test_client()

    r = c.post("/api/v1/enrich/search", json={"query": "Vildhjarta sargasso", "sources": ["deezer", "musicbrainz"], "limit": 10})
    assert r.status_code == 200
    body = r.get_json()
    cands = body["candidates"]
    assert len(cands) == 5
    for cand in cands:
        assert "genres" in cand and isinstance(cand["genres"], list)

    dz = {str(c["candidate_id"]): c for c in cands if c["source"] == "deezer"}
    mb = {str(c["candidate_id"]): c for c in cands if c["source"] == "musicbrainz"}

    assert dz["5001"]["genres"] == ["Rock", "Metal"]  # deduplicated, ordered by Deezer
    assert dz["5001"]["year"] == 2013
    assert dz["5002"]["genres"] == []  # non-JSON response handled safely
    assert dz["5002"]["year"] is None
    assert mb["mb-g1"]["genres"] == ["djent", "metal"]  # sorted by vote count desc
    assert mb["mb-g1"]["year"] == 2012
    assert mb["mb-g2"]["genres"] == ["progressive metal", "djent"]  # tags fallback, 'seen live' filtered
    assert mb["mb-g3"]["genres"] == []

    # Both unique Deezer album IDs requested (and 801 not refetched twice)
    assert len(fake.album_urls) == 2


def test_manual_search_dz_only_with_inline_album_genres_makes_no_extra_album_calls(tmp_path, base_mp3_bytes):
    music = tmp_path / "music"
    write_test_song(music, "trk_1.mp3", "song", "Band", base_mp3_bytes)
    store = LibraryStore(music)
    store.scan()

    calls = []

    def fake_http(url, headers, timeout):
        calls.append(url)
        if url.startswith("https://api.deezer.com/search"):
            return 200, json.dumps({
                "data": [{
                    "id": 77,
                    "title": "Song",
                    "duration": 200,
                    "artist": {"id": 1, "name": "Band"},
                    "album": {
                        "id": 99,
                        "title": "LP",
                        "release_date": "2024-02-02",
                        "genres": {"data": [{"id": 1, "name": "Electronic"}]},
                    },
                }]
            }).encode("utf-8"), {}
        raise AssertionError(f"Unexpected extra HTTP call: {url}")

    enr = MetadataEnricher(store, http_get=fake_http, dz_min_interval=0.0, mb_min_interval=0.0, start_worker=False)
    res = enr.manual_search(query="song band", sources=["deezer"], limit=5)
    assert len(res["candidates"]) == 1
    assert res["candidates"][0]["genres"] == ["Electronic"]
    assert res["candidates"][0]["year"] == 2024
    assert len(calls) == 1  # only /search; inline album genres used directly
