from __future__ import annotations

import base64
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yt_dlp
from mutagen.id3 import ID3

from app import create_app
from downloader import DownloadManager, Settings
from library import LibraryStore, META_DIR_NAME
from metadata import CATALOG_FILENAME
from tags_io import embed_artwork, read_artwork


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _ffmpeg_bin() -> str:
    local = Path(__file__).resolve().parents[1] / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    if local.exists():
        return str(local)
    which = shutil.which("ffmpeg")
    if not which:
        pytest.skip("ffmpeg required for replacement audio tests")
    return which


class FakeReplaceYdl:
    """Fake YoutubeDL that produces REAL ffmpeg-encoded audio files into opts paths."""

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url: str, download=True):
        opts = self.opts
        home = Path(opts["paths"]["home"])
        home.mkdir(parents=True, exist_ok=True)

        ext = "mp3"
        quality = "320"
        for pp in opts.get("postprocessors", []):
            if pp.get("key") == "FFmpegExtractAudio":
                ext = pp.get("preferredcodec", "mp3")
                quality = str(pp.get("preferredquality") or "320")
        if ext not in ("mp3", "m4a"):
            ext = "m4a"

        info = {
            "id": "newyt123456",
            "title": "Some Messy YouTube Video Title (Official Video) 4K",
            "webpage_url": url,
            "uploader": "Random YouTube Channel",
            "channel": "Random YouTube Channel",
            "upload_date": "20240202",
            "duration": 8.0,
        }

        hooks = opts.get("progress_hooks", [])

        def emit(step: int, total: int = 10):
            payload = {
                "status": "downloading",
                "downloaded_bytes": step * 10,
                "total_bytes": total * 10,
                "speed": 1_000_000.0,
                "eta": 1,
                "info_dict": info,
            }
            for h in hooks:
                h(payload)

        if "fail" in url:
            emit(3)
            # Simulate partial file left in staging by yt-dlp/ffmpeg.
            (home / "partial_download.webm").write_bytes(b"partial-junk")
            raise yt_dlp.utils.DownloadError("ERROR: Video unavailable (fake)")

        steps = 40 if "slow" in url else 3
        for s in range(1, steps + 1):
            if "slow" in url:
                time.sleep(0.05)
            emit(min(s, 10))

        out = home / f"replacement.{ext}"
        ff = _ffmpeg_bin()
        codec_args = ["-b:a", f"{quality}k"] if ext == "mp3" else ["-c:a", "aac", "-b:a", f"{quality}k"]
        subprocess.run(
            [ff, "-y", "-f", "lavfi", "-i", "sine=frequency=880:duration=8", *codec_args, str(out)],
            check=True,
            capture_output=True,
        )

        for h in opts.get("postprocessor_hooks", []):
            h({"status": "started", "postprocessor": "FFmpegExtractAudio", "info_dict": info})
        for h in opts.get("postprocessor_hooks", []):
            h({"status": "finished", "postprocessor": "FFmpegExtractAudio", "info_dict": {**info, "filepath": str(out)}})
        for h in opts.get("post_hooks", []):
            h(str(out))

        return {**info, "filepath": str(out), "ext": ext}


@pytest.fixture
def replace_env(tmp_path):
    music = tmp_path / "music"
    music.mkdir(parents=True, exist_ok=True)
    audio_path = music / "trk_low.mp3"
    ff = _ffmpeg_bin()
    subprocess.run(
        [ff, "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=5", "-b:a", "64k", str(audio_path)],
        check=True,
        capture_output=True,
    )
    assert embed_artwork(audio_path, PNG_1X1, "image/png")

    settings = Settings(music_dir=music, default_format="mp3", default_quality="320")
    store = LibraryStore(music)
    store.scan()

    song = store.get_song_by_path("trk_low.mp3")
    sid = song["id"]
    store.update_song(
        sid,
        {
            "title": "Curated Song Title",
            "artist": "Curated Artist",
            "album": "Curated Album",
            "isrc": "USRC17607839",
            "year": 2019,
            "genres": ["Jazz"],
            "library": {
                "rating": 5,
                "play_count": 42,
                "favorite": True,
                "notes": "Keep my notes",
            },
        },
        sync_id3=True,
    )

    manager = DownloadManager(settings, ydl_factory=FakeReplaceYdl, start_workers=True, library_store=store)
    app = create_app(settings=settings, store=store, manager=manager, background_scan=False)
    app.testing = True
    c = app.test_client()

    # Put song into two playlists via HTTP API.
    p1 = c.post("/api/v1/playlists", json={"name": "Mix A"}).get_json()
    p2 = c.post("/api/v1/playlists", json={"name": "Mix B"}).get_json()
    assert c.post(f"/api/v1/playlists/{p1['id']}/songs", json={"song_ids": [sid]}).status_code == 200
    assert c.post(f"/api/v1/playlists/{p2['id']}/songs", json={"song_ids": [sid]}).status_code == 200

    yield {
        "client": c,
        "store": store,
        "music": music,
        "sid": sid,
        "audio_path": audio_path,
        "p1": p1["id"],
        "p2": p2["id"],
    }

    # Let worker pool settle before tmp_path teardown.
    for _ in range(50):
        jobs = manager.list_jobs()
        if not any(j["status"] in ("queued", "downloading", "processing") for j in jobs):
            break
        time.sleep(0.1)


