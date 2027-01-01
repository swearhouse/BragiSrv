from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yt_dlp

from app import create_app
from downloader import (
    DownloadManager,
    Settings,
    is_allowed_youtube_host,
    parse_urls,
    validate_youtube_url,
)


class FakeYoutubeDL:
    """Mimics yt-dlp's YoutubeDL context manager, hooks, and exception wrapping."""

    # Shared concurrency tracking for concurrency tests.
    active_count = 0
    peak_active = 0
    counter_lock = threading.Lock()
    opts_log: list[dict] = []

    def __init__(self, opts):
        self.opts = opts
        FakeYoutubeDL.opts_log.append(opts)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def sanitize_info(self, info, remove_private_keys=False):
        return info

    def _video_title(self, url: str) -> str:
        parsed = urlparse(url)
        vid = parse_qs(parsed.query).get("v", [None])[0]
        if not vid:
            vid = parsed.path.rstrip("/").split("/")[-1] or "video"
        return f"Song_{vid}"

    def extract_info(self, url: str, download=True):
        opts = self.opts
        progress_hooks = opts.get("progress_hooks", [])
        pp_hooks = opts.get("postprocessor_hooks", [])
        post_hooks = opts.get("post_hooks", [])
        logger = opts.get("logger")
        home = Path(opts["paths"]["home"])
        home.mkdir(parents=True, exist_ok=True)

        ext = "mp3"
        for pp in opts.get("postprocessors", []):
            if pp.get("key") == "FFmpegExtractAudio":
                ext = pp.get("preferredcodec", "mp3")

        with FakeYoutubeDL.counter_lock:
            FakeYoutubeDL.active_count += 1
            FakeYoutubeDL.peak_active = max(FakeYoutubeDL.peak_active, FakeYoutubeDL.active_count)

        try:
            if "fail" in url:
                if logger:
                    logger.error("ERROR: Video unavailable")
                raise yt_dlp.utils.DownloadError("ERROR: Video unavailable")

            is_playlist_url = "playlist" in url and not opts.get("noplaylist", True)

            if is_playlist_url:
                entries = []
                total = 3
                for i in range(1, total + 1):
                    info = {
                        "id": f"plvid{i}",
                        "webpage_url": f"https://www.youtube.com/watch?v=plvid{i}",
                        "uploader": "Test Channel",
                        "upload_date": "20240115",
                        "duration": 180.0,
                        "title": f"PlaylistTrack_{i}",
                        "playlist_index": i,
                        "playlist_count": total,
                        "playlist_title": "Test Mix",
                    }
                    entries.append(self._simulate_one(url, info, ext, home, progress_hooks, pp_hooks, post_hooks, 0.02))
                return {"_type": "playlist", "title": "Test Mix", "entries": entries}

            info = {
                "id": url.rsplit("v=", 1)[-1].split("&")[0] if "v=" in url else url.rsplit("/", 1)[-1],
                "title": self._video_title(url),
                "webpage_url": url,
                "uploader": "Test Channel - Topic",
                "channel": "Test Channel",
                "channel_id": "UCtest123",
                "upload_date": "20240115",
                "duration": 195.5,
                "playlist_title": "Watch Later",
            }
            fp = self._simulate_one(
                url,
                info,
                ext,
                home,
                progress_hooks,
                pp_hooks,
                post_hooks,
                duration=0.6 if "slow" in url else 0.01,
            )
            return {**info, "filepath": str(fp), "ext": ext}
        finally:
            with FakeYoutubeDL.counter_lock:
                FakeYoutubeDL.active_count -= 1

    def _simulate_one(self, url, info, ext, home, progress_hooks, pp_hooks, post_hooks, duration):
        def call_hooks(hooks, payload):
            for h in hooks:
                try:
                    h(payload)
                except Exception as exc:
                    # yt-dlp wraps exceptions from hooks in DownloadError.
                    raise yt_dlp.utils.DownloadError(str(exc)) from exc

        title = info["title"]
        safe_title = title.replace("/", "_").replace("\\", "_")
        vid_id = info.get("id") or "fakeid"
        outtmpl = self.opts.get("outtmpl", "%(title)s.%(ext)s")
        filename = (
            outtmpl.replace("%(title)s", safe_title)
            .replace("%(id)s", vid_id)
            .replace("%(ext)s", ext)
        )

        steps = 10
        for step in range(1, steps + 1):
            time.sleep(duration / steps)
            info = {**info, "ext": "webm"}
            call_hooks(
                progress_hooks,
                {
                    "status": "downloading",
                    "downloaded_bytes": step * 10,
                    "total_bytes": 100,
                    "speed": 2_000_000.0,
                    "eta": 1,
                    "info_dict": info,
                },
            )

        call_hooks(progress_hooks, {"status": "finished", "info_dict": {**info, "ext": "webm"}})
        call_hooks(pp_hooks, {"status": "started", "postprocessor": "FFmpegExtractAudio", "info_dict": info})

        fp = home / filename
        fp.write_bytes(b"fake-mp3-data")
        call_hooks(pp_hooks, {"status": "finished", "postprocessor": "FFmpegExtractAudio", "info_dict": {**info, "filepath": str(fp)}})
        call_hooks(post_hooks, str(fp))
        return fp


