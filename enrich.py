"""Online metadata enrichment via Deezer, MusicBrainz, and Discogs.

Combines metadata sources:
- Deezer public API (https://api.deezer.com): ISRC, album link, track/disc numbers, album genres (fallback),
  release date, BPM, cover art (1000x1000), artist IDs.
- MusicBrainz WS2 (https://musicbrainz.org/ws/2): canonical recording metadata,
  MusicBrainz IDs, genres, release info (strict ~1 request/sec rate limit).
- Discogs database API: release metadata and styles (requires a personal access token).

Results are written through LibraryStore so sidecars, ID3 tags, embedded cover art,
and bragi-catalog.json stay in sync.
"""

from __future__ import annotations

import difflib
from concurrent.futures import ThreadPoolExecutor
import json
import os
import queue
import re
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from library import LibraryNotFoundError, LibraryStore
from title_parser import build_hypotheses
from metadata import (
    normalize_upload_date,
    read_json_safe,
    utc_now_iso,
    write_atomic_json,
    year_from_date,
)

DEEZER_BASE = "https://api.deezer.com"
MUSICBRAINZ_BASE = "https://musicbrainz.org/ws/2"
DISCOGS_BASE = "https://api.discogs.com"
DEFAULT_MB_USER_AGENT = "BragiSrv/1.0 (https://bragisrv.local; contact@bragisrv.local)"
SUPPORTED_ENRICH_SOURCES = ("deezer", "musicbrainz", "discogs")
DEFAULT_ENRICH_SOURCES = ("deezer", "musicbrainz")