def _wait_job(c, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = c.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        last = r.get_json()["job"]
        if last["status"] in ("completed", "error", "cancelled"):
            return last
        time.sleep(0.15)
    raise AssertionError(f"Job did not finish in time: {last}")


def test_replace_audio_preserves_id_metadata_art_and_playlists(replace_env):
    e = replace_env
    c, store, music = e["client"], e["store"], e["music"]
    sid = e["sid"]
    old_bytes = e["audio_path"].read_bytes()
    before = c.get(f"/api/v1/songs/{sid}").get_json()
    assert before["audio"]["bitrate"] and before["audio"]["bitrate"] < 100_000  # ~64 kbps

    r = c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://www.youtube.com/watch?v=newyt123456", "format": "mp3", "quality": "320"})
    assert r.status_code == 202, r.get_json()
    job = r.get_json()["job"]
    assert job["kind"] == "replace" and job["replace_song_id"] == sid

    done = _wait_job(c, job["id"])
    assert done["status"] == "completed", done.get("error")
    assert done["old_bitrate"] and done["new_bitrate"] > done["old_bitrate"]

    updated = c.get(f"/api/v1/songs/{sid}").get_json()
    assert updated["id"] == sid
    # Audio specs really updated from 64kbps/5s -> ~320kbps/8s
    assert updated["audio"]["bitrate"] >= 280_000, updated["audio"]
    assert 7.0 <= updated["audio"]["duration"] <= 9.5, updated["audio"]
    assert updated["audio"]["path"] == "trk_low.mp3"
    assert updated["audio"]["filename"] == "trk_low.mp3"

    # Curated metadata untouched (not replaced by messy YouTube title)
    assert updated["title"] == "Curated Song Title"
    assert updated["artist"] == "Curated Artist"
    assert updated["album"] == "Curated Album"
    assert updated["isrc"] == "USRC17607839"
    assert updated["year"] == 2019
    assert updated["genres"] == ["Jazz"]
    assert updated["library"]["rating"] == 5
    assert updated["library"]["play_count"] == 42
    assert updated["library"]["notes"] == "Keep my notes"
    # Source provenance updated to new YouTube link
    assert updated["source"]["url"] == "https://www.youtube.com/watch?v=newyt123456"

    # Embedded ID3 tags on new file reflect curated metadata, not YouTube's title
    tags = ID3(str(e["audio_path"]))
    assert str(tags["TIT2"]) == "Curated Song Title"
    assert str(tags["TSRC"]) == "USRC17607839"

    # Cover art preserved (original custom PNG bytes, not replaced/lost)
    art = read_artwork(e["audio_path"])
    assert art is not None and art[0] == PNG_1X1

    # Different bytes on disk and sidecar updated
    assert e["audio_path"].read_bytes() != old_bytes
    sc = music / "trk_low.mp3.json"
    assert sc.exists() and "partial" not in sc.read_text(encoding="utf-8")

    # Playlists still reference song_id in both playlists
    for pid in (e["p1"], e["p2"]):
        tracks = c.get(f"/api/v1/playlists/{pid}").get_json()["tracks"]
        assert [t["song_id"] for t in tracks] == [sid]

    # Staging + backups cleaned up (no stray audio files on share)
    assert store._walk_audio_files() == [e["audio_path"]]
    backups = music / META_DIR_NAME / "replace_backups"
    assert not backups.exists() or not list(backups.iterdir())

    # Full rescan keeps the exact same song id and does not create duplicates
    store.scan()
    all_songs, total = store.list_songs()
    assert total == 1 and all_songs[0]["id"] == sid
    assert store.get_song(sid)["audio"]["bitrate"] >= 280_000


def test_replace_audio_extension_change_updates_path_and_sidecar(replace_env):
    e = replace_env
    c, store, music = e["client"], e["store"], e["music"]
    sid = e["sid"]
    old_path = e["audio_path"]
    old_sc = music / "trk_low.mp3.json"
    assert old_path.exists() and old_sc.exists()

    r = c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://youtu.be/newyt123456", "format": "m4a", "quality": "256"})
    assert r.status_code == 202
    done = _wait_job(c, r.get_json()["job"]["id"])
    assert done["status"] == "completed", done.get("error")

    updated = c.get(f"/api/v1/songs/{sid}").get_json()
    assert updated["id"] == sid
    assert updated["audio"]["path"] == "trk_low.m4a"
    assert updated["audio"]["filename"] == "trk_low.m4a"
    assert updated["audio"]["container"] == "m4a"
    assert not old_path.exists(), "Old MP3 should be removed when replaced with M4A at new path"
    assert not old_sc.exists(), "Old MP3 sidecar should be removed when extension changes"
    assert (music / "trk_low.m4a").exists()
    assert (music / "trk_low.m4a.json").exists()

    # Still in both playlists, still single song after scan
    store.scan()
    all_songs, total = store.list_songs()
    assert total == 1 and all_songs[0]["id"] == sid and all_songs[0]["audio"]["path"] == "trk_low.m4a"
    for pid in (e["p1"], e["p2"]):
        assert len(c.get(f"/api/v1/playlists/{pid}").get_json()["tracks"]) == 1


def test_replace_audio_failure_keeps_original_file_untouched(replace_env):
    e = replace_env
    c, music, sid = e["client"], e["music"], e["sid"]
    original_bytes = e["audio_path"].read_bytes()
    before_doc = c.get(f"/api/v1/songs/{sid}").get_json()

    r = c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://www.youtube.com/watch?v=fail12345"})
    assert r.status_code == 202
    done = _wait_job(c, r.get_json()["job"]["id"])
    assert done["status"] == "error"
    assert "Original audio file was not changed" in (done["error"] or "")

    assert e["audio_path"].read_bytes() == original_bytes
    after_doc = c.get(f"/api/v1/songs/{sid}").get_json()
    assert after_doc["audio"]["size_bytes"] == before_doc["audio"]["size_bytes"]
    assert after_doc["audio"]["mtime"] == before_doc["audio"]["mtime"]
    # Partial staging files removed; nothing stray added to share
    jobs_dir = music / META_DIR_NAME / "replace_jobs"
    assert not jobs_dir.exists() or not list(jobs_dir.iterdir())
    assert len([p for p in music.iterdir() if p.suffix == ".mp3"]) == 1


def test_replace_audio_cancel_keeps_original(replace_env):
    e = replace_env
    c, sid = e["client"], e["sid"]
    original_bytes = e["audio_path"].read_bytes()

    r = c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://www.youtube.com/watch?v=slow12345"})
    assert r.status_code == 202
    jid = r.get_json()["job"]["id"]

    # Submitting a second replacement for the same song while active is rejected.
    r_dup = c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://www.youtube.com/watch?v=other123"})
    assert r_dup.status_code == 400

    # Wait until actively downloading then cancel.
    deadline = time.time() + 5
    while time.time() < deadline:
        st = c.get(f"/api/jobs/{jid}").get_json()["job"]["status"]
        if st == "downloading":
            break
        time.sleep(0.05)
    rc = c.post(f"/api/jobs/{jid}/cancel")
    assert rc.status_code == 200
    done = _wait_job(c, jid, timeout=15)
    assert done["status"] == "cancelled", done
    assert e["audio_path"].read_bytes() == original_bytes


def test_replace_audio_api_validation_and_html(replace_env):
    c, sid = replace_env["client"], replace_env["sid"]

    assert c.get("/api/jobs/nonexistent-job").status_code == 404
    assert c.post(f"/api/v1/songs/{sid}/replace-audio", json={}).status_code == 400
    assert c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://vimeo.com/123"}).status_code == 400
    assert c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://youtu.be/abc", "format": "wav"}).status_code == 400
    assert c.post(f"/api/v1/songs/{sid}/replace-audio", json={"url": "https://youtu.be/abc", "quality": "999"}).status_code == 400
    assert c.post("/api/v1/songs/does-not-exist/replace-audio", json={"url": "https://youtu.be/abc"}).status_code == 404

    # Shared modal exposes Replace audio tab on all pages
    for path in ("/", "/playlists", "/songs"):
        html = c.get(path).data.decode("utf-8")
        assert 'data-meta-tab="replace"' in html and "Replace audio" in html
    js = c.get("/static/metadata-modal.js").data.decode("utf-8")
    assert "/replace-audio" in js and "renderReplaceTab" in js