class FailOnceYoutubeDL(FakeYoutubeDL):
    attempts = 0

    def extract_info(self, url: str, download=True):
        if "retryonce" in url and self.__class__.attempts == 0:
            self.__class__.attempts += 1
            raise yt_dlp.utils.DownloadError("Temporary YouTube error")
        return super().extract_info(url, download=download)


@pytest.fixture(autouse=True)
def reset_fake_state():
    FakeYoutubeDL.active_count = 0
    FakeYoutubeDL.peak_active = 0
    FakeYoutubeDL.opts_log.clear()
    FailOnceYoutubeDL.attempts = 0
    yield


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(music_dir=tmp_path / "music", max_workers=2)


def test_default_max_concurrent_downloads_is_one(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path))
    monkeypatch.delenv("MAX_CONCURRENT_DOWNLOADS", raising=False)

    assert Settings.from_env().max_workers == 1


@pytest.fixture
def manager(settings) -> DownloadManager:
    return DownloadManager(settings, ydl_factory=FakeYoutubeDL)


@pytest.fixture
def client(manager, settings):
    app = create_app(settings=settings, manager=manager, background_scan=False)
    app.testing = True
    return app.test_client()


def wait_for_job(client, job_id: str, timeout: float = 6.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get("/api/jobs").get_json()
        for job in data["jobs"]:
            if job["id"] == job_id and job["status"] in ("completed", "error", "cancelled"):
                return job
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


# ------------------------------------------------------------- URL validation


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=abc",
        "https://www.youtube.com/shorts/abc123",
        "https://m.youtube.com/watch?v=abc",
        "http://www.youtube.com/watch?v=abc&list=PL123",
        "https://www.youtube-nocookie.com/embed/abc",
        "  https://www.youtube.com/watch?v=spaces  ",
    ],
)
def test_validate_accepts_youtube_urls(url):
    assert validate_youtube_url(url).startswith(("http://", "https://"))


@pytest.mark.parametrize(
    "url",
    [
        "https://vimeo.com/12345",
        "https://notyoutube.com/watch?v=1",
        "https://youtube.com.evil.com/watch?v=1",
        "https://evilyoutu.be/abc",
        "file:///etc/passwd",
        "ftp://youtube.com/video.mp3",
        "javascript:alert(1)",
        "not a url",
        "https://user:pass@youtube.com/watch?v=1",
        "",
    ],
)
def test_validate_rejects_non_youtube_urls(url):
    with pytest.raises(ValueError):
        validate_youtube_url(url)


def test_is_allowed_host_boundaries():
    assert is_allowed_youtube_host("www.youtube.com")
    assert is_allowed_youtube_host("YOUTUBE.COM")
    assert is_allowed_youtube_host("music.youtube.com.")
    assert not is_allowed_youtube_host("myyoutube.com")
    assert not is_allowed_youtube_host("youtube.com.attacker.net")
    assert not is_allowed_youtube_host(None)


def test_parse_urls_dedupes_and_rejects_bad_lines():
    urls = parse_urls(
        "https://youtu.be/a\nhttps://youtu.be/a\n  https://youtu.be/b  https://www.youtube.com/watch?v=c\n"
    )
    assert urls == ["https://youtu.be/a", "https://youtu.be/b", "https://www.youtube.com/watch?v=c"]

    with pytest.raises(ValueError, match="Invalid YouTube URL"):
        parse_urls("https://youtu.be/good\nhttps://vimeo.com/bad")

    with pytest.raises(ValueError, match="at least one"):
        parse_urls("   \n ")


# ------------------------------------------------------------------ API tests


