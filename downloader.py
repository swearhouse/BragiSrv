"""Background download queue and yt-dlp integration for BragiSrv."""

from __future__ import annotations

import os
import queue
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yt_dlp

# Only YouTube domains are accepted by the web form.
ALLOWED_YOUTUBE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
)

SUPPORTED_FORMATS = ("mp3", "m4a", "best")
SUPPORTED_QUALITIES = ("320", "256", "192", "128")

AUDIO_EXTENSIONS = {
    ".mp3",
    ".m4a",
    ".mp4",
    ".aac",
    ".opus",
    ".ogg",
    ".oga",
    ".flac",
    ".wav",
    ".webm",
}

# Directories commonly present on NAS/NFS shares that should be hidden from the library.
IGNORED_DIR_NAMES = {"@eadir", "#recycle", ".tmp", "tmp", "lost+found", ".bragisrv"}

ACTIVE_STATUSES = {"queued", "downloading", "processing"}
TERMINAL_STATUSES = {"completed", "error", "cancelled"}

MAX_URLS_PER_SUBMISSION = 100
MAX_HISTORY_JOBS = 500

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_message(text: str) -> str:
    """Strip ANSI color codes and yt-dlp's ERROR: prefix from a log message."""
    cleaned = ANSI_ESCAPE_RE.sub("", str(text or "")).strip()
    if cleaned.startswith("ERROR:"):
        cleaned = cleaned[len("ERROR:") :].strip()
    return cleaned


def is_allowed_youtube_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in ALLOWED_YOUTUBE_DOMAINS)


def validate_youtube_url(raw_url: str) -> str:
    """Validate and normalize a single YouTube URL. Raises ValueError if invalid."""
    url = (raw_url or "").strip()
    if url.startswith("<") and url.endswith(">"):
        url = url[1:-1].strip()

    if not url:
        raise ValueError("Empty URL.")
    if len(url) > 2048:
        raise ValueError(f"URL is too long: {url[:60]}...")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Only http/https URLs are allowed: {url}")
    if parsed.username or parsed.password:
        raise ValueError(f"URLs with embedded credentials are not allowed: {url}")
    if not is_allowed_youtube_host(parsed.hostname):
        raise ValueError(f"Not a YouTube URL (only youtube.com / youtu.be links): {url}")
    return url


def parse_urls(raw: str | list[str]) -> list[str]:
    """Split user input into validated, de-duplicated YouTube URLs."""
    if isinstance(raw, list):
        candidates: list[str] = []
        for item in raw:
            candidates.extend(re.split(r"\s+", str(item).strip()))
    else:
        candidates = re.split(r"\s+", (raw or "").strip())

    urls: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()

    for candidate in candidates:
        if not candidate:
            continue
        try:
            normalized = validate_youtube_url(candidate)
        except ValueError:
            invalid.append(candidate)
            continue
        if normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)

    if invalid:
        preview = ", ".join(invalid[:3])
        extra = f" (+{len(invalid) - 3} more)" if len(invalid) > 3 else ""
        raise ValueError(f"Invalid YouTube URL(s): {preview}{extra}")

    if not urls:
        raise ValueError("Enter at least one YouTube link.")

    if len(urls) > MAX_URLS_PER_SUBMISSION:
        raise ValueError(f"Too many URLs at once (maximum {MAX_URLS_PER_SUBMISSION}).")

    return urls


def format_supports_quality(audio_format: str) -> bool:
    return audio_format in ("mp3", "m4a")


