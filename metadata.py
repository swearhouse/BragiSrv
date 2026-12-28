"""Canonical metadata structures (JSON documents) for songs, playlists, and catalog.

Design goals:
- Self-describing, versioned JSON that any external audio player can read without
  a database or Python dependency.
- Open/extensible: every document has an `extra` object for custom keys, and
  unknown top-level keys are preserved on round-trip writes.
- Playlists reference songs by immutable `id` (many-to-many: a song can appear in
  any number of playlists, at different positions in each).
- All relative paths in song documents (`audio.path`, `artwork.path`) are POSIX
  paths relative to the music share root (MUSIC_DIR).
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SONG_KIND = "song"
PLAYLIST_KIND = "playlist"
CATALOG_KIND = "catalog"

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

META_DIR_NAME = ".bragisrv"
PLAYLISTS_DIR_NAME = "playlists"
CATALOG_FILENAME = "bragi-catalog.json"

# ISO-8601 UTC strings like "2026-12-28T17:05:00Z"
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_to_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected ISO timestamp string or null, got {type(value).__name__}")
    return value.strip() or None


def normalize_upload_date(value: Any) -> str | None:
    """Convert yt-dlp YYYYMMDD or YYYY or ISO date into YYYY-MM-DD / YYYY."""
    if not value:
        return None
    s = str(value).strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{4}", s):
        return s
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ]", s)
    if m:
        return m.group(1)
    return s


def year_from_date(value: str | None) -> int | None:
    if not value:
        return None
    m = re.match(r"^(\d{4})", str(value).strip())
    if m:
        try:
            y = int(m.group(1))
            if 1000 <= y <= 3000:
                return y
        except ValueError:
            pass
    return None


def deep_merge(base: Any, patch: Any) -> Any:
    """Recursively merge dicts; other values (including lists) are replaced.

    Unknown keys in `base` are preserved unless explicitly overwritten in `patch`.
    """
    if isinstance(base, dict) and isinstance(patch, dict):
        merged = dict(base)
        for key, val in patch.items():
            if key in merged:
                merged[key] = deep_merge(merged[key], val)
            else:
                merged[key] = val
        return merged
    return patch


def new_id() -> str:
    return str(uuid.uuid4())


def new_song_document(rel_path: str, title: str | None = None, date_added: str | None = None) -> dict[str, Any]:
    rel_posix = Path(rel_path).as_posix()
    filename = Path(rel_path).name
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "mp3"
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SONG_KIND,
        "id": new_id(),
        "title": title or Path(filename).stem,
        "artist": None,
        "artists": [],
        "album": None,
        "album_artist": None,
        "track_number": None,
        "disc_number": None,
        "genres": [],
        "tags": [],
        "mood": [],
        "year": None,
        "release_date": None,
        "bpm": None,
        "musical_key": None,
        "language": None,
        "isrc": None,
        "external_ids": {},
        "credits": {},
        "lyrics": {
            "plain": None,
            "synced": None,
        },
        "audio": {
            "path": rel_posix,
            "filename": filename,
            "container": ext,
            "codec": ext,
            "duration": None,
            "bitrate": None,
            "sample_rate": None,
            "channels": None,
            "size_bytes": 0,
            "lossless": ext in ("flac", "wav", "alac", "aiff"),
            "mtime": 0.0,
            "replaygain_track_gain_db": None,
        },
        "artwork": {
            "embedded": False,
            "mime_type": None,
            "path": None,
        },
        "playback": {
            "trim_start_ms": 0,
            "trim_end_ms": None,
        },
        "source": {
            "provider": None,
            "id": None,
            "url": None,
            "title": None,
            "channel": None,
            "channel_id": None,
            "channel_url": None,
            "upload_date": None,
            "duration": None,
            "description": None,
            "thumbnail_url": None,
            "tags": [],
            "categories": [],
        },
        "library": {
            "date_added": date_added or utc_now_iso(),
            "rating": None,
            "favorite": False,
            "matched": False,
            "enrich_ignored": False,
            "matched_at": None,
            "match_sources": [],
            "play_count": 0,
            "skip_count": 0,
            "last_played_at": None,
            "notes": None,
        },
        "extra": {},
    }


def new_playlist_document(
    name: str,
    description: str | None = None,
    tags: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": PLAYLIST_KIND,
        "id": new_id(),
        "name": name,
        "description": description,
        "tags": list(tags or []),
        "cover_art": {
            "song_id": None,
            "path": None,
            "url": None,
        },
        "smart": None,
        "created_at": now,
        "updated_at": now,
        "tracks": [],
        "extra": dict(extra or {}),
    }


def new_catalog_document(songs: list[dict[str, Any]], playlists: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": CATALOG_KIND,
        "generated_at": utc_now_iso(),
        "songs": songs,
        "playlists": playlists,
    }


# --------------------------------------------------------------- sidecar I/O


def write_atomic_json(path: Path, data: dict[str, Any] | list[Any]) -> None:
    """Atomically write JSON (write temp in same dir, then os.replace).

    Atomic rename prevents readers (including over NFS) from seeing half-written
    files. Retries briefly on Windows PermissionError (AV scanners / open readers).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f"{path.name}.{os.getpid()}.{threading_id()}.{int(time.time() * 1000)}.tmp"
    tmp_path = path.parent / tmp_name
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
            f.flush()
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def threading_id() -> int:
    import threading

    return threading.get_ident()