def test_index_and_config(client, settings):
    r = client.get("/")
    assert r.status_code == 200
    assert b"BragiSrv" in r.data
    # Asset cache-busting query params ensure HTML & JS never get out of sync in browser cache.
    assert b"/static/app.js?v=" in r.data
    assert b"/static/style.css?v=" in r.data
    assert b'id="metadata-modal"' in r.data
    assert b'id="library-status-filter"' in r.data
    # Add from YouTube and Download queue are affixed inside one shared card, before Enrich metadata.
    aff_start = r.data.index(b'id="add-and-queue-card"')
    aff_end = r.data.index(b'id="enrich-btn"', aff_start)
    aff_block = r.data[aff_start:aff_end]
    assert b'id="download-form"' in aff_block and b'id="jobs-list"' in aff_block
    assert b'value="matched"' in r.data and b'value="unmatched"' in r.data and b'value="ignored"' in r.data
    # Template auto-reload prevents stale cached HTML on a running server.
    assert client.application.config["TEMPLATES_AUTO_RELOAD"] is True

    cfg = client.get("/api/config").get_json()
    assert cfg["music_dir"] == str(settings.music_dir)
    assert cfg["music_dir_writable"] is True
    assert cfg["defaults"]["format"] == "mp3"
    assert cfg["defaults"]["quality"] == "320"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"urls": ""},
        {"urls": "https://vimeo.com/123"},
        {"urls": 12345},
        {"urls": "https://youtu.be/abc", "format": "mp3; rm -rf /"},
        {"urls": "https://youtu.be/abc", "quality": "999999"},
    ],
)
def test_api_rejects_invalid_submissions(client, payload):
    r = client.post("/api/download", json=payload)
    assert r.status_code == 400
    assert client.get("/api/jobs").get_json()["jobs"] == []


def test_single_download_completes(client, settings):
    r = client.post(
        "/api/download",
        json={"urls": "https://www.youtube.com/watch?v=abc123", "format": "mp3", "quality": "192"},
    )
    assert r.status_code == 201
    job_id = r.get_json()["jobs"][0]["id"]

    done = wait_for_job(client, job_id)
    assert done["status"] == "completed"
    assert done["progress"] == 100.0
    assert done["title"] == "Song_abc123"
    assert done["files"] == ["trk_abc123.mp3"]
    assert (settings.music_dir / "trk_abc123.mp3").read_bytes() == b"fake-mp3-data"

    opts = FakeYoutubeDL.opts_log[-1]
    assert opts["outtmpl"] == "trk_%(id)s.%(ext)s"
    assert opts["overwrites"] is False
    assert opts["noplaylist"] is True
    assert opts["windowsfilenames"] is True
    extract_pp = [p for p in opts["postprocessors"] if p["key"] == "FFmpegExtractAudio"][0]
    assert extract_pp["preferredcodec"] == "mp3"
    assert extract_pp["preferredquality"] == "192"
    assert any(p["key"] == "EmbedThumbnail" for p in opts["postprocessors"])


def test_multiple_urls_and_options(client, settings):
    r = client.post(
        "/api/download",
        json={
            "urls": "https://youtu.be/one\nhttps://youtu.be/two\n",
            "format": "m4a",
            "quality": "256",
            "include_id": True,
        },
    )
    assert r.status_code == 201
    jobs = r.get_json()["jobs"]
    assert len(jobs) == 2

    all_files = set()
    for j in jobs:
        done = wait_for_job(client, j["id"])
        assert done["status"] == "completed"
        assert done["format"] == "m4a"
        all_files.update(done["files"])

    # Filenames always use trk_<youtube_id> regardless of legacy include_id flag.
    assert all_files == {"trk_one.m4a", "trk_two.m4a"}

    assert FakeYoutubeDL.opts_log[0]["noplaylist"] is True
    extract_pp = [p for p in FakeYoutubeDL.opts_log[0]["postprocessors"] if p["key"] == "FFmpegExtractAudio"][0]
    assert extract_pp["preferredcodec"] == "m4a"
    assert extract_pp["preferredquality"] == "256"


def test_playlist_download(client, settings):
    r = client.post(
        "/api/download",
        json={
            "urls": "https://www.youtube.com/playlist?list=PLtest",
            "playlist": True,
        },
    )
    assert r.status_code == 201
    job_id = r.get_json()["jobs"][0]["id"]
    done = wait_for_job(client, job_id)
    assert done["status"] == "completed"
    assert done["title"] == "Test Mix"
    assert len(done["files"]) == 3
    assert FakeYoutubeDL.opts_log[-1]["noplaylist"] is False
    for rel in done["files"]:
        assert (settings.music_dir / rel).exists()