@dataclass
class Settings:
    music_dir: Path
    max_workers: int = 2
    default_format: str = "mp3"
    default_quality: str = "320"
    cookiefile: str | None = None
    proxy: str | None = None
    ffmpeg_location: str | None = None
    player_client: str | None = None
    write_sidecars: bool = True
    sync_id3: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        base_dir = Path(__file__).resolve().parent
        music_dir = Path(os.environ.get("MUSIC_DIR", str(base_dir / "music"))).expanduser().resolve()

        default_format = os.environ.get("AUDIO_FORMAT", "mp3").strip().lower()
        if default_format not in SUPPORTED_FORMATS:
            default_format = "mp3"

        default_quality = os.environ.get("AUDIO_QUALITY", "320").strip()
        if default_quality not in SUPPORTED_QUALITIES:
            default_quality = "320"

        try:
            max_workers = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))
        except ValueError:
            max_workers = 2
        max_workers = max(1, min(max_workers, 8))

        return cls(
            music_dir=music_dir,
            max_workers=max_workers,
            default_format=default_format,
            default_quality=default_quality,
            cookiefile=os.environ.get("YTDLP_COOKIES_FILE") or None,
            proxy=os.environ.get("YTDLP_PROXY") or None,
            ffmpeg_location=os.environ.get("FFMPEG_LOCATION") or None,
            player_client=os.environ.get("YTDLP_PLAYER_CLIENT") or None,
            write_sidecars=os.environ.get("WRITE_SIDECARS", "1").strip().lower() not in ("0", "false", "no", "off"),
            sync_id3=os.environ.get("SYNC_ID3", "1").strip().lower() not in ("0", "false", "no", "off"),
        )

    def resolved_ffmpeg_location(self) -> str | None:
        if self.ffmpeg_location:
            return self.ffmpeg_location
        local_bin = Path(__file__).resolve().parent / "tools" / "ffmpeg" / "bin"
        exe = local_bin / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if exe.exists():
            return str(local_bin)
        return None

    def ffmpeg_available(self) -> bool:
        resolved = self.resolved_ffmpeg_location()
        if resolved:
            p = Path(resolved)
            return p.exists() or shutil.which(str(p)) is not None
        return shutil.which("ffmpeg") is not None

    def music_dir_writable(self) -> bool:
        """Actually test creating a file so NFS root_squash / permissions issues are caught."""
        try:
            self.music_dir.mkdir(parents=True, exist_ok=True)
            probe = self.music_dir / f".bragi_write_test_{uuid.uuid4().hex}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return True
        except OSError:
            return False


class JobCancelled(Exception):
    """Raised inside yt-dlp hooks to abort a cancelled download promptly."""