def _dz_genre_names(obj: Any) -> list[str]:
    """Extract clean genre names from a Deezer album/track object (genres.data)."""
    if not isinstance(obj, dict):
        return []
    genres_obj = obj.get("genres")
    if not isinstance(genres_obj, dict):
        return []
    data = genres_obj.get("data")
    if not isinstance(data, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for g in data:
        if isinstance(g, dict) and g.get("name"):
            name = str(g["name"]).strip()
            if name and name.lower() not in ("unknown", "unknown genre") and name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
    return out[:5]


_MB_NON_GENRE_TAGS = {
    "seen live", "favorites", "favourites", "favorite", "favourite", "my music",
    "owned", "music", "songs", "tracks", "good", "great", "awesome", "love",
    "albums i own", "to listen", "wishlist", "best of",
}


def _mb_search_genres(rec: dict[str, Any]) -> list[str]:
    """Extract genres (or genre-like folksonomy tags) embedded on a MusicBrainz search result."""
    if not isinstance(rec, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    raw_genres = [g for g in (rec.get("genres") or []) if isinstance(g, dict) and g.get("name")]
    if raw_genres:
        raw_genres.sort(key=lambda g: (-int(g.get("count") or 0), str(g["name"]).lower()))
        for g in raw_genres:
            n = str(g["name"]).strip()
            if n and n.lower() not in seen:
                seen.add(n.lower())
                out.append(n)
        return out[:5]

    tags = [
        t for t in (rec.get("tags") or [])
        if isinstance(t, dict) and t.get("name") and str(t["name"]).strip().lower() not in _MB_NON_GENRE_TAGS
    ]
    tags.sort(key=lambda t: (-int(t.get("count") or 0), str(t["name"]).lower()))
    for t in tags:
        n = str(t["name"]).strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out[:4]

MAX_HISTORY_ENRICH_JOBS = 100
MAX_COVER_BYTES = 15 * 1024 * 1024

ID3_SYNC_KEYS = {
    "title", "artist", "artists", "album", "album_artist", "track_number", "disc_number",
    "genres", "release_date", "year", "bpm", "musical_key", "language", "isrc", "lyrics",
}

VERSION_FLAG_TOKENS = {"live", "karaoke", "remix", "tribute", "nightcore", "instrumental"}
TRAILER_NOISE_RE = re.compile(
    r"[\(\[](?:[^\)\]]*?\b(?:official|music video|video|audio|lyrics?|visualizer|4k|hd|m/v|hq|vertical)\b[^\)\]]*?)[\)\]]",
    re.IGNORECASE,
)
LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


class HttpRequestError(Exception):
    def __init__(self, message: str, status: int | None = None, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _EnrichCancelled(Exception):
    pass


class EnrichConflictError(Exception):
    """Raised when submitting an enrichment job that would duplicate an active one."""


def _build_ssl_context() -> ssl.SSLContext:
    # Prefer certifi's Mozilla CA bundle: Python on Windows with OpenSSL can fail
    # chain verification on some CDNs when intermediates are missing locally.
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL_CONTEXT = _build_ssl_context()


def default_http_get(
    url: str,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, bytes, dict[str, str]]:
    """Default HTTP GET transport (stdlib). Raises HttpRequestError on failure."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CONTEXT) as resp:
            body = resp.read(MAX_COVER_BYTES + 1024)
            return resp.status, body, {k: v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as e:
        retry_after = e.headers.get("Retry-After") if e.headers else None
        try:
            e.close()
        except Exception:
            pass
        raise HttpRequestError(f"HTTP {e.code}", status=e.code, retry_after=retry_after) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HttpRequestError(f"Connection error: {e}", status=None) from e


class RateLimiter:
    """Thread-safe minimum-interval rate limiter with cancellable waiting."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self, cancel_event: threading.Event | None = None) -> bool:
        with self._lock:
            while True:
                now = time.monotonic()
                remaining = self.min_interval - (now - self._last)
                if remaining <= 0:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    self._last = now
                    return True
                if cancel_event is not None:
                    if cancel_event.wait(min(remaining, 0.1)):
                        return False
                else:
                    time.sleep(min(remaining, 0.2))


# ------------------------------------------------------------ text matching


def _normalize_text(s: str | None) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s).lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return s.strip()


def clean_query_title(title: str | None) -> str:
    if not title:
        return ""
    cleaned = str(title)
    for _ in range(3):
        updated = TRAILER_NOISE_RE.sub("", cleaned).strip()
        if updated == cleaned or not updated:
            break
        cleaned = updated
    return cleaned


def _has_version_flag(s: str) -> bool:
    norm = f" {_normalize_text(s)} "
    if any(f" {tok} " in norm for tok in VERSION_FLAG_TOKENS):
        return True
    return (" sped up " in norm) or (" speed up " in norm) or (" slowed " in norm)


def text_similarity(a: str | None, b: str | None) -> float:
    """Similarity in 0..1 tolerant of diacritics, punctuation, and version-suffix noise."""
    na, nb = _normalize_text(a), _normalize_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        base = 1.0
    else:
        seq = difflib.SequenceMatcher(None, na, nb).ratio()
        ta, tb = set(na.split()), set(nb.split())
        union = len(ta | tb)
        inter = len(ta & tb)
        jaccard = inter / union if union else 0.0
        containment = inter / min(len(ta), len(tb)) if ta and tb else 0.0
        base = max(seq, 0.7 * containment + 0.3 * jaccard)

    # Penalize matching a live/remix/karaoke/sped-up recording against a normal track.
    if _has_version_flag(str(a)) != _has_version_flag(str(b)):
        base *= 0.5
    return max(0.0, min(1.0, base))


def duration_similarity(cand_sec: float | None, expected_sec: float | None) -> float:
    if cand_sec is None or expected_sec is None or cand_sec <= 0 or expected_sec <= 0:
        return 0.75  # neutral when duration is unknown
    diff = abs(float(cand_sec) - float(expected_sec))
    if diff <= 3.0:
        return 1.0
    if diff <= 8.0:
        return 1.0 - (diff - 3.0) / 5.0 * 0.4
    if diff <= 20.0:
        return max(0.0, 0.6 - (diff - 8.0) / 12.0 * 0.5)
    return 0.0


def score_candidate(
    query_title: str,
    query_artist: str | None,
    expected_duration: float | None,
    cand_title: str | None,
    cand_artists: list[str] | None,
    cand_duration: float | None,
) -> tuple[float, dict[str, float]]:
    q_clean = clean_query_title(query_title)
    title_s = max(
        text_similarity(query_title, cand_title),
        text_similarity(q_clean, cand_title),
    )
    cand_artist_list = [a for a in (cand_artists or []) if a]
    if not query_artist or query_artist.lower() in ("unknown", "unknown artist"):
        artist_s = 0.8
    else:
        joined = ", ".join(cand_artist_list)
        artist_s = max(
            [text_similarity(query_artist, joined)] + [text_similarity(query_artist, a) for a in cand_artist_list]
        )
    dur_s = duration_similarity(cand_duration, expected_duration)
    total = 0.55 * title_s + 0.30 * artist_s + 0.15 * dur_s
    parts = {"title": round(title_s, 3), "artist": round(artist_s, 3), "duration": round(dur_s, 3)}
    return round(total, 4), parts


def _lucene_escape(text: str) -> str:
    return LUCENE_SPECIAL_RE.sub(r"\\\1", text)


def _artist_credit_parts(credit: Any) -> tuple[str | None, list[str], list[str]]:
    """Parse MusicBrainz artist-credit into (display_string, canonical_artists, artist_mbids)."""
    if not isinstance(credit, list) or not credit:
        return None, [], []
    display_parts: list[str] = []
    artists: list[str] = []
    mbids: list[str] = []
    for entry in credit:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        artist_obj = entry.get("artist") or {}
        canonical = str(artist_obj.get("name") or name).strip()
        mbid = artist_obj.get("id")
        joinphrase = str(entry.get("joinphrase") or "")
        if name:
            display_parts.append(name + joinphrase)
        if canonical and canonical not in artists:
            artists.append(canonical)
        if isinstance(mbid, str) and mbid and mbid not in mbids:
            mbids.append(mbid)
    display = "".join(display_parts).strip(" ,&") or (", ".join(artists) if artists else None)
    if not display and artists:
        display = ", ".join(artists)
    return display, artists, mbids


# ------------------------------------------------------------- job model


@dataclass
class EnrichJob:
    id: str
    song_ids: list[str]
    overwrite: bool
    fetch_artwork: bool
    sources: list[str]
    min_score: float
    only_unenriched: bool = True
    is_bulk: bool = False
    apply: bool = False
    status: str = "queued"
    processed: int = 0
    current_song_id: str | None = None
    current_title: str | None = None
    current_step: str = ""
    matched_count: int = 0
    unmatched_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)

    def add_result(self, entry: dict[str, Any]) -> None:
        self.results.append(entry)
        if len(self.results) > 100:
            self.results = self.results[-100:]

    def to_dict(self) -> dict[str, Any]:
        total = len(self.song_ids)
        pct = round(self.processed / total * 100.0, 1) if total else (100.0 if self.status != "queued" else 0.0)
        return {
            "id": self.id,
            "status": self.status,
            "total": total,
            "processed": self.processed,
            "progress": pct,
            "current_song_id": self.current_song_id,
            "current_title": self.current_title,
            "current_step": self.current_step,
            "matched_count": self.matched_count,
            "unmatched_count": self.unmatched_count,
            "skipped_count": self.skipped_count,
            "error_count": self.error_count,
            "only_unenriched": self.only_unenriched,
            "results": list(self.results[-20:]),
            "overwrite": self.overwrite,
            "apply": self.apply,
            "fetch_artwork": self.fetch_artwork,
            "sources": list(self.sources),
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


# ------------------------------------------------------------- enricher


class MetadataEnricher:
    """Runs MusicBrainz + Deezer lookups sequentially on a background worker thread."""

    def __init__(
        self,
        store: LibraryStore,
        http_get: Callable[[str, dict[str, str], float], tuple[int, bytes, dict[str, str]]] | None = None,
        mb_user_agent: str | None = None,
        mb_min_interval: float = 1.2,
        dz_min_interval: float = 0.35,
        request_timeout: float = 20.0,
        backoff_seconds: tuple[float, ...] = (4.0, 8.0, 15.0),
        default_min_score: float | None = None,
        discogs_token: str | None = None,
        discogs_min_interval: float = 1.2,
        start_worker: bool = True,
    ) -> None:
        self.store = store
        self.http_get = http_get or default_http_get
        self.mb_user_agent = mb_user_agent or os.environ.get("MUSICBRAINZ_USER_AGENT") or DEFAULT_MB_USER_AGENT
        self.mb_limiter = RateLimiter(mb_min_interval)
        self.dz_limiter = RateLimiter(dz_min_interval)
        self.discogs_limiter = RateLimiter(discogs_min_interval)
        self.discogs_token = (discogs_token or os.environ.get("DISCOGS_USER_TOKEN") or "").strip()
        self.request_timeout = request_timeout
        self.backoff_seconds = backoff_seconds

        if default_min_score is None:
            try:
                default_min_score = float(os.environ.get("ENRICH_MIN_SCORE", "0.65"))
            except ValueError:
                default_min_score = 0.65
        self.default_min_score = max(0.3, min(1.0, default_min_score))

        self._jobs: dict[str, EnrichJob] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._workers: list[threading.Thread] = []

        # Pending match proposals awaiting Accept / Decline review (persisted across restarts).
        self._proposals: dict[str, dict[str, Any]] = {}
        self._proposals_path = self.store.meta_dir / "proposals.json"
        self._load_proposals()

        if start_worker:
            t = threading.Thread(target=self._worker_loop, name="bragi-enrich-worker", daemon=True)
            t.start()
            self._workers.append(t)

    # ------------------------------------------------------------ job API

    def set_discogs_token(self, token: str | None) -> None:
        self.discogs_token = (token or "").strip()

    def submit(
        self,
        song_ids: list[str] | None = None,
        overwrite: bool = False,
        fetch_artwork: bool = True,
        sources: list[str] | None = None,
        only_unenriched: bool = True,
        min_score: float | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        import uuid

        src = list(sources) if sources is not None else list(DEFAULT_ENRICH_SOURCES)
        if not src or any(s not in SUPPORTED_ENRICH_SOURCES for s in src):
            raise ValueError(f"'sources' must be a non-empty subset of {list(SUPPORTED_ENRICH_SOURCES)}.")
        # De-duplicate preserving order
        src = list(dict.fromkeys(src))

        score_min = self.default_min_score if min_score is None else float(min_score)
        if not (0.1 <= score_min <= 1.0):
            raise ValueError("'min_score' must be between 0.1 and 1.0.")

        is_bulk = song_ids is None
        with self._lock:
            active_jobs = [j for j in self._jobs.values() if j.status in ("queued", "running")]
            active_ids: set[str] = {sid for j in active_jobs if not j.is_bulk for sid in j.song_ids}
            active_bulk = any(j.is_bulk for j in active_jobs)

        if is_bulk and active_bulk:
            raise EnrichConflictError("An enrichment job is already queued or running. Cancel it before starting another.")

        if song_ids is not None:
            if not isinstance(song_ids, list) or not song_ids or not all(isinstance(s, str) and s for s in song_ids):
                raise ValueError("'song_ids' must be a non-empty list of song ID strings (or omitted for all songs).")
            resolved: list[str] = []
            missing: list[str] = []
            for sid in song_ids:
                if sid in resolved:
                    continue
                try:
                    self.store.get_song(sid)
                    resolved.append(sid)
                except LibraryNotFoundError:
                    missing.append(sid)
            if missing:
                raise ValueError(f"Unknown song_id(s): {', '.join(missing[:5])}")
            target_ids = [sid for sid in resolved if sid not in active_ids]
            if not target_ids:
                raise EnrichConflictError("Those song(s) are already queued or being enriched.")
        else:
            all_songs, _ = self.store.list_songs(limit=None, offset=0)
            # Bulk library jobs always skip ignored songs, regardless of only_unenriched.
            all_songs = [s for s in all_songs if not bool((s.get("library") or {}).get("enrich_ignored"))]
            if only_unenriched:
                all_songs = [
                    s for s in all_songs
                    if (s.get("extra") or {}).get("enrichment", {}).get("status") != "matched"
                    and not bool((s.get("library") or {}).get("matched"))
                ]
            target_ids = [s["id"] for s in all_songs]

        job = EnrichJob(
            id=uuid.uuid4().hex[:12],
            song_ids=target_ids,
            overwrite=bool(overwrite),
            fetch_artwork=bool(fetch_artwork),
            sources=src,
            min_score=score_min,
            only_unenriched=bool(only_unenriched) if is_bulk else False,
            is_bulk=is_bulk,
            apply=bool(apply),
        )
        with self._lock:
            # Re-check conflicts under lock before committing.
            still_active_bulk = any(j.status in ("queued", "running") and j.is_bulk for j in self._jobs.values())
            if is_bulk and still_active_bulk:
                raise EnrichConflictError("An enrichment job is already queued or running.")
            self._prune_history_locked()
            self._jobs[job.id] = job
            result = job.to_dict()
        self._queue.put(job.id)
        return result

    def active_song_ids(self) -> list[str]:
        with self._lock:
            ids: set[str] = set()
            for job in self._jobs.values():
                if job.status in ("queued", "running"):
                    ids.update(job.song_ids)
            return sorted(ids)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [j.to_dict() for j in reversed(list(self._jobs.values()))]

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise LibraryNotFoundError(f"Enrichment job not found: {job_id}")
            return job.to_dict()

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in ("queued", "running"):
                return False
            job.cancel_event.set()
            if job.status == "queued":
                job.status = "cancelled"
                job.finished_at = time.time()
            return True

    def cancel_all(self) -> int:
        """Cancel every queued or running enrichment job. Returns how many were cancelled."""
        with self._lock:
            count = 0
            for job in self._jobs.values():
                if job.status in ("queued", "running"):
                    job.cancel_event.set()
                    if job.status == "queued":
                        job.status = "cancelled"
                        job.finished_at = time.time()
                    count += 1
            return count

    def _prune_history_locked(self) -> None:
        if len(self._jobs) <= MAX_HISTORY_ENRICH_JOBS:
            return
        removable = [jid for jid, j in self._jobs.items() if j.status in ("completed", "cancelled", "error")]
        excess = len(self._jobs) - MAX_HISTORY_ENRICH_JOBS
        for jid in removable[: max(0, excess)]:
            del self._jobs[jid]

    # ------------------------------------------------------------ worker

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is None or job.status == "cancelled" or job.cancel_event.is_set():
                        continue
                    job.status = "running"
                    job.started_at = time.time()

                self._run_job(job)
            except Exception as exc:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job.status not in ("completed", "cancelled", "error"):
                        job.status = "error"
                        job.error = str(exc)
                        job.finished_at = time.time()
            finally:
                self._queue.task_done()

    def _run_job(self, job: EnrichJob) -> None:
        try:
            for idx, sid in enumerate(list(job.song_ids)):
                if job.cancel_event.is_set():
                    break
                with self._lock:
                    song = self.store.get_song(sid)
                    # Re-check at runtime: an earlier job may have already enriched this song.
                    already_matched = bool((song.get("library") or {}).get("matched")) or (
                        (song.get("extra") or {}).get("enrichment", {}).get("status") == "matched"
                    )
                    is_ignored = bool((song.get("library") or {}).get("enrich_ignored"))
                    if (job.is_bulk and is_ignored) or (job.only_unenriched and already_matched and not job.overwrite):
                        job.skipped_count += 1
                        job.processed += 1
                        continue

                    job.current_song_id = sid
                    job.current_step = "Loading song…"
                    job.current_title = song.get("title") or song.get("audio", {}).get("filename")

                try:
                    def on_step(msg: str, _sid=sid) -> None:
                        if job.cancel_event.is_set():
                            raise _EnrichCancelled()
                        with self._lock:
                            job.current_step = msg

                    if job.apply:
                        outcome = self.enrich_song(
                            song,
                            overwrite=job.overwrite,
                            fetch_artwork=job.fetch_artwork,
                            sources=job.sources,
                            min_score=job.min_score,
                            on_step=on_step,
                            cancel_event=job.cancel_event,
                            apply=True,
                        )
                    else:
                        outcome = self.propose_song(
                            song,
                            overwrite=job.overwrite,
                            fetch_artwork=job.fetch_artwork,
                            sources=job.sources,
                            min_score=job.min_score,
                            on_step=on_step,
                            cancel_event=job.cancel_event,
                            job_id=job.id,
                        )
                    with self._lock:
                        if outcome["status"] in ("matched", "proposed"):
                            job.matched_count += 1
                        else:
                            job.unmatched_count += 1
                        job.add_result({
                            "song_id": sid,
                            "title": outcome.get("title") or song.get("title"),
                            "status": outcome["status"],
                            "score": outcome.get("score"),
                            "sources": outcome.get("sources", []),
                            "error": outcome.get("error"),
                        })
                        job.processed += 1
                        should_flush = (idx + 1) % 20 == 0
                except _EnrichCancelled:
                    break
                except Exception as exc:
                    with self._lock:
                        job.error_count += 1
                        job.processed += 1
                        job.add_result({
                            "song_id": sid,
                            "title": song.get("title"),
                            "status": "error",
                            "sources": [],
                            "error": str(exc),
                        })
                        should_flush = False

                if should_flush:
                    self.store.refresh_catalog()

            with self._lock:
                if job.cancel_event.is_set():
                    job.status = "cancelled"
                else:
                    job.status = "completed"
                    job.current_step = "Done"
                job.current_song_id = None
                job.finished_at = time.time()
        finally:
            # Always persist a fresh catalog so enriched tracks are immediately visible on disk.
            try:
                self.store.refresh_catalog()
            except Exception:
                pass

    # ------------------------------------------------------------ per-song

    @staticmethod
    def _snapshot_song(song: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": song.get("id"),
            "title": song.get("title"),
            "artist": song.get("artist"),
            "album": song.get("album"),
            "year": song.get("year"),
            "genres": song.get("genres") or [],
            "bpm": song.get("bpm"),
            "isrc": song.get("isrc"),
            "duration": (song.get("audio") or {}).get("duration"),
            "matched": bool((song.get("library") or {}).get("matched")),
        }

    def _score_hyp_candidate(
        self,
        hyp: dict[str, Any],
        cand_title: str | None,
        cand_artists: list[str] | None,
        cand_dur: Any,
        expected_duration: float | None,
        strict_title: bool = False,
    ) -> tuple[float, dict[str, float]]:
        if strict_title and hyp.get("fallback"):
            # Broad retrieval is fine, but fallback verification needs an exact-ish title match
            # (not just "candidate contains our short query somewhere in a longer title").
            na, nb = _normalize_text(hyp.get("title")), _normalize_text(cand_title)
            import difflib as _dl
            title_s = _dl.SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0
            title_s = max(title_s, 0.0)
        else:
            title_s = max(
                text_similarity(hyp.get("title"), cand_title),
                text_similarity(clean_query_title(hyp.get("title")), cand_title),
            )
        cand_list = [a for a in (cand_artists or []) if a]
        if not hyp.get("artist"):
            artist_s = 0.8
        elif not cand_list:
            artist_s = 0.2
        else:
            joined = ", ".join(cand_list)
            artist_s = max(
                [text_similarity(hyp["artist"], joined)]
                + [text_similarity(hyp["artist"], a) for a in cand_list]
            )
        dur_s = duration_similarity(cand_dur, expected_duration)
        if hyp.get("fallback") and not hyp.get("artist"):
            total = 0.75 * title_s + 0.25 * dur_s
        else:
            total = 0.55 * title_s + 0.30 * artist_s + 0.15 * dur_s
        parts = {"title": round(title_s, 3), "artist": round(artist_s, 3), "duration": round(dur_s, 3)}
        return round(total, 4), parts

    @staticmethod
    def _step_threshold(hyp: dict[str, Any], apply_mode: bool, score_min: float) -> float:
        if not apply_mode:
            return score_min
        if hyp.get("fallback"):
            return max(score_min, 0.85)
        return max(score_min, 0.78)

    def _step_duration_ok(self, hyp: dict[str, Any], cand_dur: Any, expected_duration: float | None, apply_mode: bool) -> bool:
        if not apply_mode or not hyp.get("fallback"):
            return True
        if cand_dur is None or expected_duration is None:
            return False  # fallback without duration check is too risky for unreviewed writes
        return duration_similarity(cand_dur, expected_duration) >= 0.35

    def _smart_deezer_lookup(
        self,
        hypotheses: list[dict[str, Any]],
        expected_duration: float | None,
        apply_mode: bool,
        score_min: float,
        song: dict[str, Any],
        cancel_event: threading.Event | None,
        on_step: Callable[[str], None] | None,
    ) -> tuple[dict[str, Any], float, dict[str, float], str, list[str]] | None:
        """Run hypothesis query ladder on Deezer; only fetch track details for the winning step."""
        non_fb = [h for h in hypotheses if not h.get("fallback")]
        fb = [h for h in hypotheses if h.get("fallback")]

        queries_tried: list[str] = []

        def run_pass(hyps: list[dict[str, Any]]) -> tuple[float, dict[str, float], dict[str, Any], list[tuple[float, dict[str, float], dict[str, Any]]], str] | None:
            best_accepted = None  # (score, parts, best_item, hyp, scored_items)
            for idx, hyp in enumerate(hyps):
                if cancel_event is not None and cancel_event.is_set():
                    raise _EnrichCancelled()
                if on_step:
                    label = "Searching Deezer" if not hyp.get("fallback") else "Trying broader Deezer search"
                    on_step(f"{label} ({hyp['title']})…")

                t_clean = (hyp["title"] or "").replace('"', " ").strip()
                a_clean = (hyp["artist"] or "").replace('"', " ").strip()
                if not t_clean:
                    continue

                items: list[dict[str, Any]] = []
                if hyp.get("fallback") or hyp.get("kind") in ("swapped", "prefix"):
                    q = f"{a_clean} {t_clean}".strip() if a_clean else t_clean
                    queries_tried.append(q)
                    url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": q, "limit": 15})
                    data = self._fetch_json(url, "deezer", cancel_event, max_retries=1)
                    items = (data or {}).get("data") or []
                else:
                    q_adv = f'artist:"{a_clean}" track:"{t_clean}"' if a_clean else t_clean
                    queries_tried.append(q_adv)
                    url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": q_adv, "limit": 15})
                    data = self._fetch_json(url, "deezer", cancel_event, max_retries=2)
                    items = (data or {}).get("data") or []
                    if not items and a_clean:
                        q_plain = f"{a_clean} {t_clean}"
                        queries_tried.append(q_plain)
                        url2 = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": q_plain, "limit": 15})
                        data2 = self._fetch_json(url2, "deezer", cancel_event, max_retries=1)
                        items = (data2 or {}).get("data") or []

                scored: list[tuple[float, dict[str, float], dict[str, Any]]] = []
                for it in items:
                    if not isinstance(it, dict) or not it.get("id"):
                        continue
                    dz_artist = (it.get("artist") or {}).get("name")
                    dur = it.get("duration")
                    if not self._step_duration_ok(hyp, dur, expected_duration, apply_mode):
                        continue
                    sc, parts = self._score_hyp_candidate(hyp, it.get("title"), [dz_artist] if dz_artist else [], dur, expected_duration, strict_title=apply_mode)
                    scored.append((sc, parts, it))
                scored.sort(key=lambda x: -x[0])

                if scored:
                    top_sc = scored[0][0]
                    req = self._step_threshold(hyp, apply_mode, score_min)
                    if top_sc >= req and (best_accepted is None or top_sc > best_accepted[0]):
                        best_accepted = (top_sc, scored[0][1], hyp, scored)

                # Early exit once a confident non-fallback match is found.
                if best_accepted is not None and best_accepted[0] >= 0.85:
                    break

            if best_accepted is None:
                return None
            return (best_accepted[0], best_accepted[1], best_accepted[2], best_accepted[2]["kind"], [(s, p, it) for (s, p, it) in best_accepted[3]])

        accepted = run_pass(non_fb)
        if accepted is None:
            accepted = run_pass(fb)
        if accepted is None:
            return None

        best_sc, best_parts, best_hyp, kind, step_scored = accepted

        # Fetch track details for top finalists of the winning step (max 3) and prefer studio albums.
        near_top = [e for e in step_scored if e[0] >= max(score_min, best_sc - 0.06)][:3]
        finalists = []
        for sc, parts, it in near_top:
            full = it
            try:
                detail = self._fetch_json(f"{DEEZER_BASE}/track/{it['id']}", "deezer", cancel_event, max_retries=1)
                if isinstance(detail, dict) and detail.get("id"):
                    full = {**it, **detail}
            except _EnrichCancelled:
                raise
            except Exception:
                full = it
            finalists.append((full.get("release_date") or "9999-12-31", sc, parts, full))

        def finalist_rank(entry):
            date_str, sc, parts, full = entry
            album_title = ((full.get("album") or {}).get("title")) or ""
            return (self._compilation_penalty(album_title), date_str, -sc)

        finalists.sort(key=finalist_rank)
        _d, fin_sc, fin_parts, chosen_full = finalists[0]
        # Re-score with detail duration for accurate final confidence.
        a_obj = chosen_full.get("artist") or {}
        contribs = [str(c["name"]) for c in (chosen_full.get("contributors") or []) if isinstance(c, dict) and c.get("name")]
        cand_artists = contribs or ([a_obj.get("name")] if a_obj.get("name") else [])
        fin_sc, fin_parts = self._score_hyp_candidate(best_hyp, chosen_full.get("title"), cand_artists, chosen_full.get("duration"), expected_duration, strict_title=apply_mode)

        dz_info = self._normalize_deezer(chosen_full)
        dz_info["genres"], album_release_date = self._deezer_album_metadata(chosen_full, cancel_event)
        dz_info["release_date"] = dz_info.get("release_date") or album_release_date
        return dz_info, fin_sc, fin_parts, kind, queries_tried

    def _smart_mb_text_lookup(
        self,
        hypotheses: list[dict[str, Any]],
        song: dict[str, Any],
        expected_duration: float | None,
        apply_mode: bool,
        score_min: float,
        cancel_event: threading.Event | None,
        on_step: Callable[[str], None] | None,
        warnings: list[str],
        queries_tried: list[str],
    ) -> tuple[dict[str, Any], float, dict[str, float], str] | None:
        non_fb = [h for h in hypotheses if not h.get("fallback")]
        fb = [h for h in hypotheses if h.get("fallback")]
        steps = [(h, False) for h in non_fb] + [(h, True) for h in fb]

        best_mb: tuple[float, dict[str, float], dict[str, Any], dict[str, Any], str, list[str], list[str], str] | None = None

        for idx, (hyp, _) in enumerate(steps):
            if cancel_event is not None and cancel_event.is_set():
                raise _EnrichCancelled()

            t_clean = (hyp["title"] or "").strip()
            a_clean = (hyp["artist"] or "").strip()
            if not t_clean:
                continue

            use_phrase = (idx == 0 and not hyp.get("fallback") and hyp.get("kind") not in ("swapped",))
            if hyp.get("fallback") and not a_clean:
                q = f"recording:({_lucene_escape(t_clean)})"
            elif use_phrase:
                q = f'recording:"{_lucene_escape(t_clean)}"' + (f' AND artist:"{_lucene_escape(a_clean)}"' if a_clean else "")
            else:
                q = f"recording:({_lucene_escape(t_clean)})" + (f" AND artist:({_lucene_escape(a_clean)})" if a_clean else "")

            queries_tried.append(q)
            if on_step:
                on_step(f"Searching MusicBrainz ({t_clean})…")

            limit = 8 if hyp.get("fallback") else 5
            try:
                data = self._mb_get("recording/", {"query": q, "limit": limit}, cancel_event, max_retries=1)
            except _EnrichCancelled:
                raise
            except Exception as exc:
                # Circuit breaker: MusicBrainz is overloaded/down -> stop text search and keep Deezer results.
                warnings.append(f"MusicBrainz text search stopped early (service unavailable): {exc}")
                break

            recs = (data or {}).get("recordings") or []
            req = self._step_threshold(hyp, apply_mode, score_min)

            for rec in recs:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                disp, artists, mbids = _artist_credit_parts(rec.get("artist-credit"))
                length_ms = rec.get("length")
                dur_sec = (length_ms / 1000.0) if isinstance(length_ms, (int, float)) and length_ms > 0 else None
                if not self._step_duration_ok(hyp, dur_sec, expected_duration, apply_mode):
                    continue
                sc, parts = self._score_hyp_candidate(hyp, rec.get("title"), artists or ([disp] if disp else []), dur_sec, expected_duration, strict_title=apply_mode)
                mb_rel = rec.get("score")
                if isinstance(mb_rel, (int, float)):
                    sc = min(1.0, round(sc * 0.95 + (mb_rel / 100.0) * 0.05, 4))
                if sc >= req and (best_mb is None or sc > best_mb[0]):
                    best_mb = (sc, parts, rec, disp, artists, mbids, hyp["kind"], hyp)

            if best_mb is not None and best_mb[0] >= 0.85:
                break
            # If a non-fallback hypothesis already gave an acceptable match, don't burn queries on fallbacks.
            if best_mb is not None and idx < len(non_fb):
                break

        if best_mb is None:
            return None

        sc, parts, rec, disp, artists, mbids, kind, _h = best_mb
        info = self._fetch_mb_details(
            rec["id"], parts, disp, artists, mbids, rec.get("first-release-date"), song, cancel_event
        )
        return info, sc, parts, kind

    @staticmethod
    def _discogs_duration_seconds(value: Any) -> float | None:
        if not isinstance(value, str) or not value.strip():
            return None
        parts = value.strip().split(":")
        if not all(part.isdigit() for part in parts):
            return None
        try:
            seconds = 0
            for part in parts:
                seconds = seconds * 60 + int(part)
            return float(seconds) if seconds > 0 else None
        except (TypeError, ValueError):
            return None

    def _discogs_release_tracks(self, release: dict[str, Any]) -> list[dict[str, Any]]:
        release_artists = [
            str(a.get("name")).split(" (")[0]
            for a in (release.get("artists") or [])
            if isinstance(a, dict) and a.get("name")
        ]
        release_title = release.get("title")
        release_id = release.get("id")
        release_date = normalize_upload_date(release.get("released") or release.get("year"))
        raw_genres = (release.get("styles") or []) + (release.get("genres") or [])
        genres = list(dict.fromkeys(str(g) for g in raw_genres if isinstance(g, str) and g.strip()))[:8]
        images = release.get("images") or []
        cover_url = next(
            (img.get("uri") for img in images if isinstance(img, dict) and img.get("type") == "primary" and img.get("uri")),
            None,
        ) or next((img.get("uri") for img in images if isinstance(img, dict) and img.get("uri")), None)
        out: list[dict[str, Any]] = []
        for index, track in enumerate(release.get("tracklist") or []):
            if not isinstance(track, dict) or not track.get("title"):
                continue
            track_artists = [
                str(a.get("name")).split(" (")[0]
                for a in (track.get("artists") or [])
                if isinstance(a, dict) and a.get("name")
            ] or release_artists
            pos = track.get("position")
            try:
                track_number = int(pos) if pos is not None and str(pos).isdigit() else None
            except ValueError:
                track_number = None
            out.append({
                "title": track.get("title"),
                "artist": ", ".join(track_artists) or None,
                "artists": track_artists,
                "album": release_title,
                "release_date": release_date,
                "genres": genres,
                "track_number": track_number,
                "disc_number": None,
                "duration": self._discogs_duration_seconds(track.get("duration")),
                "external_ids": {"discogs_release": str(release_id)} if release_id else {},
                "cover_url": cover_url or release.get("cover_image"),
                "discogs_release_id": str(release_id) if release_id else None,
                "discogs_track_index": index,
                "discogs_position": pos,
                "url": release.get("uri") or (f"https://www.discogs.com/release/{release_id}" if release_id else None),
            })
        return out

    def _smart_discogs_lookup(
        self,
        hypotheses: list[dict[str, Any]],
        expected_duration: float | None,
        apply_mode: bool,
        score_min: float,
        cancel_event: threading.Event | None,
        on_step: Callable[[str], None] | None,
        queries_tried: list[str],
    ) -> tuple[dict[str, Any], float, dict[str, float], str] | None:
        if not self.discogs_token:
            raise ValueError("Discogs is enabled but no personal access token is configured in Options.")
        visited: set[str] = set()
        best: tuple[float, dict[str, float], dict[str, Any], str] | None = None
        for hyp in hypotheses[:5]:
            title = str(hyp.get("title") or "").strip()
            artist = str(hyp.get("artist") or "").strip()
            if not title:
                continue
            query = " ".join(p for p in (artist, title) if p)
            queries_tried.append(query)
            if on_step:
                on_step(f"Searching Discogs ({title})…")
            params = urllib.parse.urlencode({"q": query, "type": "release", "per_page": 6})
            data = self._fetch_json(f"{DISCOGS_BASE}/database/search?{params}", "discogs", cancel_event, max_retries=1)
            for item in (data or {}).get("results") or []:
                rid = item.get("id") if isinstance(item, dict) else None
                if not rid or str(rid) in visited:
                    continue
                visited.add(str(rid))
                release = self._fetch_json(f"{DISCOGS_BASE}/releases/{urllib.parse.quote(str(rid), safe='')}", "discogs", cancel_event, max_retries=1)
                if not isinstance(release, dict):
                    continue
                req = self._step_threshold(hyp, apply_mode, score_min)
                for track in self._discogs_release_tracks(release):
                    if not self._step_duration_ok(hyp, track["duration"], expected_duration, apply_mode):
                        continue
                    score, parts = self._score_hyp_candidate(
                        hyp, track["title"], track["artists"], track["duration"], expected_duration,
                        strict_title=apply_mode,
                    )
                    if score >= req and (best is None or score > best[0]):
                        best = (score, parts, track, str(hyp.get("kind") or "discogs"))
                if best is not None and best[0] >= 0.9:
                    break
            if best is not None and best[0] >= 0.9:
                break
        if best is None:
            return None
        score, parts, info, kind = best
        return info, score, parts, kind

    def lookup_song(
        self,
        song: dict[str, Any],
        overwrite: bool = False,
        fetch_artwork: bool = True,
        sources: list[str] | None = None,
        min_score: float | None = None,
        on_step: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        apply: bool = True,
    ) -> dict[str, Any]:
        """Smart multi-hypothesis lookup (pure — no writes to library store).

        Works identically for bulk review proposals (apply=False), unreviewed bulk auto-apply
        (apply=True, stricter fallback thresholds), and single-song Auto-suggest.
        """
        src = sources if sources is not None else list(DEFAULT_ENRICH_SOURCES)
        score_min = self.default_min_score if min_score is None else min_score
        apply_mode = bool(apply)

        hypotheses = build_hypotheses(song)
        fallback_title = str(song.get("title") or (song.get("audio", {}) or {}).get("filename", "Unknown"))
        title = (hypotheses[0]["title"] if hypotheses else fallback_title)
        artist = (hypotheses[0]["artist"] if hypotheses else song.get("artist"))

        expected_duration = song.get("audio", {}).get("duration") or (song.get("source") or {}).get("duration")
        try:
            expected_duration = float(expected_duration) if expected_duration is not None else None
        except (TypeError, ValueError):
            expected_duration = None

        warnings: list[str] = []
        queries_tried: list[str] = []
        dz_info: dict[str, Any] | None = None
        dz_score: float | None = None
        dz_parts: dict[str, float] | None = None
        dz_kind: str | None = None
        mb_info: dict[str, Any] | None = None
        mb_score: float | None = None
        mb_parts: dict[str, float] | None = None
        mb_kind: str | None = None
        dc_info: dict[str, Any] | None = None
        dc_score: float | None = None
        dc_parts: dict[str, float] | None = None
        dc_kind: str | None = None

        if "deezer" in src:
            try:
                dz_found = self._smart_deezer_lookup(
                    hypotheses, expected_duration, apply_mode, score_min, song, cancel_event, on_step
                )
                if dz_found:
                    dz_info, dz_score, dz_parts, dz_kind, dz_qs = dz_found
                    queries_tried.extend(dz_qs[-4:])
            except _EnrichCancelled:
                raise
            except Exception as exc:
                warnings.append(f"Deezer lookup failed: {exc}")

        if "musicbrainz" in src:
            isrc = (dz_info.get("isrc") if dz_info else None) or song.get("isrc")
            mb_failed_service = False
            if isrc:
                try:
                    if on_step:
                        on_step(f"Looking up ISRC {isrc} on MusicBrainz…")
                    isrc_req = max(score_min, 0.78) if apply_mode else score_min
                    best_h = next((h for h in hypotheses if not h.get("fallback")), hypotheses[0] if hypotheses else {"title": title, "artist": artist})
                    mb_isrc_found = self._lookup_mb_by_isrc(
                        str(isrc),
                        best_h.get("title") or title,
                        best_h.get("artist") or artist,
                        expected_duration,
                        isrc_req,
                        song,
                        cancel_event,
                    )
                    if mb_isrc_found:
                        mb_info, mb_score, mb_parts = mb_isrc_found
                        mb_kind = "isrc"
                except _EnrichCancelled:
                    raise
                except Exception as exc:
                    # Circuit breaker: MusicBrainz failed ISRC retries -> don't hammer text search too.
                    mb_failed_service = True
                    warnings.append(f"MusicBrainz ISRC lookup failed (skipping further MusicBrainz queries): {exc}")

            if mb_info is None and not mb_failed_service:
                try:
                    mb_found = self._smart_mb_text_lookup(
                        hypotheses, song, expected_duration, apply_mode, score_min, cancel_event, on_step, warnings, queries_tried
                    )
                    if mb_found:
                        mb_info, mb_score, mb_parts, mb_kind = mb_found
                except _EnrichCancelled:
                    raise
                except Exception as exc:
                    warnings.append(f"MusicBrainz lookup failed: {exc}")

        if "discogs" in src:
            try:
                dc_found = self._smart_discogs_lookup(
                    hypotheses, expected_duration, apply_mode, score_min, cancel_event, on_step, queries_tried
                )
                if dc_found:
                    dc_info, dc_score, dc_parts, dc_kind = dc_found
            except _EnrichCancelled:
                raise
            except Exception as exc:
                warnings.append(f"Discogs lookup failed: {exc}")

        sources_used: list[str] = []
        if dz_info is not None:
            sources_used.append("deezer")
        if mb_info is not None:
            sources_used.append("musicbrainz")
        if dc_info is not None:
            sources_used.append("discogs")

        snapshot = self._snapshot_song(song)
        if not sources_used:
            provenance = {"status": "no_match", "sources": [], "checked_at": utc_now_iso(), "apply": apply_mode}
            if queries_tried:
                provenance["queries_tried"] = queries_tried[-6:]
            if warnings:
                provenance["warnings"] = warnings
            return {
                "status": "unmatched",
                "title": title,
                "sources": [],
                "score": None,
                "patch": {},
                "cover_urls": [],
                "provenance": provenance,
                "error": "; ".join(warnings) or None,
                "song_snapshot": snapshot,
            }

        best_score = max([s for s in (dz_score, mb_score, dc_score) if s is not None] or [0.0])
        patch, dz_cover_url = self._build_patch(song, dz_info, mb_info, overwrite, dc_info)

        current_art_embedded = bool((song.get("artwork") or {}).get("embedded"))
        cover_urls: list[str] = []
        if fetch_artwork and (overwrite or not current_art_embedded):
            if dz_cover_url:
                cover_urls.append(dz_cover_url)
            caa_mbid = (mb_info or {}).get("caa_release_mbid")
            if caa_mbid:
                cover_urls.append(f"https://coverartarchive.org/release/{caa_mbid}/front-500")
            elif dc_info and dc_info.get("cover_url") and not dz_cover_url:
                cover_urls.append(dc_info["cover_url"])

        strategy = mb_kind if (mb_info and mb_kind == "isrc") else (dz_kind or mb_kind or dc_kind or "combined")

        provenance = {
            "status": "matched",
            "sources": sources_used,
            "score": round(best_score, 3),
            "overwrite": bool(overwrite),
            "strategy": strategy,
            "apply": apply_mode,
            "enriched_at": utc_now_iso(),
        }
        if queries_tried:
            provenance["queries_tried"] = queries_tried[-6:]
        if dz_score is not None:
            provenance["deezer_score"] = round(dz_score, 3)
            provenance["deezer_match_parts"] = dz_parts
        if mb_score is not None:
            provenance["musicbrainz_score"] = round(mb_score, 3)
            provenance["musicbrainz_match_parts"] = mb_parts
        if dc_score is not None:
            provenance["discogs_score"] = round(dc_score, 3)
            provenance["discogs_match_parts"] = dc_parts
        if warnings:
            provenance["warnings"] = warnings

        core_title = (mb_info.get("title") if mb_info else None) or (dz_info.get("title") if dz_info else None) or (dc_info.get("title") if dc_info else None) or title
        core_artist = (mb_info.get("artist") if mb_info else None) or (dz_info.get("artist") if dz_info else None) or (dc_info.get("artist") if dc_info else None) or artist
        release_date_val = patch.get("release_date")

        return {
            "status": "matched",
            "title": patch.get("title") or core_title or title,
            "sources": sources_used,
            "score": round(best_score, 3),
            "patch": patch,
            "display": {
                "title": core_title,
                "artist": core_artist,
                "album": (patch.get("album") or (dz_info.get("album") if dz_info else None) or (mb_info.get("album") if mb_info else None) or (dc_info.get("album") if dc_info else None)),
                "year": year_from_date(release_date_val) or (year_from_date(patch.get("release_date")) if patch.get("release_date") else None),
            },
            "cover_urls": cover_urls,
            "provenance": provenance,
            "error": None,
            "song_snapshot": snapshot,
        }

    def _fetch_cover_from_urls(
        self,
        urls: list[str] | None,
        on_step: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bytes, str] | None:
        for url in urls or []:
            if cancel_event is not None and cancel_event.is_set():
                raise _EnrichCancelled()
            if on_step:
                on_step("Downloading & embedding cover art…")
            img = self._fetch_image(url, on_step, cancel_event)
            if img is not None:
                return img
        return None

    def enrich_song(
        self,
        song: dict[str, Any],
        overwrite: bool = False,
        fetch_artwork: bool = True,
        sources: list[str] | None = None,
        min_score: float | None = None,
        on_step: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        apply: bool = True,
        refresh_catalog: bool = False,
    ) -> dict[str, Any]:
        """Look up a song and (by default) apply directly. If apply=False, returns raw lookup result."""
        res = self.lookup_song(
            song,
            overwrite=overwrite,
            fetch_artwork=fetch_artwork,
            sources=sources,
            min_score=min_score,
            on_step=on_step,
            cancel_event=cancel_event,
            apply=apply,
        )
        if not apply:
            return res

        if res["status"] == "matched":
            cover_art = self._fetch_cover_from_urls(res["cover_urls"], on_step, cancel_event)
            updated = self.store.apply_enrichment(
                song["id"],
                res["patch"],
                cover_art=cover_art,
                provenance=res["provenance"],
                refresh_catalog=refresh_catalog,
            )
            return {
                "status": "matched",
                "title": updated.get("title") or res["title"],
                "sources": res["sources"],
                "score": res["score"],
            }

        # Unmatched with apply=True: record no_match provenance so skip-matched logic stays consistent.
        try:
            self.store.apply_enrichment(
                song["id"], {}, provenance=res["provenance"], refresh_catalog=refresh_catalog
            )
        except Exception:
            pass
        return {
            "status": "unmatched",
            "title": res["title"],
            "sources": [],
            "score": None,
            "error": res.get("error"),
        }

    # ------------------------------------------------------- review proposals

    def _load_proposals(self) -> None:
        try:
            data = read_json_safe(self._proposals_path) or {}
            items = data.get("proposals") or []
            with self._lock:
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("song_id"), str):
                        self._proposals[item["id"]] = item
        except Exception:
            self._proposals = {}

    def _save_proposals_locked(self) -> None:
        try:
            write_atomic_json(
                self._proposals_path,
                {"schema_version": 1, "proposals": list(self._proposals.values())},
            )
        except OSError:
            pass

    def propose_song(
        self,
        song: dict[str, Any],
        overwrite: bool = False,
        fetch_artwork: bool = True,
        sources: list[str] | None = None,
        min_score: float | None = None,
        on_step: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Find a candidate match and enqueue it for user review WITHOUT changing song metadata."""
        import uuid

        res = self.lookup_song(
            song,
            overwrite=overwrite,
            fetch_artwork=fetch_artwork,
            sources=sources,
            min_score=min_score,
            on_step=on_step,
            cancel_event=cancel_event,
            apply=False,
        )
        if res["status"] != "matched":
            return {
                "status": "unmatched",
                "title": res["title"],
                "sources": [],
                "score": None,
                "error": res.get("error"),
            }

        # Refresh snapshot right before proposing in case tags changed during lookup.
        try:
            fresh_song = self.store.get_song(song["id"])
            snapshot = self._snapshot_song(fresh_song)
        except LibraryNotFoundError:
            snapshot = res["song_snapshot"]

        with self._lock:
            # Replace an existing pending proposal for the same song instead of duplicating it.
            existing_id = next(
                (pid for pid, p in self._proposals.items() if p.get("song_id") == song["id"]),
                None,
            )
            pid = existing_id or uuid.uuid4().hex[:12]
            created_at = self._proposals[existing_id]["created_at"] if existing_id else time.time()
            self._proposals[pid] = {
                "id": pid,
                "song_id": song["id"],
                "job_id": job_id,
                "created_at": created_at,
                "song_snapshot": snapshot,
                "proposal": {
                    "patch": res["patch"],
                    "display": res.get("display") or {},
                    "cover_urls": res["cover_urls"],
                    "sources": res["sources"],
                    "score": res["score"],
                    "provenance": res["provenance"],
                },
            }
            self._save_proposals_locked()

        return {
            "status": "proposed",
            "proposal_id": pid,
            "title": res["title"],
            "sources": res["sources"],
            "score": res["score"],
        }

    def list_proposals(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._proposals.values())
        out: list[dict[str, Any]] = []
        for p in items:
            item = dict(p)
            # Show up-to-date current side on the comparison view.
            try:
                cur = self.store.get_song(p["song_id"])
                item["song_snapshot"] = self._snapshot_song(cur)
            except LibraryNotFoundError:
                continue
            out.append(item)
        return out

    def count_proposals(self) -> int:
        with self._lock:
            return len(self._proposals)

    def accept_proposal(self, proposal_id: str, refresh_catalog: bool = True) -> dict[str, Any]:
        import copy

        with self._lock:
            p = self._proposals.get(proposal_id)
            if p is None:
                raise LibraryNotFoundError(f"Review proposal not found or already handled: {proposal_id}")
            p_copy = copy.deepcopy(p)

        prop = p_copy["proposal"]
        song_id = p_copy["song_id"]
        try:
            self.store.get_song(song_id)
        except LibraryNotFoundError:
            with self._lock:
                self._proposals.pop(proposal_id, None)
                self._save_proposals_locked()
            raise

        cover_art = self._fetch_cover_from_urls(prop.get("cover_urls"), None, None)
        prov = {**prop.get("provenance", {}), "enriched_at": utc_now_iso()}
        updated = self.store.apply_enrichment(
            song_id,
            prop.get("patch") or {},
            cover_art=cover_art,
            provenance=prov,
            refresh_catalog=refresh_catalog,
        )

        with self._lock:
            self._proposals.pop(proposal_id, None)
            self._save_proposals_locked()
        return updated

    def decline_proposal(self, proposal_id: str) -> None:
        with self._lock:
            if proposal_id not in self._proposals:
                raise LibraryNotFoundError(f"Review proposal not found or already handled: {proposal_id}")
            del self._proposals[proposal_id]
            self._save_proposals_locked()

    def accept_all_proposals(self) -> dict[str, Any]:
        ids = [p["id"] for p in self.list_proposals()]
        accepted = 0
        failed: list[dict[str, str]] = []
        for pid in ids:
            try:
                self.accept_proposal(pid, refresh_catalog=False)
                accepted += 1
            except Exception as exc:
                failed.append({"id": pid, "error": str(exc)})
        self.store.refresh_catalog()
        return {"accepted": accepted, "failed": failed, "remaining": self.count_proposals()}

    def remove_proposals_for_song(self, song_id: str) -> None:
        with self._lock:
            to_del = [pid for pid, p in self._proposals.items() if p.get("song_id") == song_id]
            if to_del:
                for pid in to_del:
                    del self._proposals[pid]
                self._save_proposals_locked()

    # -------------------------------------------------------- manual matching

    def _dz_metadata_for_search_items(
        self,
        items: list[dict[str, Any]],
        cancel_event: threading.Event | None,
    ) -> list[dict[str, Any]]:
        """Fetch Deezer album genres and years for manual-search rows (best-effort).

        Uses direct HTTP calls in a small thread pool so album lookups for ~10 rows
        don't serialize on dz_limiter (which holds its lock while sleeping).
        """
        inline_by_idx: dict[int, dict[str, Any]] = {}
        album_by_idx: dict[int, str] = {}
        unique_aids: list[str] = []
        seen_aids: set[str] = set()

        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                inline_by_idx[idx] = {"genres": [], "year": None}
                continue
            album = it.get("album") if isinstance(it.get("album"), dict) else {}
            inline = {
                "genres": _dz_genre_names(it) or _dz_genre_names(album),
                "year": year_from_date(
                    normalize_upload_date(it.get("release_date") or album.get("release_date"))
                ),
            }
            if inline["genres"] and inline["year"] is not None:
                inline_by_idx[idx] = inline
                continue
            aid = str(album.get("id") or "")
            album_by_idx[idx] = aid
            if aid and aid not in seen_aids:
                seen_aids.add(aid)
                unique_aids.append(aid)
            elif not aid:
                inline_by_idx[idx] = inline

        # Cap total album requests to keep search snappy.
        unique_aids = unique_aids[:12]
        allowed_aids = set(unique_aids)
        by_aid: dict[str, dict[str, Any]] = {
            aid: {"genres": [], "year": None} for aid in unique_aids
        }
        headers = self._dz_headers()

        def fetch_one(aid: str) -> dict[str, Any]:
            if cancel_event is not None and cancel_event.is_set():
                return {"genres": [], "year": None}
            url = f"{DEEZER_BASE}/album/{urllib.parse.quote(aid, safe='')}"
            try:
                status, body, _ = self.http_get(url, headers, 6.0)
            except Exception:
                return {"genres": [], "year": None}
            if status != 200 or not body:
                return {"genres": [], "year": None}
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {"genres": [], "year": None}
            if not isinstance(data, dict) or data.get("error"):
                return {"genres": [], "year": None}
            return {
                "genres": _dz_genre_names(data),
                "year": year_from_date(normalize_upload_date(data.get("release_date"))),
            }

        if unique_aids:
            with ThreadPoolExecutor(max_workers=min(5, len(unique_aids))) as pool:
                futures = {aid: pool.submit(fetch_one, aid) for aid in unique_aids}
                for aid, fut in futures.items():
                    try:
                        by_aid[aid] = fut.result()
                    except Exception:
                        by_aid[aid] = {"genres": [], "year": None}

        out: list[dict[str, Any]] = []
        for idx in range(len(items)):
            inline = inline_by_idx.get(idx, {"genres": [], "year": None})
            aid = album_by_idx.get(idx, "")
            album_meta = by_aid.get(aid, {}) if aid in allowed_aids else {}
            out.append(
                {
                    "genres": album_meta.get("genres") or inline["genres"],
                    "year": album_meta.get("year") or inline["year"],
                }
            )
        return out

    def manual_search(
        self,
        query: str | None = None,
        title: str | None = None,
        artist: str | None = None,
        sources: list[str] | None = None,
        limit: int = 8,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Search configured metadata services for candidates to manually match a song."""
        src = list(dict.fromkeys(sources)) if sources is not None else list(DEFAULT_ENRICH_SOURCES)
        if not src or any(s not in SUPPORTED_ENRICH_SOURCES for s in src):
            raise ValueError(f"'sources' must be a non-empty subset of {list(SUPPORTED_ENRICH_SOURCES)}.")

        q_free = (query or "").strip()
        t_clean = clean_query_title(title or "").replace('"', " ").strip()
        a_clean = (artist or "").replace('"', " ").strip()
        if not q_free and not t_clean and not a_clean:
            raise ValueError("Enter a search query (or title / artist) to search for matches.")

        try:
            limit_i = int(limit)
        except (TypeError, ValueError):
            limit_i = 8
        limit_i = max(1, min(limit_i, 15))

        def score_c(cand_title: str | None, cand_artist: str | None, cand_dur: Any) -> float:
            if q_free:
                # Score free-text query against title, "artist title", and "title artist".
                opts = [
                    text_similarity(q_free, cand_title),
                    text_similarity(q_free, f"{cand_artist or ''} {cand_title or ''}"),
                    text_similarity(q_free, f"{cand_title or ''} {cand_artist or ''}"),
                ]
                base = max(opts)
                if _has_version_flag(q_free) != _has_version_flag(cand_title or ""):
                    base *= 0.75
                return round(base, 4)
            sc, _ = score_candidate(
                title or t_clean, artist, None, cand_title,
                [cand_artist] if cand_artist else [], cand_dur
            )
            return sc

        candidates: list[dict[str, Any]] = []
        warnings: list[str] = []

        if "deezer" in src:
            try:
                if q_free:
                    q_dz = q_free
                elif a_clean and a_clean.lower() not in ("unknown", "various artists"):
                    q_dz = f'artist:"{a_clean}" track:"{t_clean}"'
                else:
                    q_dz = t_clean
                url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": q_dz, "limit": limit_i})
                data = self._fetch_json(url, "deezer", cancel_event, max_retries=1)
                items = (data or {}).get("data") or []
                if not items and not q_free and a_clean and q_dz.startswith("artist:"):
                    plain_url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": f"{a_clean} {t_clean}", "limit": limit_i})
                    data = self._fetch_json(plain_url, "deezer", cancel_event, max_retries=1)
                    items = (data or {}).get("data") or []

                dz_raw_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for it in items:
                    if not isinstance(it, dict) or not it.get("id"):
                        continue
                    dz_artist = (it.get("artist") or {}).get("name")
                    album_obj = it.get("album") or {}
                    thumb = album_obj.get("cover_medium") or album_obj.get("cover_big") or album_obj.get("cover_xl")
                    candidates.append(
                        {
                            "source": "deezer",
                            "candidate_id": str(it["id"]),
                            "title": it.get("title") or it.get("title_short"),
                            "artist": dz_artist,
                            "album": album_obj.get("title"),
                            "year": year_from_date(
                                normalize_upload_date(it.get("release_date") or album_obj.get("release_date"))
                            ),
                            "duration": it.get("duration"),
                            "isrc": it.get("isrc"),
                            "thumbnail": thumb if isinstance(thumb, str) and thumb else None,
                            "url": it.get("link") or f"https://www.deezer.com/track/{it['id']}",
                            "score": score_c(it.get("title"), dz_artist, it.get("duration")),
                            "genres": [],
                        }
                    )
                    dz_raw_pairs.append((candidates[-1], it))

                if dz_raw_pairs:
                    album_metadata = self._dz_metadata_for_search_items(
                        [it for _, it in dz_raw_pairs], cancel_event
                    )
                    for (cand, _it), album_meta in zip(dz_raw_pairs, album_metadata):
                        cand["genres"] = album_meta["genres"]
                        cand["year"] = album_meta["year"]
            except _EnrichCancelled:
                raise
            except Exception as exc:
                warnings.append(f"Deezer search failed: {exc}")

        if "musicbrainz" in src:
            try:
                if q_free:
                    q_mb = _lucene_escape(q_free)
                elif a_clean and a_clean.lower() not in ("unknown", "various artists"):
                    q_mb = f'recording:"{_lucene_escape(t_clean)}" AND artist:"{_lucene_escape(a_clean)}"'
                else:
                    q_mb = f'recording:"{_lucene_escape(t_clean or q_free)}"'

                # Light search query (no heavy inc) keeps MusicBrainz fast & less prone to 503.
                data = self._mb_get("recording/", {"query": q_mb, "limit": limit_i}, cancel_event, max_retries=1)
                recs = (data or {}).get("recordings") or []
                for rec in recs:
                    if not isinstance(rec, dict) or not rec.get("id"):
                        continue
                    disp, _artists, _mbids = _artist_credit_parts(rec.get("artist-credit"))
                    length_ms = rec.get("length")
                    dur_sec = (length_ms / 1000.0) if isinstance(length_ms, (int, float)) and length_ms > 0 else None
                    mb_score_val = rec.get("score")
                    sc = score_c(rec.get("title"), disp, dur_sec)
                    if isinstance(mb_score_val, (int, float)):
                        sc = round(min(1.0, sc * 0.9 + (mb_score_val / 100.0) * 0.1), 4)
                    candidates.append(
                        {
                            "source": "musicbrainz",
                            "candidate_id": rec["id"],
                            "title": rec.get("title"),
                            "artist": disp,
                            "album": None,
                            "year": year_from_date(normalize_upload_date(rec.get("first-release-date"))),
                            "duration": dur_sec,
                            "isrc": None,
                            "thumbnail": None,
                            "url": f"https://musicbrainz.org/recording/{rec['id']}",
                            "score": sc,
                            "genres": _mb_search_genres(rec),
                        }
                    )
            except _EnrichCancelled:
                raise
            except Exception as exc:
                warnings.append(f"MusicBrainz search failed: {exc}")

        if "discogs" in src:
            try:
                if not self.discogs_token:
                    raise ValueError("No Discogs personal access token is configured in Options.")
                q_discogs = q_free or " ".join(p for p in (a_clean, t_clean) if p)
                params = urllib.parse.urlencode({"q": q_discogs, "type": "release", "per_page": limit_i})
                data = self._fetch_json(f"{DISCOGS_BASE}/database/search?{params}", "discogs", cancel_event, max_retries=1)
                seen_releases: set[str] = set()
                for item in (data or {}).get("results") or []:
                    rid = item.get("id") if isinstance(item, dict) else None
                    if not rid or str(rid) in seen_releases:
                        continue
                    seen_releases.add(str(rid))
                    release = self._fetch_json(
                        f"{DISCOGS_BASE}/releases/{urllib.parse.quote(str(rid), safe='')}",
                        "discogs", cancel_event, max_retries=1,
                    )
                    if not isinstance(release, dict):
                        continue
                    for track in self._discogs_release_tracks(release):
                        score = score_c(track["title"], track["artist"], track["duration"])
                        candidates.append({
                            "source": "discogs",
                            "candidate_id": f"{track['discogs_release_id']}:{track['discogs_track_index']}",
                            "title": track["title"],
                            "artist": track["artist"],
                            "album": track["album"],
                            "year": year_from_date(track["release_date"]),
                            "duration": track["duration"],
                            "isrc": None,
                            "thumbnail": track["cover_url"],
                            "url": track["url"],
                            "score": score,
                            "genres": track["genres"],
                        })
            except _EnrichCancelled:
                raise
            except Exception as exc:
                warnings.append(f"Discogs search failed: {exc}")

        # Sort by relevance score descending (stable).
        candidates.sort(key=lambda c: -(c.get("score") or 0.0))
        return {"candidates": candidates, "warnings": warnings}

    def apply_candidate(
        self,
        song_id: str,
        source: str,
        candidate_id: str,
        fetch_artwork: bool = True,
    ) -> dict[str, Any]:
        """Manually apply a chosen metadata candidate to a song."""
        if source not in SUPPORTED_ENRICH_SOURCES:
            raise ValueError(f"'source' must be one of {list(SUPPORTED_ENRICH_SOURCES)}.")
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("'candidate_id' is required.")
        cid = candidate_id.strip()

        song = self.store.get_song(song_id)  # raises LibraryNotFoundError if missing

        cover_urls: list[str] = []
        if source == "deezer":
            full = self._fetch_json(
                f"{DEEZER_BASE}/track/{urllib.parse.quote(cid, safe='')}", "deezer", None, max_retries=2
            )
            if not isinstance(full, dict) or not full.get("id"):
                raise LibraryNotFoundError(f"Deezer track not found: {cid}")
            dz_info = self._normalize_deezer(full)
            dz_info["genres"], album_release_date = self._deezer_album_metadata(full, None)
            dz_info["release_date"] = dz_info.get("release_date") or album_release_date
            patch, cover_url = self._build_patch(song, dz_info, None, overwrite=True)
            if cover_url and fetch_artwork:
                cover_urls.append(cover_url)
            prov = {
                "status": "matched",
                "sources": ["deezer"],
                "score": 1.0,
                "method": "manual",
                "enriched_at": utc_now_iso(),
            }
        elif source == "musicbrainz":
            detail = None
            try:
                detail = self._mb_get(
                    f"recording/{urllib.parse.quote(cid, safe='')}",
                    {"inc": "artists+releases+genres+release-groups"},
                    None,
                )
            except Exception:
                detail = None
            if not isinstance(detail, dict) or not detail.get("id"):
                detail = self._mb_get(
                    f"recording/{urllib.parse.quote(cid, safe='')}",
                    {"inc": "artists+releases+genres"},
                    None,
                )
            if not isinstance(detail, dict) or not detail.get("id"):
                raise LibraryNotFoundError(f"MusicBrainz recording not found: {cid}")

            disp, artists, mbids = _artist_credit_parts(detail.get("artist-credit"))
            rel = self._pick_release(detail.get("releases") or [], song.get("album"))
            raw_genres = detail.get("genres") or []
            sorted_genres = sorted(
                [g for g in raw_genres if isinstance(g, dict) and g.get("name")],
                key=lambda g: (-int(g.get("count") or 0), str(g["name"])),
            )
            release_date = normalize_upload_date(detail.get("first-release-date"))
            ext_ids = {"musicbrainz_recording": str(detail["id"])}
            caa_mbid = None
            if isinstance(rel, dict) and rel.get("id"):
                ext_ids["musicbrainz_release"] = str(rel["id"])
                caa_mbid = rel["id"]
            if mbids:
                ext_ids["musicbrainz_artist"] = mbids[0]

            mb_info = {
                "title": detail.get("title"),
                "artist": disp,
                "artists": artists,
                "album": (rel or {}).get("title") if isinstance(rel, dict) else None,
                "release_date": normalize_upload_date((rel or {}).get("date")) if isinstance(rel, dict) and rel.get("date") else release_date,
                "genres": [str(g["name"]) for g in sorted_genres[:5]],
                "external_ids": ext_ids,
                "caa_release_mbid": caa_mbid,
            }
            patch, _ = self._build_patch(song, None, mb_info, overwrite=True)
            if caa_mbid and fetch_artwork:
                cover_urls.append(f"https://coverartarchive.org/release/{caa_mbid}/front-500")
            prov = {
                "status": "matched",
                "sources": ["musicbrainz"],
                "score": 1.0,
                "method": "manual",
                "enriched_at": utc_now_iso(),
            }
        else:
            if not self.discogs_token:
                raise ValueError("No Discogs personal access token is configured in Options.")
            try:
                release_id, track_index_raw = cid.split(":", 1)
                track_index = int(track_index_raw)
            except (ValueError, TypeError):
                raise ValueError("Invalid Discogs candidate ID.")
            release = self._fetch_json(
                f"{DISCOGS_BASE}/releases/{urllib.parse.quote(release_id, safe='')}", "discogs", None
            )
            tracks = self._discogs_release_tracks(release) if isinstance(release, dict) else []
            dc_info = next((t for t in tracks if t.get("discogs_track_index") == track_index), None)
            if dc_info is None:
                raise LibraryNotFoundError(f"Discogs release track not found: {cid}")
            patch, cover_url = self._build_patch(song, None, None, overwrite=True, dc=dc_info)
            if cover_url and fetch_artwork:
                cover_urls.append(cover_url)
            prov = {
                "status": "matched",
                "sources": ["discogs"],
                "score": 1.0,
                "method": "manual",
                "enriched_at": utc_now_iso(),
            }

        cover_art = self._fetch_cover_from_urls(cover_urls, None, None)
        updated = self.store.apply_enrichment(
            song_id,
            patch,
            cover_art=cover_art,
            provenance=prov,
            refresh_catalog=True,
        )
        # Clear any stale review proposals for this song now that it is matched manually.
        self.remove_proposals_for_song(song_id)
        return updated

    # ------------------------------------------------------------- Deezer

    def _dz_headers(self) -> dict[str, str]:
        return {"User-Agent": "BragiSrv/1.0", "Accept": "application/json"}

    def _mb_headers(self) -> dict[str, str]:
        return {"User-Agent": self.mb_user_agent, "Accept": "application/json"}

    def _discogs_headers(self) -> dict[str, str]:
        headers = {"User-Agent": "BragiSrv/1.0", "Accept": "application/json"}
        if self.discogs_token:
            headers["Authorization"] = f"Discogs token={self.discogs_token}"
        return headers

    def _fetch_json(self, url: str, service: str, cancel_event: threading.Event | None, max_retries: int | None = None) -> dict[str, Any] | None:
        limiter = {
            "musicbrainz": self.mb_limiter,
            "discogs": self.discogs_limiter,
        }.get(service, self.dz_limiter)
        headers = {
            "musicbrainz": self._mb_headers,
            "discogs": self._discogs_headers,
        }.get(service, self._dz_headers)()
        retries = len(self.backoff_seconds) if max_retries is None else max_retries
        last_status: int | None = None

        for attempt in range(retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise _EnrichCancelled()
            if not limiter.wait(cancel_event):
                raise _EnrichCancelled()

            status: int | None = None
            body = b""
            try:
                status, body, _hdrs = self.http_get(url, headers, self.request_timeout)
            except HttpRequestError as e:
                status = e.status

            if status == 200:
                try:
                    data = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    data = None
                if isinstance(data, dict):
                    if service == "deezer" and data.get("error"):
                        # Deezer returns HTTP 200 with {"error": {...}} on quota errors.
                        last_status = 429
                    else:
                        return data
                else:
                    last_status = status
            elif status == 404:
                return None
            else:
                last_status = status

            # Retry on rate limits, 5xx, network timeouts, and bad JSON.
            if attempt < retries:
                delay = self.backoff_seconds[min(attempt, len(self.backoff_seconds) - 1)] if self.backoff_seconds else 0.05
                if cancel_event is not None:
                    if delay > 0 and cancel_event.wait(delay):
                        raise _EnrichCancelled()
                elif delay > 0:
                    time.sleep(delay)

        raise HttpRequestError(f"{service} request failed after {retries + 1} attempts (status={last_status})", status=last_status)

    def _lookup_deezer(
        self,
        title: str,
        artist: str | None,
        expected_duration: float | None,
        min_score: float,
        song: dict[str, Any],
        cancel_event: threading.Event | None,
    ) -> tuple[dict[str, Any], float, dict[str, float]] | None:
        clean_t = clean_query_title(title).replace('"', " ").strip()
        clean_a = (artist or "").replace('"', " ").strip()
        if clean_a and clean_a.lower() not in ("unknown", "various artists"):
            q = f'artist:"{clean_a}" track:"{clean_t}"'
        else:
            q = clean_t or title

        url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": q, "limit": 8})
        data = self._fetch_json(url, "deezer", cancel_event)
        results = (data or {}).get("data") or []

        # If strict advanced query returned nothing, try a plain-text query fallback.
        if not results and clean_a and q.startswith("artist:"):
            plain_q = f"{clean_a} {clean_t}".strip()
            plain_url = f"{DEEZER_BASE}/search?" + urllib.parse.urlencode({"q": plain_q, "limit": 8})
            data = self._fetch_json(plain_url, "deezer", cancel_event)
            results = (data or {}).get("data") or []

        # Score all search items; then inspect details for top tied/near-tied candidates so
        # we can prefer original studio albums over later compilations/reissues.
        scored_items: list[tuple[float, dict[str, float], dict[str, Any]]] = []
        for it in results:
            if not isinstance(it, dict) or not it.get("id"):
                continue
            dz_artist = (it.get("artist") or {}).get("name")
            dz_duration = it.get("duration")
            sc, parts = score_candidate(
                title, artist, expected_duration, it.get("title"), [dz_artist] if dz_artist else [], dz_duration
            )
            scored_items.append((sc, parts, it))

        qualified = [entry for entry in scored_items if entry[0] >= min_score]
        if not qualified:
            return None

        qualified.sort(key=lambda e: -e[0])
        top_raw_score = qualified[0][0]
        near_top = [entry for entry in qualified if entry[0] >= max(min_score, top_raw_score - 0.06)][:8]

        finalists: list[tuple[str, float, dict[str, float], dict[str, Any]]] = []
        for sc, parts, item in near_top:
            full = item
            try:
                detail = self._fetch_json(f"{DEEZER_BASE}/track/{item['id']}", "deezer", cancel_event)
                if isinstance(detail, dict) and detail.get("id"):
                    full = {**item, **detail}
            except _EnrichCancelled:
                raise
            except Exception:
                full = item
            finalists.append((full.get("release_date") or "9999-12-31", sc, parts, full))

        # Choose among finalists by: fewest compilation keywords -> earliest release date -> highest raw score.
        def finalist_rank(entry):
            date_str, sc, parts, full = entry
            album_title = ((full.get("album") or {}).get("title")) or ""
            comp_pen = self._compilation_penalty(album_title)
            return (comp_pen, date_str, -sc)

        finalists.sort(key=finalist_rank)
        _date_str, best_score, best_parts, chosen_full = finalists[0]
        dz_info = self._normalize_deezer(chosen_full)
        dz_info["genres"], album_release_date = self._deezer_album_metadata(chosen_full, cancel_event)
        dz_info["release_date"] = dz_info.get("release_date") or album_release_date
        return dz_info, best_score, best_parts

    @staticmethod
    def _compilation_penalty(album_title: str) -> float:
        norm = f" {_normalize_text(album_title)} "
        comp_words = (" compilation ", " greatest hits ", " best of ", " party ", " hits ")
        pen = 0.0
        if any(w in norm for w in comp_words):
            pen += 1.0
        if re.search(r"\bnow \d+\b", norm):
            pen += 1.0
        return pen

    def _deezer_album_metadata(
        self, full: dict[str, Any], cancel_event: threading.Event | None
    ) -> tuple[list[str], str | None]:
        """Fetch album genres and release date when missing on a Deezer track."""
        album_obj = full.get("album") if isinstance(full.get("album"), dict) else {}
        inline_genres = _dz_genre_names(full) or _dz_genre_names(album_obj)
        inline_release_date = normalize_upload_date(full.get("release_date") or album_obj.get("release_date"))
        if inline_genres and inline_release_date:
            return inline_genres, inline_release_date
        album_id = (full.get("album") or {}).get("id") if isinstance(full.get("album"), dict) else None
        if not album_id:
            return inline_genres, inline_release_date
        url = f"{DEEZER_BASE}/album/{urllib.parse.quote(str(album_id), safe='')}"
        try:
            album = self._fetch_json(url, "deezer", cancel_event, max_retries=0)
        except _EnrichCancelled:
            raise
        except Exception:
            return inline_genres, inline_release_date
        if not isinstance(album, dict):
            return inline_genres, inline_release_date
        return (
            _dz_genre_names(album) or inline_genres,
            normalize_upload_date(album.get("release_date")) or inline_release_date,
        )

    @staticmethod
    def _normalize_deezer(full: dict[str, Any]) -> dict[str, Any]:
        artist_obj = full.get("artist") or {}
        album_obj = full.get("album") or {}
        artist_name = artist_obj.get("name") or None

        contributors = full.get("contributors") or []
        main_and_feat = [
            str(c["name"]) for c in contributors
            if isinstance(c, dict) and c.get("name") and c.get("role") in ("Main", "Featured")
        ]
        artists = main_and_feat or ([artist_name] if artist_name else [])

        bpm = full.get("bpm")
        if not isinstance(bpm, (int, float)) or bpm <= 0:
            bpm = None

        ext_ids = {}
        if full.get("id") is not None:
            ext_ids["deezer_track"] = str(full["id"])
        if album_obj.get("id") is not None:
            ext_ids["deezer_album"] = str(album_obj["id"])
        if artist_obj.get("id") is not None:
            ext_ids["deezer_artist"] = str(artist_obj["id"])

        dz_extra = {}
        for k in ("gain", "link", "preview"):
            if full.get(k) is not None:
                dz_extra[k] = full[k]

        cover_url = (
            album_obj.get("cover_xl") or album_obj.get("cover_big") or album_obj.get("cover_medium")
        )
        # Skip Deezer's placeholder cover if empty string.

        info = {
            "title": full.get("title") or full.get("title_short"),
            "artist": artist_name or (", ".join(artists) if artists else None),
            "artists": artists,
            "album": album_obj.get("title"),
            "album_artist": (album_obj.get("artist") or {}).get("name") or artist_name,
            "track_number": full.get("track_position") if isinstance(full.get("track_position"), int) and full["track_position"] > 0 else None,
            "disc_number": full.get("disk_number") if isinstance(full.get("disk_number"), int) and full["disk_number"] > 0 else None,
            "release_date": normalize_upload_date(full.get("release_date") or album_obj.get("release_date")),
            "genres": _dz_genre_names(full) or _dz_genre_names(album_obj),
            "isrc": full.get("isrc") or None,
            "bpm": round(float(bpm), 2) if bpm is not None else None,
            "external_ids": ext_ids,
            "extra": {"deezer": dz_extra} if dz_extra else {},
            "cover_url": cover_url if isinstance(cover_url, str) and cover_url else None,
        }
        return info

    # --------------------------------------------------------- MusicBrainz

    def _mb_get(
        self,
        path: str,
        params: dict[str, Any],
        cancel_event: threading.Event | None,
        max_retries: int | None = None,
    ) -> dict[str, Any] | None:
        url = f"{MUSICBRAINZ_BASE}/{path}?" + urllib.parse.urlencode({"fmt": "json", **params})
        return self._fetch_json(url, "musicbrainz", cancel_event, max_retries=max_retries)

    def _score_mb_recording(
        self, rec: dict[str, Any], query_title: str, query_artist: str | None, expected_duration: float | None
    ) -> tuple[float, dict[str, float], str | None, list[str], list[str]]:
        artist_disp, artists, mbids = _artist_credit_parts(rec.get("artist-credit"))
        length_ms = rec.get("length")
        cand_sec = (length_ms / 1000.0) if isinstance(length_ms, (int, float)) and length_ms > 0 else None
        score, parts = score_candidate(
            query_title, query_artist, expected_duration, rec.get("title"), artists or ([artist_disp] if artist_disp else []), cand_sec
        )
        # Small tie-breaker bonus from MusicBrainz's own search relevance score (0..100).
        mb_rel = rec.get("score")
        if isinstance(mb_rel, (int, float)):
            score = min(1.0, round(score * 0.95 + (mb_rel / 100.0) * 0.05, 4))
        return score, parts, artist_disp, artists, mbids

    def _lookup_mb_by_isrc(
        self,
        isrc: str,
        query_title: str,
        query_artist: str | None,
        expected_duration: float | None,
        min_score: float,
        song: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], float, dict[str, float]] | None:
        clean_isrc = re.sub(r"\s+", "", isrc.strip())
        if not clean_isrc:
            return None
        # inc=artists is valid on the ISRC resource (genres/release-groups are not).
        data = self._mb_get(f"isrc/{urllib.parse.quote(clean_isrc, safe='')}", {"inc": "artists"}, cancel_event)
        recs = (data or {}).get("recordings") or []
        if not recs:
            return None

        scored_recs: list[tuple[float, dict[str, Any], dict[str, float], str | None, list[str], list[str]]] = []
        for rec in recs:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            sc, parts, disp, artists, mbids = self._score_mb_recording(rec, query_title, query_artist, expected_duration)
            if sc >= min_score:
                scored_recs.append((sc, rec, parts, disp, artists, mbids))

        if not scored_recs:
            return None

        # Prefer the earliest first-release-date among tied candidates (original recording
        # rather than a later compilation entry sharing the same ISRC).
        top_sc = max(r[0] for r in scored_recs)
        near = [r for r in scored_recs if r[0] >= max(min_score, top_sc - 0.02)]
        near.sort(key=lambda r: (str(r[1].get("first-release-date") or "9999-12-31"), -r[0]))
        sc, rec, parts, disp, artists, mbids = near[0]
        info = self._fetch_mb_details(rec["id"], parts, disp, artists, mbids, near[0][1].get("first-release-date"), song, cancel_event)
        info["isrc"] = isrc
        info["isrc_lookup"] = True
        return info, sc, parts

    def _search_musicbrainz(
        self,
        query_title: str,
        query_artist: str | None,
        expected_duration: float | None,
        min_score: float,
        song: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], float, dict[str, float]] | None:
        t_clean = clean_query_title(query_title) or query_title
        if query_artist and query_artist.lower() not in ("unknown", "unknown artist"):
            q = f'recording:"{_lucene_escape(t_clean)}" AND artist:"{_lucene_escape(query_artist)}"'
        else:
            q = f'recording:"{_lucene_escape(t_clean)}"'

        data = self._mb_get("recording/", {"query": q, "limit": 5}, cancel_event)
        recs = (data or {}).get("recordings") or []
        if not recs and query_artist:
            # Fallback with looser unquoted query if quoted Lucene finds nothing.
            q2 = f"{t_clean} {query_artist}".strip()
            data = self._mb_get("recording/", {"query": q2, "limit": 5}, cancel_event)
            recs = (data or {}).get("recordings") or []

        best: tuple[dict[str, Any], float, dict[str, float], str | None, list[str], list[str]] | None = None
        for rec in recs:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            sc, parts, disp, artists, mbids = self._score_mb_recording(rec, query_title, query_artist, expected_duration)
            if best is None or sc > best[1]:
                best = (rec, sc, parts, disp, artists, mbids)

        if best is None or best[1] < min_score:
            return None

        rec, sc, parts, disp, artists, mbids = best
        info = self._fetch_mb_details(rec["id"], parts, disp, artists, mbids, rec.get("first-release-date"), song, cancel_event)
        return info, sc, parts

    def _fetch_mb_details(
        self,
        mbid: str,
        parts: dict[str, float],
        disp: str | None,
        artists: list[str],
        mbids: list[str],
        first_release_date: Any,
        song: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        title = song.get("title")
        album = None
        album_mbid = None
        release_date = normalize_upload_date(first_release_date)
        genres: list[str] = []

        # Best-effort detail lookup (genres + best release). Never fail the match if this call fails.
        detail = None
        try:
            detail = self._mb_get(
                f"recording/{mbid}",
                {"inc": "artists+releases+genres+release-groups"},
                cancel_event,
            )
        except _EnrichCancelled:
            raise
        except Exception:
            try:
                detail = self._mb_get(
                    f"recording/{mbid}",
                    {"inc": "artists+releases+genres"},
                    cancel_event,
                )
            except _EnrichCancelled:
                raise
            except Exception:
                detail = None

        caa_release_mbid = None
        if isinstance(detail, dict) and detail.get("id"):
            title = detail.get("title") or title
            d_disp, d_artists, d_mbids = _artist_credit_parts(detail.get("artist-credit"))
            if d_disp:
                disp, artists, mbids = d_disp, d_artists or artists, d_mbids or mbids
            if detail.get("first-release-date"):
                release_date = normalize_upload_date(detail["first-release-date"]) or release_date

            raw_genres = detail.get("genres") or []
            sorted_genres = sorted(
                [g for g in raw_genres if isinstance(g, dict) and g.get("name")],
                key=lambda g: (-int(g.get("count") or 0), str(g["name"])),
            )
            genres = [str(g["name"]) for g in sorted_genres[:5]]

            rel = self._pick_release(detail.get("releases") or [], song.get("album"))
            if rel is not None:
                album = rel.get("title")
                album_mbid = rel.get("id")
                caa_release_mbid = rel.get("id")
                rel_date = normalize_upload_date(rel.get("date"))
                if rel_date:
                    release_date = rel_date

        ext_ids: dict[str, str] = {"musicbrainz_recording": str(mbid)}
        if album_mbid:
            ext_ids["musicbrainz_release"] = str(album_mbid)
        if mbids:
            ext_ids["musicbrainz_artist"] = mbids[0]

        return {
            "title": title,
            "artist": disp,
            "artists": artists,
            "album": album,
            "release_date": release_date,
            "genres": genres,
            "external_ids": ext_ids,
            "artist_mbids": mbids,
            "caa_release_mbid": caa_release_mbid,
        }

    @staticmethod
    def _pick_release(releases: list[dict[str, Any]], album_hint: str | None) -> dict[str, Any] | None:
        scored: list[tuple[tuple[float, str], dict[str, Any]]] = []
        for rel in releases:
            if not isinstance(rel, dict) or not rel.get("id"):
                continue
            rg = rel.get("release-group") or {}
            primary = rg.get("primary-type")
            secondary = rg.get("secondary-types") or []
            status = str(rel.get("status") or "").lower()

            sc = 0.0
            if status == "official":
                sc += 4.0
            elif status == "promotion":
                sc += 2.0
            elif not status:
                sc += 1.0

            if primary == "Album":
                sc += 4.0
            elif primary in ("Single", "EP"):
                sc += 1.0
            if primary == "Compilation" or "Compilation" in secondary:
                sc -= 6.0

            if album_hint:
                sc += 4.0 * text_similarity(album_hint, rel.get("title"))

            # Sort ascending by (-score, release_date) -> highest score, earliest date first.
            date_key = str(rel.get("date") or "9999-12-31")
            scored.append(((-sc, date_key), rel))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0])
        return scored[0][1]

    # ------------------------------------------------------- image fetch

    def _fetch_image(
        self,
        url: str,
        on_step: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bytes, str] | None:
        headers = {"User-Agent": self.mb_user_agent if "musicbrainz" in url or "archive.org" in url else "BragiSrv/1.0"}
        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                raise _EnrichCancelled()
            try:
                status, body, hdrs = self.http_get(url, headers, 15.0)
            except HttpRequestError as e:
                status, body, hdrs = e.status, b"", {}
            except _EnrichCancelled:
                raise
            except Exception:
                status, body, hdrs = None, b"", {}
            if status == 200 and body and len(body) <= MAX_COVER_BYTES and len(body) >= 64:
                lower_hdrs = {str(k).lower(): str(v) for k, v in (hdrs or {}).items()}
                mime = (lower_hdrs.get("content-type") or "").split(";")[0].strip().lower()
                if body.startswith(b"\x89PNG"):
                    mime = "image/png"
                elif body.startswith(b"\xff\xd8\xff"):
                    mime = "image/jpeg"
                elif not mime.startswith("image/"):
                    mime = "image/jpeg"
                return body, mime
            if attempt == 0:
                if on_step:
                    on_step("Retrying cover download…")
                if cancel_event is not None:
                    if cancel_event.wait(0.5):
                        raise _EnrichCancelled()
                else:
                    time.sleep(0.5)
        return None

    # ------------------------------------------------------- patch merge

    @staticmethod
    def _build_patch(
        song: dict[str, Any],
        dz: dict[str, Any] | None,
        mb: dict[str, Any] | None,
        overwrite: bool,
        dc: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        patch: dict[str, Any] = {}

        def current_val(key: str) -> Any:
            return song.get(key)

        def should_set_scalar(key: str, val: Any) -> bool:
            if val is None or val == "":
                return False
            if overwrite:
                return True
            cur = current_val(key)
            return cur is None or cur == "" or (isinstance(cur, list) and not cur)

        # Display title & artist: canonical MusicBrainz recording if available, else Deezer.
        core_title = (mb.get("title") if mb else None) or (dz.get("title") if dz else None) or (dc.get("title") if dc else None)
        core_artist = (mb.get("artist") if mb else None) or (dz.get("artist") if dz else None) or (dc.get("artist") if dc else None)
        core_artists = (mb.get("artists") if mb and mb.get("artists") else None) or (dz.get("artists") if dz and dz.get("artists") else None) or (dc.get("artists") if dc else None)

        fname_stem = Path(song.get("audio", {}).get("filename") or "").stem
        is_placeholder_title = not current_val("title") or current_val("title") == fname_stem or str(current_val("title")).startswith("trk_")

        if core_title and (overwrite or is_placeholder_title):
            patch["title"] = core_title
        if core_artist and (overwrite or is_placeholder_title or not current_val("artist")):
            patch["artist"] = core_artist
        if core_artists and (overwrite or is_placeholder_title or not current_val("artists")):
            patch["artists"] = core_artists
            if "artist" not in patch:
                patch["artist"] = ", ".join(core_artists)

        # Album info: prefer MusicBrainz's curated non-compilation Album release when available,
        # falling back to Deezer's album. Never mix a compilation's track number with a studio album title.
        mb_album = (mb or {}).get("album")
        dz_album = (dz or {}).get("album")
        dc_album = (dc or {}).get("album")
        album_val = mb_album or dz_album or dc_album
        album_artist_val = (mb or {}).get("artist") or (dz or {}).get("album_artist") or (dc or {}).get("artist")
        if dz_album and not mb_album:
            album_artist_val = (dz or {}).get("album_artist") or album_artist_val

        if should_set_scalar("album", album_val):
            patch["album"] = album_val
        if should_set_scalar("album_artist", album_artist_val):
            patch["album_artist"] = album_artist_val

        # Track/disc positions are only consistent if Deezer's track came from the same album
        # (or if only Deezer matched and album came from Deezer).
        dz_album_matches = bool(dz_album and album_val and text_similarity(dz_album, album_val) >= 0.85)
        dc_album_matches = bool(dc_album and album_val and text_similarity(dc_album, album_val) >= 0.85)
        dz_track = (dz or {}).get("track_number") if (dz_album_matches or not mb_album) else None
        dz_disc = (dz or {}).get("disc_number") if (dz_album_matches or not mb_album) else None
        if dz_track is None and (dc_album_matches or not (mb_album or dz_album)):
            dz_track = (dc or {}).get("track_number")
        if dz_disc is None and (dc_album_matches or not (mb_album or dz_album)):
            dz_disc = (dc or {}).get("disc_number")
        if should_set_scalar("track_number", dz_track):
            patch["track_number"] = dz_track
        if should_set_scalar("disc_number", dz_disc):
            patch["disc_number"] = dz_disc

        # Genres: prefer MusicBrainz genres when present; fall back to Deezer's album genres
        # (used directly on Deezer-only searches and when MusicBrainz has none).
        # Upgrade if current genres are empty or only YouTube's generic "Music".
        mb_genres = (mb or {}).get("genres") or []
        dz_genres = (dz or {}).get("genres") or []
        dc_genres = (dc or {}).get("genres") or []
        genres_val = mb_genres or dz_genres or dc_genres
        cur_genres = [str(g).lower() for g in (current_val("genres") or [])]
        if genres_val and (overwrite or not cur_genres or set(cur_genres) == {"music"}):
            patch["genres"] = genres_val

        # Release date: prefer MusicBrainz canonical release / first-release date, else Deezer.
        release_date = (mb or {}).get("release_date") or (dz or {}).get("release_date") or (dc or {}).get("release_date")
        upload_date = (song.get("source") or {}).get("upload_date")
        cur_release = current_val("release_date")
        if release_date and (overwrite or not cur_release or cur_release == upload_date):
            patch["release_date"] = release_date  # apply_song_patch also derives `year`.

        bpm = (dz or {}).get("bpm")
        if should_set_scalar("bpm", bpm):
            patch["bpm"] = bpm

        isrc = (dz or {}).get("isrc") or (mb or {}).get("isrc") or None
        if isrc and (overwrite or not current_val("isrc")):
            patch["isrc"] = isrc

        ext_ids: dict[str, Any] = {}
        ext_ids.update((mb or {}).get("external_ids") or {})
        ext_ids.update((dc or {}).get("external_ids") or {})
        dz_ext = dict((dz or {}).get("external_ids") or {})
        # Only link deezer_album ID when Deezer's album matches the album we stored.
        if dz_ext.get("deezer_album") and not (dz_album_matches or not mb_album):
            dz_ext.pop("deezer_album", None)
        ext_ids.update(dz_ext)
        if ext_ids:
            patch["external_ids"] = ext_ids

        if (dz or {}).get("extra"):
            patch["extra"] = dz["extra"]

        cover_url = (dz or {}).get("cover_url") or (dc or {}).get("cover_url")
        return patch, cover_url