def read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        return None
    return None


# ------------------------------------------------------------- sanitization


def _as_str_or_none(val: Any, field_name: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"'{field_name}' must be a string or null.")
    s = val.strip()
    return s if s else None


def _as_str_list(val: Any, field_name: str) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        val = [val]
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValueError(f"'{field_name}' must be a list of strings.")
    out: list[str] = []
    for item in val:
        s = item.strip()
        if s and s not in out:
            out.append(s)
    return out


def _as_int_or_none(val: Any, field_name: str, minimum: int | None = None, maximum: int | None = None) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"'{field_name}' must be a number or null.")
    iv = int(val)
    if minimum is not None and iv < minimum:
        raise ValueError(f"'{field_name}' must be >= {minimum}.")
    if maximum is not None and iv > maximum:
        raise ValueError(f"'{field_name}' must be <= {maximum}.")
    return iv


def _as_num_or_none(val: Any, field_name: str) -> int | float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"'{field_name}' must be a number or null.")
    return val


def _require_dict(val: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ValueError(f"'{field_name}' must be a JSON object.")
    return val


# Fields a caller may update on a song. Path identity is protected separately.
SONG_PATCHABLE_SCALARS = {
    "title",
    "artist",
    "album",
    "album_artist",
    "year",
    "release_date",
    "bpm",
    "musical_key",
    "language",
    "isrc",
}
SONG_PATCHABLE_LISTS = {"artists", "genres", "tags", "mood"}
SONG_PROTECTED_KEYS = {"id", "kind", "schema_version"}


def apply_song_patch(doc: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and apply a partial song update while preserving unknown fields.

    - `extra` and object sections (`library`, `playback`, `external_ids`, `credits`,
      `lyrics`, `artwork`, `source`) are deep-merged.
    - Unknown top-level keys in `patch` are also accepted/preserved (forward compatibility),
      except protected identity keys (`id`, `kind`, `schema_version`).
    - `audio.path` and `audio.filename` cannot be changed via PATCH.
    """
    _require_dict(patch, "patch")
    result = deepcopy_dict(doc)

    for key, val in patch.items():
        if key in SONG_PROTECTED_KEYS:
            continue

        if key in SONG_PATCHABLE_LISTS:
            result[key] = _as_str_list(val, key)
        elif key == "title":
            s = _as_str_or_none(val, key)
            if not s:
                raise ValueError("'title' cannot be empty.")
            result[key] = s
        elif key in ("artist", "album", "album_artist", "musical_key", "language", "isrc"):
            result[key] = _as_str_or_none(val, key)
        elif key == "year":
            result[key] = _as_int_or_none(val, key, 1000, 3000)
        elif key == "release_date":
            s = _as_str_or_none(val, key)
            result["release_date"] = normalize_upload_date(s) if s else None
            result["year"] = year_from_date(result["release_date"]) or result.get("year")
        elif key == "bpm":
            result[key] = _as_num_or_none(val, key)
        elif key in ("external_ids", "credits", "extra"):
            result[key] = deep_merge(result.get(key) or {}, _require_dict(val, key))
        elif key == "lyrics":
            sub = _require_dict(val, key)
            merged = deep_merge(result.get("lyrics") or {}, sub)
            if merged.get("plain") is not None and not isinstance(merged["plain"], str):
                raise ValueError("'lyrics.plain' must be a string or null.")
            if merged.get("synced") is not None:
                synced = merged["synced"]
                if not isinstance(synced, list):
                    raise ValueError("'lyrics.synced' must be a list of {time_ms, text} objects or null.")
                cleaned_synced = []
                for item in synced:
                    if not isinstance(item, dict) or "time_ms" not in item or "text" not in item:
                        raise ValueError("Each synced lyric item needs 'time_ms' and 'text'.")
                    cleaned = dict(item)
                    cleaned["time_ms"] = _as_int_or_none(item["time_ms"], "lyrics.synced[].time_ms", 0)
                    cleaned["text"] = str(item["text"])
                    cleaned_synced.append(cleaned)
                merged["synced"] = cleaned_synced
            result["lyrics"] = merged
        elif key == "artwork":
            sub = _require_dict(val, key)
            merged = deep_merge(result.get("artwork") or {}, sub)
            if "embedded" in merged and not isinstance(merged["embedded"], bool):
                raise ValueError("'artwork.embedded' must be a boolean.")
            result["artwork"] = merged
        elif key == "playback":
            sub = _require_dict(val, key)
            start = _as_int_or_none(sub.get("trim_start_ms", result["playback"].get("trim_start_ms", 0)), "playback.trim_start_ms", 0)
            end_raw = sub.get("trim_end_ms", result["playback"].get("trim_end_ms"))
            end = _as_int_or_none(end_raw, "playback.trim_end_ms", 0)
            if end is not None and start is not None and end < start:
                raise ValueError("'playback.trim_end_ms' must be greater than or equal to trim_start_ms.")
            merged = deep_merge(result.get("playback") or {}, sub)
            merged["trim_start_ms"] = start or 0
            merged["trim_end_ms"] = end
            result["playback"] = merged
        elif key == "library":
            sub = _require_dict(val, key)
            merged = dict(result.get("library") or {})
            for lk, lv in sub.items():
                if lk == "rating":
                    merged["rating"] = _as_int_or_none(lv, "library.rating", 1, 5)
                elif lk in ("favorite", "matched", "enrich_ignored"):
                    if not isinstance(lv, bool):
                        raise ValueError(f"'library.{lk}' must be a boolean.")
                    merged[lk] = lv
                    if lk == "matched" and not lv:
                        if "matched_at" not in sub:
                            merged["matched_at"] = None
                        if "match_sources" not in sub:
                            merged["match_sources"] = []
                elif lk == "match_sources":
                    merged["match_sources"] = _as_str_list(lv, "library.match_sources")
                elif lk in ("play_count", "skip_count"):
                    merged[lk] = _as_int_or_none(lv, f"library.{lk}", 0) or 0
                elif lk in ("date_added", "last_played_at"):
                    merged[lk] = iso_or_none(lv)
                elif lk == "notes":
                    merged["notes"] = lv if lv is None or isinstance(lv, str) else str(lv)
                else:
                    # Allow extra custom keys inside library without breaking schema
                    merged[lk] = lv
            result["library"] = merged
        elif key == "audio":
            # Protect path identity; allow non-path audio metadata fields.
            sub = _require_dict(val, key)
            sub = {k: v for k, v in sub.items() if k not in ("path", "filename")}
            result["audio"] = deep_merge(result.get("audio") or {}, sub)
        elif key == "source":
            sub = _require_dict(val, key)
            result["source"] = deep_merge(result.get("source") or {}, sub)
        else:
            # Forward-compatible unknown top-level fields are preserved as-is.
            result[key] = val

    # Keep `artist` (display string) and `artists` (list) consistent when one is patched.
    if "artists" in patch and "artist" not in patch:
        result["artist"] = ", ".join(result["artists"]) if result["artists"] else None
    elif "artist" in patch and "artists" not in patch:
        result["artists"] = [result["artist"]] if result["artist"] else []
    elif result.get("artist") and not result.get("artists"):
        result["artists"] = [result["artist"]]
    elif result.get("artists") and not result.get("artist"):
        result["artist"] = ", ".join(result["artists"])

    return result


def deepcopy_dict(data: dict[str, Any]) -> dict[str, Any]:
    import copy

    return copy.deepcopy(data)


# --------------------------------------------------------------- YouTube map

COMMON_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:official\s+(?:music\s+)?video|official\s+audio|music\s+video|lyric\s+video|lyrics|audio|video)[\)\]]\s*$",
    re.IGNORECASE,
)


def clean_song_title(title: str) -> str:
    """Strip common trailing YouTube boilerplate like '(Official Music Video)'."""
    cleaned = title.strip()
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = COMMON_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned or title.strip()


def clean_uploader(uploader: str | None) -> str | None:
    if not uploader:
        return None
    u = uploader.strip()
    if u.endswith(" - Topic"):
        u = u[: -len(" - Topic")].strip()
    return u or None


def extract_source_fields(yt_info: dict[str, Any] | None) -> dict[str, Any]:
    """Extract the `source` block from a yt-dlp info_dict (or {})."""
    base = new_song_document("dummy.mp3")["source"]
    if not yt_info:
        return base
    extractor = str(yt_info.get("extractor_key") or yt_info.get("extractor") or "youtube").lower()
    uploader = yt_info.get("channel") or yt_info.get("uploader")
    upload_date = normalize_upload_date(yt_info.get("upload_date"))
    web_url = yt_info.get("webpage_url") or yt_info.get("original_url")
    if not isinstance(web_url, str) or not web_url.startswith("http"):
        web_url = None
    base.update(
        {
            "provider": "youtube" if "youtube" in extractor else extractor,
            "id": yt_info.get("id"),
            "url": web_url,
            "title": yt_info.get("title"),
            "channel": uploader,
            "channel_id": yt_info.get("channel_id") or yt_info.get("uploader_id"),
            "channel_url": yt_info.get("channel_url") or yt_info.get("uploader_url"),
            "upload_date": upload_date,
            "duration": yt_info.get("duration"),
            "description": yt_info.get("description"),
            "thumbnail_url": yt_info.get("thumbnail"),
            "tags": [str(t) for t in (yt_info.get("tags") or []) if isinstance(t, str)],
            "categories": [str(c) for c in (yt_info.get("categories") or []) if isinstance(c, str)],
        }
    )
    if not base["url"] and base["id"] and base["provider"] == "youtube":
        base["url"] = f"https://www.youtube.com/watch?v={base['id']}"
    return base


def derive_title_and_artist(yt_info: dict[str, Any], fallback_title: str) -> tuple[str, str | None, list[str]]:
    """Derive clean title, artist, and artists list from a yt-dlp info_dict."""
    track = yt_info.get("track") if isinstance(yt_info.get("track"), str) else None
    yt_artist = yt_info.get("artist") if isinstance(yt_info.get("artist"), str) else None
    yt_artists = [a for a in (yt_info.get("artists") or []) if isinstance(a, str) and a.strip()]

    if track:
        title = clean_song_title(track)
        artist = yt_artist or clean_uploader(yt_info.get("uploader") or yt_info.get("channel"))
        artists = yt_artists or ([artist] if artist else [])
        return title, artist, artists

    raw_title = yt_info.get("title") if isinstance(yt_info.get("title"), str) else fallback_title
    if " - " in raw_title:
        left, right = raw_title.split(" - ", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            artist = yt_artist or left
            artists = yt_artists or [artist]
            return clean_song_title(right), artist, artists

    artist = yt_artist or clean_uploader(yt_info.get("uploader") or yt_info.get("channel"))
    artists = yt_artists or ([artist] if artist else [])
    return clean_song_title(raw_title), artist, artists