@dataclass
class Job:
    id: str
    url: str
    audio_format: str
    quality: str
    playlist: bool
    status: str = "queued"
    title: str | None = None
    progress: float = 0.0
    speed: float | None = None
    eta: int | None = None
    files: list[str] = field(default_factory=list)
    error: str | None = None
    kind: str = "download"  # "download" or "replace"
    replace_song_id: str | None = None
    old_bitrate: int | None = None
    new_bitrate: int | None = None
    warnings: list[str] = field(default_factory=list)
    errors_log: list[str] = field(default_factory=list)
    playlist_index: int | None = None
    playlist_count: int | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)

    def add_warning(self, message: str) -> None:
        msg = clean_message(message)
        if msg and msg not in self.warnings and len(self.warnings) < 30:
            self.warnings.append(msg)

    def add_error_log(self, message: str) -> None:
        msg = clean_message(message)
        if msg and msg not in self.errors_log and len(self.errors_log) < 30:
            self.errors_log.append(msg)

    def add_file(self, rel_path: str) -> None:
        if rel_path not in self.files:
            self.files.append(rel_path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "format": self.audio_format,
            "quality": self.quality,
            "playlist": self.playlist,
            "status": self.status,
            "title": self.title,
            "progress": round(self.progress, 1),
            "speed": self.speed,
            "eta": self.eta,
            "files": list(self.files),
            "error": self.error,
            "kind": self.kind,
            "replace_song_id": self.replace_song_id,
            "old_bitrate": self.old_bitrate,
            "new_bitrate": self.new_bitrate,
            "warnings": self.warnings[-5:],
            "playlist_index": self.playlist_index,
            "playlist_count": self.playlist_count,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class YtDlpLogger:
    """Routes yt-dlp warnings/errors into a specific job instead of stdout."""

    def __init__(self, job: Job, lock: threading.RLock) -> None:
        self._job = job
        self._lock = lock

    def debug(self, msg: str) -> None:
        # Progress percentages come through debug when quiet=True; ignore them here.
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        with self._lock:
            self._job.add_warning(msg)

    def error(self, msg: str) -> None:
        with self._lock:
            self._job.add_error_log(msg)


class DownloadManager:
    """Manages an in-memory FIFO queue processed by a small thread pool."""

    def __init__(
        self,
        settings: Settings,
        ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
        start_workers: bool = True,
        library_store: Any = None,
    ) -> None:
        self.settings = settings
        self.music_dir = settings.music_dir
        self.library_store = library_store
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self._ydl_factory = ydl_factory or yt_dlp.YoutubeDL

        self._jobs: dict[str, Job] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._workers: list[threading.Thread] = []

        if start_workers:
            for i in range(settings.max_workers):
                t = threading.Thread(target=self._worker_loop, name=f"bragi-worker-{i + 1}", daemon=True)
                t.start()
                self._workers.append(t)

    # ------------------------------------------------------------------ API

    def submit(
        self,
        raw_urls: str | list[str],
        audio_format: str | None = None,
        quality: str | None = None,
        playlist: bool = False,
        include_id: bool | None = None,  # kept for backward compatibility; filenames are always trk_<id>
    ) -> list[dict[str, Any]]:
        urls = parse_urls(raw_urls)

        fmt = (audio_format or self.settings.default_format).strip().lower()
        if fmt not in SUPPORTED_FORMATS:
            raise ValueError(f"Unsupported format '{fmt}'. Choose from: {', '.join(SUPPORTED_FORMATS)}")

        q = str(quality or self.settings.default_quality).strip()
        if q not in SUPPORTED_QUALITIES:
            raise ValueError(f"Unsupported quality '{q}'. Choose from: {', '.join(SUPPORTED_QUALITIES)}")

        new_jobs: list[Job] = []
        with self._lock:
            self._prune_history_locked()
            for url in urls:
                job = Job(
                    id=uuid.uuid4().hex[:12],
                    url=url,
                    audio_format=fmt,
                    quality=q,
                    playlist=bool(playlist),
                )
                self._jobs[job.id] = job
                new_jobs.append(job)

        for job in new_jobs:
            self._queue.put(job.id)

        with self._lock:
            return [job.to_dict() for job in new_jobs]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job is not None else None

    def submit_replacement(
        self,
        song_id: str,
        url: str,
        audio_format: str = "mp3",
        quality: str = "320",
    ) -> dict[str, Any]:
        """Queue a background job that replaces an existing song's audio from a YouTube link.

        Downloads into an isolated staging folder first; the existing song file is
        only replaced once the download and post-processing succeed.
        """
        if self.library_store is None:
            raise ValueError("Library store is not available for replacements.")

        # Raises LibraryNotFoundError (mapped to 404 by Flask) if the song doesn't exist.
        song = self.library_store.get_song(song_id)
        clean_url = validate_youtube_url(url)

        fmt = str(audio_format or "mp3").strip().lower()
        if fmt not in SUPPORTED_FORMATS:
            raise ValueError(f"Unsupported format '{fmt}'. Choose from: {', '.join(SUPPORTED_FORMATS)}")
        q = str(quality or "320").strip()
        if q not in SUPPORTED_QUALITIES:
            raise ValueError(f"Unsupported quality '{q}'. Choose from: {', '.join(SUPPORTED_QUALITIES)}")

        with self._lock:
            for j in self._jobs.values():
                if (
                    j.kind == "replace"
                    and j.replace_song_id == song_id
                    and j.status in ACTIVE_STATUSES
                ):
                    raise ValueError("A replacement download is already in progress for this song.")

            job = Job(
                id=uuid.uuid4().hex[:12],
                url=clean_url,
                audio_format=fmt,
                quality=q,
                playlist=False,
                kind="replace",
                replace_song_id=song_id,
                title=song.get("title") or song.get("audio", {}).get("filename"),
                old_bitrate=song.get("audio", {}).get("bitrate"),
            )
            self._jobs[job.id] = job
            self._prune_history_locked()

        self._queue.put(job.id)
        return job.to_dict()

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            # Newest first for the UI.
            return [job.to_dict() for job in reversed(list(self._jobs.values()))]

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in ACTIVE_STATUSES:
                return False
            job.cancel_event.set()
            if job.status == "queued":
                job.status = "cancelled"
                job.finished_at = time.time()
            return True

    def retry(self, job_id: str) -> dict[str, Any] | None:
        """Requeue a failed job, keeping its ID and original download options."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "error":
                return None

            job.status = "queued"
            job.progress = 0.0
            job.speed = None
            job.eta = None
            job.files.clear()
            job.error = None
            job.warnings.clear()
            job.errors_log.clear()
            job.new_bitrate = None
            job.playlist_index = None
            job.playlist_count = None
            job.started_at = None
            job.finished_at = None
            job.cancel_event.clear()
            self._queue.put(job.id)
            return job.to_dict()

    def clear_finished(self) -> int:
        with self._lock:
            to_remove = [jid for jid, job in self._jobs.items() if job.status == "completed"]
            for jid in to_remove:
                del self._jobs[jid]
            return len(to_remove)

    def clear_errors(self) -> int:
        with self._lock:
            to_remove = [jid for jid, job in self._jobs.items() if job.status == "error"]
            for jid in to_remove:
                del self._jobs[jid]
            return len(to_remove)

    def list_library(self) -> list[dict[str, Any]]:
        """List audio files on the share (including subfolders), newest first."""
        return list_library(self.music_dir)

    # -------------------------------------------------------------- workers

    def _prune_history_locked(self) -> None:
        if len(self._jobs) <= MAX_HISTORY_JOBS:
            return
        removable = [
            jid
            for jid, job in self._jobs.items()
            if job.status in TERMINAL_STATUSES
        ]
        excess = len(self._jobs) - MAX_HISTORY_JOBS
        for jid in removable[: max(0, excess)]:
            del self._jobs[jid]

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is None or job.status in TERMINAL_STATUSES or job.cancel_event.is_set():
                        continue
                    job.status = "downloading"
                    job.started_at = time.time()
                self._run_job(job)
            except Exception:
                # Never let an unexpected bug kill a worker thread permanently.
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.status not in TERMINAL_STATUSES:
                        job.status = "error"
                        job.error = "Unexpected internal error while processing download."
                        job.finished_at = time.time()
            finally:
                self._queue.task_done()

    def _run_job(self, job: Job) -> None:
        if job.kind == "replace":
            self._run_replace_job(job)
            return

        infos_by_path: dict[str, dict[str, Any]] = {}
        opts = self._build_opts(job, infos_by_path)
        info = None
        try:
            with self._ydl_factory(opts) as ydl:
                info = ydl.extract_info(job.url, download=True)

            self._record_library_metadata(job, info, infos_by_path)

            with self._lock:
                if job.cancel_event.is_set():
                    job.status = "cancelled"
                else:
                    # Fallback for files that already existed and were skipped by yt-dlp.
                    for fp in self._filepaths_from_info(info):
                        rel = self._relative_to_music_dir(fp)
                        if rel:
                            job.add_file(rel)

                    if job.playlist and not job.files:
                        job.status = "error"
                        job.error = (
                            job.errors_log[-1]
                            if job.errors_log
                            else "No tracks could be downloaded from this link."
                        )
                    elif not job.playlist and job.error is None and info is None:
                        job.status = "error"
                        job.error = job.errors_log[-1] if job.errors_log else "Download failed."
                    else:
                        job.status = "completed"
                        job.progress = 100.0

                job.speed = None
                job.eta = None
                job.finished_at = time.time()

        except Exception as exc:
            self._record_library_metadata(job, info, infos_by_path)
            with self._lock:
                job.speed = None
                job.eta = None
                job.finished_at = time.time()
                if job.cancel_event.is_set() or isinstance(exc, JobCancelled):
                    job.status = "cancelled"
                    job.error = None
                else:
                    job.status = "error"
                    msg = clean_message(str(exc))
                    if job.files:
                        msg = f"{msg} (Downloaded {len(job.files)} file(s) before failing.)"
                    job.error = msg or (job.errors_log[-1] if job.errors_log else repr(exc))

    def _run_replace_job(self, job: Job) -> None:
        import shutil as _shutil

        staging_dir = (self.music_dir / ".bragisrv" / "replace_jobs" / job.id).resolve()
        infos_by_path: dict[str, dict[str, Any]] = {}
        staged_hook_files: list[str] = []
        info = None

        try:
            staging_dir.mkdir(parents=True, exist_ok=True)
            opts = self._build_opts(job, infos_by_path)
            opts["paths"] = {"home": str(staging_dir)}
            opts["outtmpl"] = "replacement.%(ext)s"
            opts["noplaylist"] = True
            opts["ignoreerrors"] = False
            opts["overwrites"] = True

            # Do not record staging paths into job.files as new share songs.
            def on_stage_hook(filepath: str) -> None:
                if job.cancel_event.is_set():
                    raise JobCancelled()
                if filepath:
                    staged_hook_files.append(str(filepath))

            opts["post_hooks"] = [on_stage_hook]

            with self._ydl_factory(opts) as ydl:
                info = ydl.extract_info(job.url, download=True)

            if job.cancel_event.is_set():
                raise JobCancelled()

            # Locate the finished staged audio file (inside staging_dir only).
            raw_candidates = list(staged_hook_files) + self._filepaths_from_info(info)
            raw_candidates.extend(str(p) for p in staging_dir.glob("replacement.*"))
            candidates: list[Path] = []
            for fp in raw_candidates:
                try:
                    p = Path(fp).resolve()
                    p.relative_to(staging_dir)
                except (OSError, ValueError):
                    continue
                if p.suffix.lower() in AUDIO_EXTENSIONS and p.is_file() and p.stat().st_size > 0:
                    if p not in candidates:
                        candidates.append(p)

            if not candidates:
                raise RuntimeError("Download finished but produced no playable audio file.")

            chosen: Path | None = None
            if job.audio_format in ("mp3", "m4a"):
                target_suffix = "." + job.audio_format
                ext_matches = [p for p in candidates if p.suffix.lower() == target_suffix]
                if ext_matches:
                    chosen = max(ext_matches, key=lambda p: p.stat().st_size)
            if chosen is None:
                chosen = max(candidates, key=lambda p: p.stat().st_size)

            with self._lock:
                job.status = "processing"

            yt_info = info if isinstance(info, dict) else None
            new_doc = self.library_store.replace_song_audio(job.replace_song_id, chosen, yt_info=yt_info)
            new_audio = (new_doc.get("audio") or {}) if isinstance(new_doc, dict) else {}

            with self._lock:
                job.new_bitrate = new_audio.get("bitrate")
                if new_doc.get("title"):
                    job.title = new_doc["title"]
                job.add_file(new_audio.get("path") or "")
                job.speed = None
                job.eta = None
                job.finished_at = time.time()
                if job.cancel_event.is_set():
                    job.status = "cancelled"
                else:
                    job.status = "completed"
                    job.progress = 100.0
        except Exception as exc:
            with self._lock:
                job.speed = None
                job.eta = None
                job.finished_at = time.time()
                if job.cancel_event.is_set() or isinstance(exc, JobCancelled):
                    job.status = "cancelled"
                    job.error = None
                else:
                    job.status = "error"
                    msg = clean_message(str(exc))
                    job.error = (msg or (job.errors_log[-1] if job.errors_log else repr(exc)))
                    if job.error and "original" not in job.error.lower():
                        job.error = f"{job.error} (Original audio file was not changed.)"
        finally:
            _shutil.rmtree(staging_dir, ignore_errors=True)

    def _record_library_metadata(
        self,
        job: Job,
        info: dict[str, Any] | None,
        infos_by_path: dict[str, dict[str, Any]],
    ) -> None:
        if self.library_store is None or not job.files:
            return

        files = list(job.files)
        entries: list[dict[str, Any]] = []

        def collect(d: Any) -> None:
            if isinstance(d, dict):
                entries.append(d)
                raw_entries = d.get("entries") or []
                try:
                    for e in raw_entries:
                        collect(e)
                except TypeError:
                    pass

        collect(info)
        used_ids: set[int] = set()
        recorded = False

        for rel in files:
            full_path = self.music_dir / Path(rel)
            yt_info = infos_by_path.get(os.path.normcase(os.path.abspath(str(full_path))))
            if yt_info is None and entries:
                cand = next((e for e in entries if id(e) not in used_ids), None)
                if cand is not None:
                    yt_info = cand
                    used_ids.add(id(cand))
            if yt_info is not None:
                used_ids.add(id(yt_info))
            try:
                self.library_store.record_download(str(full_path), yt_info)
                recorded = True
            except Exception as exc:
                job.add_warning(f"Metadata sidecar warning for {rel}: {exc}")

        if recorded:
            try:
                self.library_store.refresh_catalog()
            except Exception:
                pass

    def _build_opts(self, job: Job, infos_by_path: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        # Save as trk_<youtube_id>.<ext> (e.g. trk_zFv2tt8dNo0.mp3). Human-readable
        # title and artist live in embedded ID3 tags and the sidecar JSON.
        outtmpl = "trk_%(id)s.%(ext)s"
        logger = YtDlpLogger(job, self._lock)

        def on_progress(d: dict[str, Any]) -> None:
            if job.cancel_event.is_set():
                raise JobCancelled()
            status = d.get("status")
            info = d.get("info_dict") or {}

            with self._lock:
                if info.get("title"):
                    if job.playlist:
                        playlist_title = info.get("playlist_title")
                        job.title = f"{playlist_title}" if playlist_title else job.title
                        pidx = info.get("playlist_index")
                        pcount = info.get("playlist_count") or info.get("n_entries")
                        if pidx:
                            job.playlist_index = pidx
                        if pcount:
                            job.playlist_count = pcount
                    else:
                        job.title = info["title"]

                if status == "downloading":
                    job.status = "downloading"
                    total = d.get("total_bytes") or d.get("total_bytes_estimate")
                    downloaded = d.get("downloaded_bytes") or 0
                    pct = min(100.0, max(0.0, (downloaded / total) * 100.0)) if total else 0.0

                    if job.playlist and job.playlist_index and job.playlist_count:
                        overall = ((job.playlist_index - 1) + pct / 100.0) / job.playlist_count * 100.0
                        job.progress = max(job.progress, min(100.0, overall))
                    else:
                        job.progress = pct
                    job.speed = d.get("speed")
                    job.eta = d.get("eta")
                elif status == "finished":
                    job.status = "processing"
                    job.speed = None
                    job.eta = None
                    if job.playlist and job.playlist_index and job.playlist_count:
                        overall = job.playlist_index / job.playlist_count * 100.0
                        job.progress = max(job.progress, min(100.0, overall))
                    elif not job.playlist:
                        job.progress = 100.0

        def on_postprocessor(d: dict[str, Any]) -> None:
            if job.cancel_event.is_set():
                raise JobCancelled()
            info = d.get("info_dict") or {}
            if infos_by_path is not None and d.get("status") == "finished" and isinstance(info.get("filepath"), str):
                infos_by_path[os.path.normcase(os.path.abspath(info["filepath"]))] = dict(info)
            with self._lock:
                if info.get("title") and not job.title:
                    job.title = info["title"]
                if d.get("status") in ("started", "processing"):
                    if job.status == "downloading":
                        job.status = "processing"
                        job.speed = None
                        job.eta = None

        def on_post_hook(filepath: str) -> None:
            if job.cancel_event.is_set():
                raise JobCancelled()
            rel = self._relative_to_music_dir(filepath)
            if rel:
                with self._lock:
                    job.add_file(rel)

        postprocessors: list[dict[str, Any]] = []
        if job.audio_format != "best":
            postprocessors.append(
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": job.audio_format,
                    "preferredquality": job.quality,
                }
            )

        postprocessors.extend(
            [
                {"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": False},
                {"key": "EmbedThumbnail"},
            ]
        )

        opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "paths": {"home": str(self.music_dir)},
            "outtmpl": outtmpl,
            "windowsfilenames": True,
            "overwrites": False,
            "noplaylist": not job.playlist,
            "ignoreerrors": bool(job.playlist),
            "quiet": True,
            "no_warnings": False,
            "logger": logger,
            "progress_hooks": [on_progress],
            "postprocessor_hooks": [on_postprocessor],
            "post_hooks": [on_post_hook],
            "postprocessors": postprocessors,
            "retries": 5,
            "fragment_retries": 5,
            "extractor_retries": 3,
            "socket_timeout": 30,
        }

        if job.audio_format != "best":
            opts["final_ext"] = job.audio_format

        if self.settings.cookiefile:
            opts["cookiefile"] = self.settings.cookiefile
        if self.settings.proxy:
            opts["proxy"] = self.settings.proxy
        ffmpeg_loc = self.settings.resolved_ffmpeg_location()
        if ffmpeg_loc:
            opts["ffmpeg_location"] = ffmpeg_loc
        if self.settings.player_client:
            opts["extractor_args"] = {"youtube": {"player_client": [self.settings.player_client]}}

        # YouTube JS challenges require a supported JS runtime (yt-dlp >= 2026).
        # Auto-detect installed runtimes (Deno >= 2.3, Node >= 22, Bun >= 1.2.11) and
        # enable remote EJS solver download for runtimes like Node (fresh dict/set per job).
        js_runtimes = self._detect_js_runtimes()
        opts["js_runtimes"] = js_runtimes
        remote_components_raw = os.environ.get("YTDLP_REMOTE_COMPONENTS", "ejs:github")
        opts["remote_components"] = {c.strip() for c in remote_components_raw.split(",") if c.strip()}

        return opts

    @staticmethod
    def _detect_js_runtimes() -> dict[str, dict[str, Any]]:
        env_val = os.environ.get("YTDLP_JS_RUNTIMES", "").strip().lower()
        if env_val in ("none", "off", "disabled"):
            return {}
        if env_val:
            names = [n.strip() for n in env_val.split(",") if n.strip()]
        else:
            # Preferred order: deno (bundled solver), node, bun.
            names = ["deno", "node", "bun"]
        runtimes: dict[str, dict[str, Any]] = {}
        for name in names:
            exe = "qjs" if name == "quickjs" else name
            path = shutil.which(exe)
            if path:
                runtimes[name] = {}
        return runtimes

    def _relative_to_music_dir(self, filepath: str) -> str | None:
        if not filepath:
            return None
        base = os.path.abspath(str(self.music_dir))
        full = os.path.abspath(str(filepath))
        rel = os.path.relpath(full, base)
        if rel == "." or rel.startswith("..") or os.path.isabs(rel):
            return None
        return Path(rel).as_posix()

    @staticmethod
    def _filepaths_from_info(info: Any) -> list[str]:
        found: list[str] = []
        if not isinstance(info, dict):
            return found

        fp = info.get("filepath")
        if isinstance(fp, str):
            found.append(fp)

        req_dl = info.get("requested_downloads")
        if isinstance(req_dl, list):
            for item in req_dl:
                if isinstance(item, dict) and isinstance(item.get("filepath"), str):
                    found.append(item["filepath"])

        entries = info.get("entries")
        if entries is not None:
            try:
                for entry in entries:
                    found.extend(DownloadManager._filepaths_from_info(entry))
            except TypeError:
                pass

        return found


def list_library(music_dir: Path) -> list[dict[str, Any]]:
    """Recursively list audio files, skipping hidden/NAS metadata directories."""
    root = Path(music_dir)
    results: list[dict[str, Any]] = []
    if not root.exists():
        return results

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d.lower() not in IGNORED_DIR_NAMES
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTENSIONS:
                continue
            full_path = Path(dirpath) / name
            try:
                st = full_path.stat()
            except OSError:
                continue
            rel = full_path.relative_to(root).as_posix()
            results.append(
                {
                    "name": name,
                    "path": rel,
                    "ext": ext.lstrip("."),
                    "size": st.st_size,
                    "modified": st.st_mtime,
                }
            )

    results.sort(key=lambda item: item["modified"], reverse=True)
    return results