def test_failed_download_reports_error(client):
    r = client.post("/api/download", json={"url": "https://www.youtube.com/watch?v=fail1"})
    job_id = r.get_json()["jobs"][0]["id"]
    done = wait_for_job(client, job_id)
    assert done["status"] == "error"
    assert "Video unavailable" in done["error"]


def test_retry_failed_download(client, manager):
    manager._ydl_factory = FailOnceYoutubeDL
    r = client.post("/api/download", json={"url": "https://youtu.be/retryonce"})
    job_id = r.get_json()["jobs"][0]["id"]
    failed = wait_for_job(client, job_id)
    assert failed["status"] == "error"
    assert failed["error"] == "Temporary YouTube error"

    retry = client.post(f"/api/jobs/{job_id}/retry")
    assert retry.status_code == 202
    assert retry.get_json()["job"]["id"] == job_id
    assert retry.get_json()["job"]["status"] == "queued"

    done = wait_for_job(client, job_id)
    assert done["status"] == "completed"
    assert done["files"] == ["trk_retryonce.mp3"]
    assert client.post(f"/api/jobs/{job_id}/retry").status_code == 404


def test_cancel_running_job(client):
    r = client.post("/api/download", json={"url": "https://youtu.be/slowvideo1"})
    job_id = r.get_json()["jobs"][0]["id"]

    deadline = time.time() + 3
    while time.time() < deadline:
        jobs = client.get("/api/jobs").get_json()["jobs"]
        if jobs[0]["status"] == "downloading" and jobs[0]["progress"] > 0:
            break
        time.sleep(0.02)

    r = client.post(f"/api/jobs/{job_id}/cancel")
    assert r.status_code == 200

    done = wait_for_job(client, job_id)
    assert done["status"] == "cancelled"
    assert done["error"] is None

    # Cancelling an already finished job returns 404.
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 404


def test_cancel_queued_job_never_runs(tmp_path):
    settings = Settings(music_dir=tmp_path / "music", max_workers=1)
    manager = DownloadManager(settings, ydl_factory=FakeYoutubeDL)
    app = create_app(settings=settings, manager=manager, background_scan=False)
    app.testing = True
    client = app.test_client()

    r1 = client.post("/api/download", json={"url": "https://youtu.be/slow_first"})
    first_id = r1.get_json()["jobs"][0]["id"]
    r2 = client.post("/api/download", json={"url": "https://youtu.be/second"})
    second_id = r2.get_json()["jobs"][0]["id"]

    # Give worker time to pick up the first job.
    time.sleep(0.05)
    r = client.post(f"/api/jobs/{second_id}/cancel")
    assert r.status_code == 200

    first_done = wait_for_job(client, first_id)
    assert first_done["status"] == "completed"
    second_done = wait_for_job(client, second_id)
    assert second_done["status"] == "cancelled"
    assert not (settings.music_dir / "trk_second.mp3").exists()


def test_concurrency_respects_max_workers(tmp_path):
    settings = Settings(music_dir=tmp_path / "music", max_workers=2)
    manager = DownloadManager(settings, ydl_factory=FakeYoutubeDL)
    app = create_app(settings=settings, manager=manager, background_scan=False)
    app.testing = True
    client = app.test_client()

    urls = "\n".join(f"https://youtu.be/slow_{i}" for i in range(5))
    r = client.post("/api/download", json={"url": urls})
    assert r.status_code == 201
    jobs = r.get_json()["jobs"]
    for j in jobs:
        assert wait_for_job(client, j["id"], timeout=15)["status"] == "completed"

    assert FakeYoutubeDL.peak_active == 2


def test_clear_finished_only_removes_successful_jobs_and_keeps_active(tmp_path):
    settings = Settings(music_dir=tmp_path / "music", max_workers=2)
    manager = DownloadManager(settings, ydl_factory=FakeYoutubeDL)
    app = create_app(settings=settings, manager=manager, background_scan=False)
    app.testing = True
    client = app.test_client()

    r1 = client.post("/api/download", json={"url": "https://youtu.be/slow_keep"})
    keep_id = r1.get_json()["jobs"][0]["id"]
    r2 = client.post("/api/download", json={"url": "https://youtu.be/done_remove"})
    success_id = r2.get_json()["jobs"][0]["id"]
    assert wait_for_job(client, success_id)["status"] == "completed"

    resp = client.post("/api/jobs/clear")
    assert resp.status_code == 200
    assert resp.get_json()["removed"] == 1

    jobs = client.get("/api/jobs").get_json()["jobs"]
    ids = [j["id"] for j in jobs]
    assert keep_id in ids
    assert success_id not in ids


def test_clear_errors_only_removes_failed_jobs(client):
    success_response = client.post("/api/download", json={"url": "https://youtu.be/clear_success"})
    error_response = client.post("/api/download", json={"url": "https://youtu.be/fail_clear"})
    cancelled_response = client.post("/api/download", json={"url": "https://youtu.be/slow_clear"})
    success_id = success_response.get_json()["jobs"][0]["id"]
    error_id = error_response.get_json()["jobs"][0]["id"]
    cancelled_id = cancelled_response.get_json()["jobs"][0]["id"]

    assert wait_for_job(client, success_id)["status"] == "completed"
    assert wait_for_job(client, error_id)["status"] == "error"
    assert client.post(f"/api/jobs/{cancelled_id}/cancel").status_code == 200
    assert wait_for_job(client, cancelled_id)["status"] == "cancelled"

    clear_success = client.post("/api/jobs/clear")
    assert clear_success.get_json()["removed"] == 1
    remaining = {job["id"]: job["status"] for job in client.get("/api/jobs").get_json()["jobs"]}
    assert success_id not in remaining
    assert remaining[error_id] == "error"
    assert remaining[cancelled_id] == "cancelled"

    clear_errors = client.post("/api/jobs/clear-errors")
    assert clear_errors.get_json()["removed"] == 1
    remaining_ids = {job["id"] for job in client.get("/api/jobs").get_json()["jobs"]}
    assert error_id not in remaining_ids
    assert remaining_ids == {cancelled_id}


# ------------------------------------------------------------- Library/media


def test_library_listing_filters_and_sorts(client, settings):
    music_dir = settings.music_dir
    (music_dir / "b.mp3").write_bytes(b"bb")
    (music_dir / "a.MP3").write_bytes(b"aaaa")
    (music_dir / "ignore.txt").write_text("nope")
    (music_dir / "partial.mp3.part").write_bytes(b"partial")
    (music_dir / ".hidden.mp3").write_bytes(b"hidden")

    (music_dir / "Album").mkdir()
    (music_dir / "Album" / "c.flac").write_bytes(b"ccccc")

    (music_dir / "@eaDir").mkdir()
    (music_dir / "@eaDir" / "thumb.mp3").write_bytes(b"thumb")

    (music_dir / ".cache").mkdir()
    (music_dir / ".cache" / "cache.mp3").write_bytes(b"cache")

    now = time.time()
    os.utime(music_dir / "a.MP3", (now - 100, now - 100))
    os.utime(music_dir / "Album" / "c.flac", (now - 50, now - 50))
    os.utime(music_dir / "b.mp3", (now + 10, now + 10))

    data = client.get("/api/library").get_json()
    paths = [f["path"] for f in data["files"]]
    assert paths[0] == "b.mp3"
    assert "a.MP3" in paths
    assert "Album/c.flac" in paths
    assert len(paths) == 3
    assert data["count"] == 3
    assert data["total_size"] == 2 + 4 + 5
    # Every entry always includes boolean status fields (even files not indexed in sidecar store).
    for f in data["files"]:
        assert f["matched"] is False and f["enrich_ignored"] is False


def test_media_serving_and_traversal_protection(client, settings):
    music_dir = settings.music_dir
    (music_dir / "track.mp3").write_bytes(b"audio-bytes")
    (music_dir / "Sub folder").mkdir()
    (music_dir / "Sub folder" / "søng.mp3").write_bytes(b"unicode-audio")

    secret = settings.music_dir.parent / "secret.txt"
    secret.write_text("top secret")

    r = client.get("/media/track.mp3")
    assert r.status_code == 200
    assert r.data == b"audio-bytes"

    r = client.get("/media/" + "Sub%20folder/s%C3%B8ng.mp3")
    assert r.status_code == 200
    assert r.data == b"unicode-audio"

    assert client.get("/media/..%2fsecret.txt").status_code == 404
    assert client.get("/media/..\\secret.txt").status_code == 404
    assert client.get("/media/nonexistent.mp3").status_code == 404
