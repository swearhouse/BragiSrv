"""File-backed music library and playlist store (sidecars + catalog on the share).

Storage layout on the music share (MUSIC_DIR):
  <audio file>                   e.g. "Artist - Title.mp3"
  <audio file>.json              Sidecar song document (kind="song"), e.g. "Artist - Title.mp3.json"
  bragi-catalog.json             Derived all-in-one snapshot (kind="catalog"), atomically rewritten
  .bragisrv/
    playlists/
      <playlist_id>.json         Playlist documents (kind="playlist"), referencing song IDs

Why files instead of SQLite on the share?
- SQLite locking over NFS/SMB is unreliable when accessed by more than one machine/process.
- Plain JSON files use atomic rename (write temp + os.replace), so concurrent readers never
  see half-written files and another app can read everything with a standard JSON parser.
- Sidecars travel with the audio files when copied to another folder, drive, or player app.
"""

from __future__ import annotations

import copy
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from metadata import (
    AUDIO_EXTENSIONS,
    CATALOG_FILENAME,
    META_DIR_NAME,
    PLAYLISTS_DIR_NAME,
    PLAYLIST_KIND,
    SCHEMA_VERSION,
    SONG_KIND,
    apply_song_patch,
    deep_merge,
    deepcopy_dict,
    derive_title_and_artist,
    epoch_to_iso,
    extract_source_fields,
    iso_or_none,
    new_catalog_document,
    new_playlist_document,
    new_song_document,
    read_json_safe,
    utc_now_iso,
    write_atomic_json,
)
from tags_io import embed_artwork, read_artwork, read_tags_and_audio, write_tags

IGNORED_WALK_DIRS = {"@eadir", "#recycle", "lost+found"}


class LibraryNotFoundError(Exception):
    """Raised when a requested song or playlist ID does not exist."""


class ScanInProgressError(Exception):
    """Raised when a library scan is requested while one is already running."""


class LibraryStore:
    def __init__(self, music_dir: Path, write_sidecars: bool = True, sync_id3: bool = True) -> None:
        self.music_dir = Path(music_dir).expanduser().resolve()
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir = self.music_dir / META_DIR_NAME
        self.playlists_dir = self.meta_dir / PLAYLISTS_DIR_NAME
        self.catalog_path = self.music_dir / CATALOG_FILENAME

        self.write_sidecars = write_sidecars
        self.sync_id3 = sync_id3

        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()

        self._songs: dict[str, dict[str, Any]] = {}
        self._song_by_path: dict[str, str] = {}
        self._sidecar_sigs: dict[str, tuple[int, int]] = {}
        self._local_write_ts: dict[str, float] = {}

        self._playlists: dict[str, dict[str, Any]] = {}
        self._playlist_paths: dict[str, Path] = {}
        self._playlist_mtime_ns: dict[str, int] = {}

        self._catalog_doc: dict[str, Any] = new_catalog_document([], [])
        self._catalog_signature: str | None = None
        self._last_scan_at: str | None = None
        self._scanning = False
        self._last_scan_stats: dict[str, Any] = {}

    # ------------------------------------------------------------ file utils

    def sidecar_path(self, audio_full_path: Path) -> Path:
        return audio_full_path.parent / (audio_full_path.name + ".json")

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _rel_path(self, full_path: Path) -> str | None:
        base = os.path.abspath(str(self.music_dir))
        full = os.path.abspath(str(full_path))
        rel = os.path.relpath(full, base)
        if rel == "." or rel.startswith("..") or os.path.isabs(rel):
            return None
        return Path(rel).as_posix()

    def _walk_audio_files(self) -> list[Path]:
        results: list[Path] = []
        if not self.music_dir.exists():
            return results
        for dirpath, dirnames, filenames in os.walk(self.music_dir):
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".") and d.lower() not in IGNORED_WALK_DIRS
            )
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                if os.path.splitext(name)[1].lower() in AUDIO_EXTENSIONS:
                    results.append(Path(dirpath) / name)
        return results

    # --------------------------------------------------------------- scan

    def scan(
        self,
        import_id3: bool = True,
        write_missing_sidecars: bool | None = None,
        reload_tags: bool = False,
    ) -> dict[str, Any]:
        """Scan the share for audio files and playlists; reconcile sidecars and catalog.

        - Creates sidecar JSONs (importing embedded ID3 tags on first discovery).
        - Preserves existing sidecar fields and all unknown/custom keys.
        - Detects external sidecar edits via mtime.
        - Idempotent: re-running without changes does not rewrite files.
        """
        if not self._scan_lock.acquire(blocking=False):
            raise ScanInProgressError("A library scan is already in progress.")

        scan_started = time.time()
        with self._lock:
            self._scanning = True

        if write_missing_sidecars is None:
            write_missing_sidecars = self.write_sidecars

        try:
            audio_files = self._walk_audio_files()

            # Index all sidecar files on disk for orphan (rename) matching.
            sidecars_on_disk: dict[str, Path] = {}
            for dirpath, dirnames, filenames in os.walk(self.music_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in IGNORED_WALK_DIRS]
                for fn in filenames:
                    if fn.endswith(".json") and not fn.endswith(".tmp"):
                        p = Path(dirpath) / fn
                        audio_name = fn[:-5]
                        if not (Path(dirpath) / audio_name).exists():
                            sidecars_on_disk[str(p)] = p

            claimed_sidecars: set[str] = set()
            new_songs: dict[str, dict[str, Any]] = {}
            new_by_path: dict[str, str] = {}
            new_sigs: dict[str, tuple[int, int]] = {}
            used_ids: set[str] = set()
            with self._lock:
                local_ts_snapshot = dict(self._local_write_ts)
                existing_songs = dict(self._songs)
                existing_by_path = dict(self._song_by_path)
                existing_sigs = dict(self._sidecar_sigs)

            stats = {"songs": 0, "sidecars_created": 0, "sidecars_updated": 0, "imported_from_tags": 0}

            for audio_path in audio_files:
                rel = self._rel_path(audio_path)
                if not rel:
                    continue
                try:
                    st = audio_path.stat()
                except OSError:
                    continue

                sc_path = self.sidecar_path(audio_path)
                sc_key = str(sc_path)
                claimed_sidecars.add(sc_key)

                existing_id = existing_by_path.get(rel)
                sc_sig = self._file_sig(sc_path)
                sc_mtime = sc_sig[0] if sc_sig is not None else None

                # Fast path: sidecar unchanged (mtime + size signature) and audio file stats unchanged.
                if (
                    not reload_tags
                    and existing_id is not None
                    and sc_sig is not None
                    and existing_sigs.get(existing_id) == sc_sig
                ):
                    cached_doc = existing_songs.get(existing_id)
                    if cached_doc is not None:
                        audio_info = cached_doc["audio"]
                        if audio_info.get("size_bytes") == st.st_size and abs(audio_info.get("mtime", 0) - st.st_mtime) < 0.01:
                            doc = cached_doc
                            new_songs[doc["id"]] = doc
                            new_by_path[rel] = doc["id"]
                            new_sigs[doc["id"]] = sc_sig
                            used_ids.add(doc["id"])
                            stats["songs"] += 1
                            continue

                doc: dict[str, Any] | None = None
                sidecar_was_valid = False
                sidecar_had_matched_key = False
                orphan_moved = False
                if sc_mtime is not None:
                    loaded = read_json_safe(sc_path)
                    if loaded and loaded.get("kind", SONG_KIND) == SONG_KIND and isinstance(loaded.get("id"), str):
                        sidecar_had_matched_key = isinstance(loaded.get("library"), dict) and "matched" in loaded["library"]
                        doc = deep_merge(new_song_document(rel), loaded)
                        sidecar_was_valid = True

                # Orphan sidecar matching (audio file renamed on the share -> preserve ID & playlists).
                if doc is None and write_missing_sidecars:
                    orphan = self._find_orphan_sidecar(audio_path, st.st_size, sidecars_on_disk, claimed_sidecars)
                    if orphan is not None:
                        loaded = read_json_safe(orphan)
                        if loaded and loaded.get("kind", SONG_KIND) == SONG_KIND and isinstance(loaded.get("id"), str):
                            sidecar_had_matched_key = isinstance(loaded.get("library"), dict) and "matched" in loaded["library"]
                            doc = deep_merge(new_song_document(rel), loaded)
                            claimed_sidecars.add(str(orphan))
                            try:
                                os.replace(orphan, sc_path)
                                sidecar_was_valid = True
                                orphan_moved = True
                            except OSError:
                                pass

                is_new_doc = doc is None
                if doc is None:
                    doc = new_song_document(rel, date_added=epoch_to_iso(st.st_mtime))

                # Populate tags from ID3 for new sidecars, or when reload_tags explicitly requested.
                if is_new_doc or reload_tags:
                    if import_id3:
                        imported = read_tags_and_audio(audio_path)
                        stats["imported_from_tags"] += 1
                        if is_new_doc:
                            doc = apply_song_patch(doc, self._to_patch_from_import(imported))
                        else:
                            # reload_tags: overlay embedded tags without losing custom/extra fields.
                            doc = self._overlay_import(doc, imported)

                before_facts = (doc["audio"].get("size_bytes"), doc["audio"].get("mtime"), doc["audio"].get("filename"))
                self._refresh_audio_facts(doc, audio_path, st)
                facts_changed = before_facts != (
                    doc["audio"].get("size_bytes"),
                    doc["audio"].get("mtime"),
                    doc["audio"].get("filename"),
                )

                # Ensure unique song ID across the library (e.g. copied audio + sidecar files).
                id_regenerated = False
                if doc["id"] in used_ids:
                    doc["id"] = new_song_document(rel)["id"]
                    id_regenerated = True
                used_ids.add(doc["id"])

                matched_backfilled = False if sidecar_had_matched_key else self._sync_matched_from_provenance(doc)
                dirty = (not sidecar_was_valid) or reload_tags or orphan_moved or facts_changed or id_regenerated or matched_backfilled

                if write_missing_sidecars and (dirty or is_new_doc or sc_mtime is None):
                    try:
                        write_atomic_json(sc_path, doc)
                        stats["sidecars_created" if is_new_doc else "sidecars_updated"] += 1
                    except OSError:
                        pass

                final_sc_sig = self._file_sig(sc_path)

                # If a local API update happened while this scan was running, don't clobber it.
                prev_write = local_ts_snapshot.get(doc["id"], 0)
                if existing_id is not None and existing_id == doc["id"] and prev_write > scan_started:
                    doc = existing_songs[existing_id]
                    final_sc_sig = existing_sigs.get(existing_id, final_sc_sig)

                new_songs[doc["id"]] = doc
                new_by_path[rel] = doc["id"]
                if final_sc_sig is not None:
                    new_sigs[doc["id"]] = final_sc_sig
                stats["songs"] += 1

            # Playlists
            new_playlists: dict[str, dict[str, Any]] = {}
            new_playlist_paths: dict[str, Path] = {}
            new_playlist_mtimes: dict[str, int] = {}
            self.playlists_dir.mkdir(parents=True, exist_ok=True)

            with self._lock:
                existing_playlists = dict(self._playlists)
                existing_pl_paths = dict(self._playlist_paths)
                existing_pl_mtimes = dict(self._playlist_mtime_ns)

            for pf in sorted(self.playlists_dir.glob("*.json")):
                if pf.name.endswith(".tmp"):
                    continue
                try:
                    pf_mtime = pf.stat().st_mtime_ns
                except OSError:
                    continue

                pf_key = str(pf)
                cached_pl = None
                for pid, ppath in existing_pl_paths.items():
                    if str(ppath) == pf_key and existing_pl_mtimes.get(pid) == pf_mtime:
                        cached_pl = existing_playlists.get(pid)
                        break

                pl: dict[str, Any] | None = None
                if cached_pl is not None:
                    pl = cached_pl
                else:
                    loaded = read_json_safe(pf)
                    if loaded and loaded.get("kind", PLAYLIST_KIND) == PLAYLIST_KIND and isinstance(loaded.get("name"), str):
                        pl = self._normalize_playlist_doc(loaded)

                if pl is None:
                    continue

                new_playlists[pl["id"]] = pl
                new_playlist_paths[pl["id"]] = pf
                new_playlist_mtimes[pl["id"]] = pf_mtime

            with self._lock:
                # Preserve downloads that completed while this scan was walking the filesystem.
                for sid, doc in self._songs.items():
                    ts = self._local_write_ts.get(sid, 0)
                    path = doc["audio"]["path"]
                    if ts > scan_started and path not in new_by_path and sid not in new_songs:
                        new_songs[sid] = doc
                        new_by_path[path] = sid
                        sig_val = self._sidecar_sigs.get(sid)
                        if sig_val is not None:
                            new_sigs[sid] = sig_val

                self._songs = new_songs
                self._song_by_path = new_by_path
                self._sidecar_sigs = new_sigs
                self._playlists = new_playlists
                self._playlist_paths = new_playlist_paths
                self._playlist_mtime_ns = new_playlist_mtimes
                self._last_scan_at = utc_now_iso()
                stats["playlists"] = len(self._playlists)
                stats["scanned_at"] = self._last_scan_at
                self._last_scan_stats = stats

            self.refresh_catalog()
            return stats
        finally:
            with self._lock:
                self._scanning = False
            self._scan_lock.release()

    def _find_orphan_sidecar(
        self,
        audio_path: Path,
        size_bytes: int,
        orphans: dict[str, Path],
        claimed: set[str],
    ) -> Path | None:
        stem_matches = []
        size_mtime_matches = []
        try:
            cur_mtime = audio_path.stat().st_mtime
        except OSError:
            cur_mtime = 0.0

        for key, p in orphans.items():
            if key in claimed:
                continue
            # Must belong to an audio file that no longer exists.
            orphan_audio = p.parent / p.name[:-5]
            if orphan_audio.exists():
                continue
            if p.parent != audio_path.parent:
                continue

            # 1) Same stem in same folder (e.g. Song.m4a -> Song.mp3).
            if orphan_audio.stem == audio_path.stem:
                stem_matches.append(p)
                continue

            # 2) Rename to a new name: exact byte size + close mtime (mv/os.replace preserves mtime).
            meta = read_json_safe(p) or {}
            info = meta.get("audio") or {}
            old_size = info.get("size_bytes")
            old_mtime = info.get("mtime")
            if old_size == size_bytes and isinstance(old_mtime, (int, float)) and abs(old_mtime - cur_mtime) < 10:
                size_mtime_matches.append(p)

        if len(stem_matches) == 1:
            return stem_matches[0]
        if len(size_mtime_matches) == 1:
            return size_mtime_matches[0]
        return None

    @staticmethod
    def _to_patch_from_import(imported: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in imported.items() if v not in (None, {}, [])}

    def _overlay_import(self, doc: dict[str, Any], imported: dict[str, Any]) -> dict[str, Any]:
        out = deepcopy_dict(doc)
        patch = self._to_patch_from_import(imported)
        # Do not overwrite custom `extra` comment wholesale on reload.
        for k, v in patch.items():
            out[k] = deep_merge(out[k], v) if isinstance(v, dict) else v
        return out

    def _refresh_audio_facts(self, doc: dict[str, Any], audio_path: Path, st: os.stat_result | None = None) -> None:
        try:
            if st is None:
                st = audio_path.stat()
        except OSError:
            return
        rel_name = audio_path.name
        ext = rel_name.rsplit(".", 1)[-1].lower() if "." in rel_name else "mp3"
        rel = audio_path.relative_to(self.music_dir).as_posix()
        audio = doc.setdefault("audio", {})
        audio["path"] = rel
        audio["filename"] = rel_name
        audio["size_bytes"] = st.st_size
        audio["mtime"] = round(st.st_mtime, 3)
        audio["container"] = ext
        audio["codec"] = audio.get("codec") or ext
        if audio.get("duration") is None:
            src_dur = (doc.get("source") or {}).get("duration")
            if isinstance(src_dur, (int, float)):
                audio["duration"] = float(src_dur)

    def _normalize_playlist_doc(self, loaded: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        base = new_playlist_document(str(loaded.get("name") or "Untitled"))
        base["tracks"] = []
        pl = deep_merge(base, loaded)
        pl["kind"] = PLAYLIST_KIND
        pl["schema_version"] = SCHEMA_VERSION
        if not pl.get("id"):
            from metadata import new_id

            pl["id"] = new_id()

        raw_tracks = loaded.get("tracks") or []
        tracks: list[dict[str, Any]] = []
        for i, item in enumerate(raw_tracks):
            if isinstance(item, str):
                # Shorthand supported for hand-written JSON: "tracks": ["song-id-1", ...]
                entry = {"song_id": item}
            elif isinstance(item, dict) and isinstance(item.get("song_id"), str):
                entry = item
            else:
                continue
            full_entry = deep_merge(
                {"song_id": entry["song_id"], "position": i, "added_at": now, "notes": None, "extra": {}},
                entry,
            )
            full_entry["position"] = i
            tracks.append(full_entry)
        pl["tracks"] = tracks
        return pl

    # ------------------------------------------------------------- persistence

    def _persist_song_locked(self, doc: dict[str, Any], sync_id3: bool = False) -> None:
        audio_path = self.music_dir / Path(doc["audio"]["path"])
        if sync_id3 and self.sync_id3:
            write_tags(audio_path, doc)
        self._refresh_audio_facts(doc, audio_path)
        if self.write_sidecars:
            sc = self.sidecar_path(audio_path)
            write_atomic_json(sc, doc)
            sig = self._file_sig(sc)
            if sig is not None:
                self._sidecar_sigs[doc["id"]] = sig
            else:
                self._sidecar_sigs.pop(doc["id"], None)
        self._songs[doc["id"]] = doc
        self._song_by_path[doc["audio"]["path"]] = doc["id"]
        self._local_write_ts[doc["id"]] = time.time()

    def _persist_playlist_locked(self, pl: dict[str, Any], touch: bool = True) -> None:
        if touch:
            pl["updated_at"] = utc_now_iso()
        path = self._playlist_paths.get(pl["id"], self.playlists_dir / f"{pl['id']}.json")
        write_atomic_json(path, pl)
        self._playlist_paths[pl["id"]] = path
        try:
            self._playlist_mtime_ns[pl["id"]] = path.stat().st_mtime_ns
        except OSError:
            self._playlist_mtime_ns.pop(pl["id"], None)
        self._playlists[pl["id"]] = pl

    def refresh_catalog(self, force: bool = False) -> dict[str, Any]:
        """Rebuild bragi-catalog.json if its content changed (atomic write)."""
        import json as _json

        with self._lock:
            songs = sorted(
                (deepcopy_dict(s) for s in self._songs.values()),
                key=lambda s: (str(s.get("title", "")).lower(), str(s.get("artist") or "").lower(), s["id"]),
            )
            playlists = sorted(
                (deepcopy_dict(p) for p in self._playlists.values()),
                key=lambda p: (str(p.get("name", "")).lower(), p["id"]),
            )
            signature = _json.dumps({"s": songs, "p": playlists}, sort_keys=True, ensure_ascii=False)
            if not force and signature == self._catalog_signature and self.catalog_path.exists():
                return self._catalog_doc

            cat = new_catalog_document(songs, playlists)
            try:
                write_atomic_json(self.catalog_path, cat)
            except OSError:
                # Keep in-memory catalog even if share is momentarily read-only.
                pass
            self._catalog_signature = signature
            self._catalog_doc = cat
            return cat

    def get_catalog(self) -> dict[str, Any]:
        with self._lock:
            if self._catalog_signature is None:
                return self.refresh_catalog()
            return deepcopy_dict(self._catalog_doc)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "scanning": self._scanning,
                "last_scan_at": self._last_scan_at,
                "last_scan_stats": dict(self._last_scan_stats),
                "song_count": len(self._songs),
                "playlist_count": len(self._playlists),
                "music_dir": str(self.music_dir),
                "catalog_file": str(self.catalog_path),
                "playlists_dir": str(self.playlists_dir),
            }

    # ----------------------------------------------------------------- songs

    def get_song(self, song_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self._songs.get(song_id)
            if doc is None:
                raise LibraryNotFoundError(f"Song not found: {song_id}")
            return deepcopy_dict(doc)

    def get_song_by_path(self, rel_path: str) -> dict[str, Any] | None:
        with self._lock:
            sid = self._song_by_path.get(rel_path)
            if sid is None:
                return None
            return deepcopy_dict(self._songs[sid])

    def get_song_ids_for_paths(self, rel_paths: list[str]) -> dict[str, str]:
        with self._lock:
            return {p: self._song_by_path[p] for p in rel_paths if p in self._song_by_path}

    def list_songs(
        self,
        q: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        genre: str | None = None,
        tag: str | None = None,
        playlist_id: str | None = None,
        favorite: bool | None = None,
        matched: bool | None = None,
        enrich_ignored: bool | None = None,
        sort: str | None = None,
        order: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            ordered_ids: list[str] | None = None
            if playlist_id:
                pl = self._playlists.get(playlist_id)
                if pl is None:
                    raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
                ordered_ids = []
                for t in pl.get("tracks", []):
                    sid = t.get("song_id")
                    if sid in self._songs and sid not in ordered_ids:
                        ordered_ids.append(sid)

            items = [self._songs[sid] for sid in ordered_ids] if ordered_ids is not None else list(self._songs.values())

            if q:
                ql = q.lower()
                items = [
                    d for d in items
                    if ql in str(d.get("title") or "").lower()
                    or ql in str(d.get("artist") or "").lower()
                    or ql in str(d.get("album") or "").lower()
                    or ql in str(d.get("audio", {}).get("filename") or "").lower()
                    or any(ql in t.lower() for t in (d.get("tags") or []))
                    or any(ql in g.lower() for g in (d.get("genres") or []))
                ]
            if artist:
                al = artist.lower()
                items = [
                    d for d in items
                    if al in str(d.get("artist") or "").lower()
                    or any(al in str(a).lower() for a in (d.get("artists") or []))
                ]
            if album:
                bl = album.lower()
                items = [d for d in items if bl in str(d.get("album") or "").lower()]
            if genre:
                gl = genre.lower()
                items = [d for d in items if any(gl == str(g).lower() for g in (d.get("genres") or []))]
            if tag:
                tl = tag.lower()
                items = [d for d in items if any(tl == str(t).lower() for t in (d.get("tags") or []))]
            if favorite is not None:
                items = [d for d in items if bool(d.get("library", {}).get("favorite")) is favorite]
            if matched is not None:
                items = [d for d in items if bool(d.get("library", {}).get("matched")) is matched]
            if enrich_ignored is not None:
                items = [d for d in items if bool(d.get("library", {}).get("enrich_ignored")) is enrich_ignored]

            sort_key_fn = self._sort_key_for(sort)
            if sort_key_fn is not None:
                items = self._sort_items(items, sort_key_fn, (order or "asc").lower() == "desc")
            elif ordered_ids is None:
                items = self._sort_items(items, self._sort_key_for("title"), False)

            total = len(items)
            start = max(0, offset)
            end = start + limit if limit is not None and limit >= 0 else None
            page = items[start:end]
            return [deepcopy_dict(d) for d in page], total

    @staticmethod
    def _sort_key_for(sort: str | None):
        if not sort:
            return None
        s = sort.lower()
        mapping = {
            "title": lambda d: str(d.get("title") or "").lower(),
            "artist": lambda d: str(d.get("artist") or "").lower(),
            "album": lambda d: str(d.get("album") or "").lower(),
            "year": lambda d: d.get("year"),
            "duration": lambda d: d.get("audio", {}).get("duration"),
            "date_added": lambda d: d.get("library", {}).get("date_added"),
            "recent": lambda d: d.get("library", {}).get("date_added"),
            "play_count": lambda d: d.get("library", {}).get("play_count"),
            "last_played_at": lambda d: d.get("library", {}).get("last_played_at"),
            "track_number": lambda d: d.get("track_number"),
            "position": None,
        }
        return mapping.get(s)

    @staticmethod
    def _sort_items(items: list[dict[str, Any]], key_fn, desc: bool) -> list[dict[str, Any]]:
        non_null = [d for d in items if key_fn(d) is not None]
        nulls = [d for d in items if key_fn(d) is None]
        non_null.sort(key=key_fn, reverse=desc)
        return non_null + nulls

    def update_song(
        self,
        song_id: str,
        patch: dict[str, Any],
        sync_id3: bool | None = None,
        refresh_catalog: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if song_id not in self._songs:
                raise LibraryNotFoundError(f"Song not found: {song_id}")
            current = deepcopy_dict(self._songs[song_id])
            updated = apply_song_patch(current, patch)
            do_id3 = self.sync_id3 if sync_id3 is None else sync_id3
            self._persist_song_locked(updated, sync_id3=do_id3)
        if refresh_catalog:
            self.refresh_catalog()
        return deepcopy_dict(updated)

    def apply_enrichment(
        self,
        song_id: str,
        patch: dict[str, Any],
        cover_art: tuple[bytes, str] | None = None,
        provenance: dict[str, Any] | None = None,
        refresh_catalog: bool = True,
    ) -> dict[str, Any]:
        """Apply online metadata lookup results to a song (sidecar + ID3 + optional cover art)."""
        cover_embedded_now = False
        with self._lock:
            if song_id not in self._songs:
                raise LibraryNotFoundError(f"Song not found: {song_id}")
            current = deepcopy_dict(self._songs[song_id])
            updated = apply_song_patch(current, patch)

            if provenance:
                extra = updated.setdefault("extra", {})
                extra["enrichment"] = deep_merge(extra.get("enrichment") or {}, provenance)
            self._sync_matched_from_provenance(updated)

            audio_path = self.music_dir / Path(updated["audio"]["path"])
            if cover_art and audio_path.exists():
                img_bytes, mime_type = cover_art
                if embed_artwork(audio_path, img_bytes, mime_type):
                    updated["artwork"]["embedded"] = True
                    updated["artwork"]["mime_type"] = mime_type
                    cover_embedded_now = True
                else:
                    extra = updated.setdefault("extra", {})
                    enr = extra.setdefault("enrichment", {})
                    enr["cover_warning"] = "Downloaded cover art could not be embedded into the audio file."

            id3_keys = {
                "title", "artist", "artists", "album", "album_artist", "track_number",
                "disc_number", "genres", "release_date", "year", "bpm", "musical_key",
                "language", "isrc", "lyrics", "library",
            }
            do_id3_sync = cover_embedded_now or bool(set(patch) & id3_keys)
            self._persist_song_locked(updated, sync_id3=do_id3_sync)
            result = deepcopy_dict(updated)

        if refresh_catalog:
            self.refresh_catalog()
        return result

    def record_play(self, song_id: str, increment: int = 1, played_at: str | None = None) -> dict[str, Any]:
        if increment < 0 or increment > 1000:
            raise ValueError("'increment' must be between 0 and 1000.")
        with self._lock:
            if song_id not in self._songs:
                raise LibraryNotFoundError(f"Song not found: {song_id}")
            doc = deepcopy_dict(self._songs[song_id])
            lib = doc.setdefault("library", {})
            lib["play_count"] = int(lib.get("play_count") or 0) + increment
            lib["last_played_at"] = played_at or utc_now_iso()
            # Note: sidecar write without touching MP3 file bytes.
            self._persist_song_locked(doc, sync_id3=False)
        self.refresh_catalog()
        return deepcopy_dict(doc)

    def record_download(self, full_filepath: str, yt_info: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Create or update the sidecar for a file downloaded by yt-dlp."""
        p = Path(full_filepath)
        rel = self._rel_path(p)
        if not rel:
            return None

        with self._lock:
            existing_id = self._song_by_path.get(rel)
            sc = self.sidecar_path(p)

            loaded = read_json_safe(sc)
            doc: dict[str, Any]
            is_new = False
            if loaded and loaded.get("kind", SONG_KIND) == SONG_KIND and isinstance(loaded.get("id"), str):
                doc = deep_merge(new_song_document(rel), loaded)
            elif existing_id and existing_id in self._songs:
                doc = deepcopy_dict(self._songs[existing_id])
            else:
                doc = new_song_document(rel)
                is_new = True

            # Read actual post-FFmpeg tags & tech specs (duration, bitrate, codec, artwork).
            imported = read_tags_and_audio(p)
            if is_new:
                doc = apply_song_patch(doc, self._to_patch_from_import(imported))
            else:
                # Refresh technical file facts and artwork presence without overwriting user tags.
                for k in ("duration", "bitrate", "sample_rate", "channels", "codec", "lossless"):
                    if imported.get("audio", {}).get(k) is not None:
                        doc["audio"][k] = imported["audio"][k]
                if "artwork" in imported:
                    doc["artwork"].update(imported["artwork"])

            self._refresh_audio_facts(doc, p)

            if yt_info:
                doc["source"] = extract_source_fields(yt_info)
                fallback = doc.get("title") or p.stem
                yt_title, yt_artist, yt_artists = derive_title_and_artist(yt_info, fallback)

                # Prefer YouTube Music track metadata or clean title for fresh downloads;
                # never overwrite a user's custom title on an already-tagged file.
                if is_new or doc["title"] == p.stem or (existing_id is None):
                    doc["title"] = yt_title
                    if yt_artist:
                        doc["artist"] = yt_artist
                        doc["artists"] = yt_artists or [yt_artist]

                if doc.get("album") is None and yt_info.get("album"):
                    doc["album"] = yt_info.get("album")

                # Genres from YouTube Music genre/category if none present (ignore generic "Music").
                if not doc.get("genres"):
                    yt_genres = yt_info.get("genre")
                    genres = yt_genres if isinstance(yt_genres, list) else ([yt_genres] if isinstance(yt_genres, str) else [])
                    genres = [g for g in genres if g and str(g).lower() != "music"]
                    if genres:
                        doc["genres"] = [str(g) for g in genres]

            self._persist_song_locked(doc, sync_id3=False)
            return deepcopy_dict(doc)

    def replace_song_audio(
        self,
        song_id: str,
        staged_audio_path: str | Path,
        yt_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replace a song's audio file with a staged download, keeping its identity.

        Preserves song `id` (so playlist memberships stay intact), curated metadata,
        cover art, ratings/tags/play counts, and only updates the technical audio
        specs (bitrate, duration, codec, sample rate, channels, size, mtime) plus
        `source` provenance from the new download. The old file is backed up until
        the swap and sidecar write succeed, and restored on any failure.
        """
        staged = Path(staged_audio_path)
        if not staged.is_file() or staged.stat().st_size <= 0:
            raise ValueError("Downloaded audio file is missing or empty.")

        new_ext = staged.suffix.lower()
        if new_ext not in AUDIO_EXTENSIONS:
            raise ValueError(f"Unsupported audio extension '{new_ext}'.")

        with self._lock:
            current = self._songs.get(song_id)
            if current is None:
                raise LibraryNotFoundError(f"Song not found: {song_id}")

            old_doc = deepcopy_dict(current)
            old_audio_rel = old_doc["audio"]["path"]
            old_audio_path = self.music_dir / Path(old_audio_rel)
            new_audio_rel = Path(old_audio_rel).with_suffix(new_ext).as_posix()
            new_audio_path = self.music_dir / Path(new_audio_rel)

            if new_audio_rel != old_audio_rel and new_audio_path.exists():
                raise ValueError(f"Target file '{new_audio_rel}' already exists on the share; refusing to overwrite it.")

            # Preserve curated cover art before touching any files on disk.
            preserved_art: tuple[bytes, str] | None = None
            art_doc = old_doc.get("artwork") or {}
            if art_doc.get("embedded") or art_doc.get("path"):
                try:
                    preserved_art = self.get_artwork(song_id)
                except Exception:
                    preserved_art = None

            # Back up current audio + sidecar inside .bragisrv (hidden from scanner).
            backup_dir = self.meta_dir / "replace_backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_audio = backup_dir / f"{song_id[:12]}-{uuid.uuid4().hex[:8]}{old_audio_path.suffix}"
            old_sc_path = self.sidecar_path(old_audio_path)
            backup_sidecar = backup_dir / (backup_audio.name + ".json")

            has_old_file = old_audio_path.exists()
            moved_new_into_place = False
            backed_up_sidecar = False
            doc = deepcopy_dict(old_doc)

            try:
                if has_old_file:
                    os.replace(old_audio_path, backup_audio)
                if old_sc_path.exists():
                    shutil.copy2(old_sc_path, backup_sidecar)
                    backed_up_sidecar = True

                try:
                    os.replace(staged, new_audio_path)
                except OSError:
                    # Cross-filesystem fallback (staging normally sits on the share so os.replace works).
                    shutil.copy2(staged, new_audio_path)
                    try:
                        staged.unlink()
                    except OSError:
                        pass
                moved_new_into_place = True

                # Write curated metadata tags into the new audio file, and keep curated cover art.
                write_tags(new_audio_path, doc)
                if preserved_art is not None:
                    if embed_artwork(new_audio_path, preserved_art[0], preserved_art[1]):
                        doc.setdefault("artwork", {})["embedded"] = True
                        doc["artwork"]["mime_type"] = preserved_art[1]

                # Read actual technical specs (bitrate, duration, etc.) from the new audio file.
                imported = read_tags_and_audio(new_audio_path)
                for k in ("duration", "bitrate", "sample_rate", "channels", "codec", "lossless"):
                    if imported.get("audio", {}).get(k) is not None:
                        doc["audio"][k] = imported["audio"][k]
                if preserved_art is None and isinstance(imported.get("artwork"), dict):
                    doc["artwork"].update(imported["artwork"])

                if yt_info:
                    doc["source"] = extract_source_fields(yt_info)

                doc["audio"]["path"] = new_audio_rel
                doc["audio"]["filename"] = new_audio_path.name
                doc["audio"]["container"] = new_ext.lstrip(".")
                if new_audio_rel != old_audio_rel:
                    self._song_by_path.pop(old_audio_rel, None)
                self._persist_song_locked(doc, sync_id3=False)

                if new_audio_rel != old_audio_rel and old_sc_path.exists():
                    try:
                        old_sc_path.unlink()
                    except OSError:
                        pass
            except Exception:
                # Restore original audio and sidecar so a failed replacement never loses the song.
                try:
                    if moved_new_into_place and new_audio_path.exists():
                        new_audio_path.unlink()
                    if has_old_file and backup_audio.exists():
                        os.replace(backup_audio, old_audio_path)
                    if backed_up_sidecar and backup_sidecar.exists():
                        os.replace(backup_sidecar, old_sc_path)
                    self._song_by_path.pop(new_audio_rel, None)
                    if has_old_file or old_audio_rel in self._song_by_path:
                        self._song_by_path[old_audio_rel] = song_id
                    self._persist_song_locked(old_doc, sync_id3=False)
                except Exception:
                    pass
                raise
            finally:
                for tmp in (backup_audio, backup_sidecar):
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass

        self.refresh_catalog()
        return deepcopy_dict(doc)

    def get_artwork(self, song_id: str) -> tuple[bytes, str] | None:
        with self._lock:
            doc = self._songs.get(song_id)
            if doc is None:
                raise LibraryNotFoundError(f"Song not found: {song_id}")
            rel_art = (doc.get("artwork") or {}).get("path")
            audio_rel = doc["audio"]["path"]

        if rel_art:
            art_path = self.music_dir / Path(rel_art)
            try:
                rel_check = self._rel_path(art_path)
                if rel_check:
                    data = art_path.read_bytes()
                    ext = art_path.suffix.lower()
                    mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
                    return data, mime
            except OSError:
                pass

        audio_full = self.music_dir / Path(audio_rel)
        return read_artwork(audio_full)

    def delete_song_files(self, song_id: str, delete_audio: bool = False) -> dict[str, Any]:
        """Remove a song's sidecar metadata and (optionally) its audio file from the share.

        - Always removes the sidecar ``<audio>.json`` and removes the entry from the library/catalog.
        - When ``delete_audio=True``: permanently deletes the MP3/audio file from the share and
          removes the song from all playlists (keeping track positions clean).
        - If deleting the audio file fails (e.g. NFS permission denied), aborts BEFORE touching
          the sidecar so the song stays intact in the library.
        """
        warnings: list[str] = []
        audio_deleted = False
        sidecar_deleted = False
        playlists_updated = 0

        with self._lock:
            doc = self._songs.get(song_id)
            if doc is None:
                raise LibraryNotFoundError(f"Song not found: {song_id}")

            audio_path = self.music_dir / Path(doc["audio"]["path"])
            if self._rel_path(audio_path) is None:
                raise ValueError("Refusing to delete path outside music directory.")

            sc = self.sidecar_path(audio_path)

            # Delete audio first so a permission error doesn't strip metadata from a surviving file.
            if delete_audio:
                audio_path.unlink(missing_ok=True)
                audio_deleted = not audio_path.exists()

            try:
                sc.unlink(missing_ok=True)
                sidecar_deleted = not sc.exists()
            except OSError as exc:
                warnings.append(f"Audio deleted but sidecar file could not be removed: {exc}")

            self._songs.pop(song_id, None)
            self._song_by_path.pop(doc["audio"]["path"], None)
            self._sidecar_sigs.pop(song_id, None)
            self._local_write_ts.pop(song_id, None)

            # Clean playlist references when permanently deleting the song itself.
            if delete_audio:
                for pl_id, pl in list(self._playlists.items()):
                    tracks = pl.get("tracks") or []
                    filtered = [t for t in tracks if t.get("song_id") != song_id]
                    if len(filtered) != len(tracks):
                        pl_copy = deepcopy_dict(pl)
                        pl_copy["tracks"] = filtered
                        self._reindex_tracks(pl_copy)
                        self._persist_playlist_locked(pl_copy, touch=True)
                        playlists_updated += 1

        self.refresh_catalog()
        return {
            "song_id": song_id,
            "audio_deleted": audio_deleted,
            "sidecar_deleted": sidecar_deleted,
            "playlists_updated": playlists_updated,
            "warnings": warnings,
        }

    # ------------------------------------------------------------- playlists

    @staticmethod
    def _sync_matched_from_provenance(doc: dict[str, Any]) -> bool:
        """Keep library.matched in sync with extra.enrichment.status (backfills older sidecars)."""
        lib = doc.setdefault("library", {})
        enr = (doc.get("extra") or {}).get("enrichment") or {}
        changed = False
        if enr.get("status") == "matched" and not lib.get("matched"):
            lib["matched"] = True
            changed = True
        if lib.get("matched"):
            if enr.get("enriched_at") and not lib.get("matched_at"):
                lib["matched_at"] = enr["enriched_at"]
                changed = True
            srcs = enr.get("sources") or []
            if srcs and not lib.get("match_sources"):
                lib["match_sources"] = list(srcs)
                changed = True
        return changed

    @staticmethod
    def _reindex_tracks(pl: dict[str, Any]) -> None:
        for idx, t in enumerate(pl.get("tracks", [])):
            t["position"] = idx

    def _validate_song_ids_exist_locked(self, song_ids: list[str]) -> None:
        missing = [sid for sid in song_ids if sid not in self._songs]
        if missing:
            raise ValueError(f"Unknown song_id(s) (not in library): {', '.join(missing[:5])}")

    def list_playlists(self, contains_song_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            pls = sorted(self._playlists.values(), key=lambda p: str(p.get("name", "")).lower())
            out = []
            for p in pls:
                if contains_song_id is not None:
                    if not any(t.get("song_id") == contains_song_id for t in p.get("tracks", [])):
                        continue
                out.append(deepcopy_dict(p))
            return out

    def get_playlist(self, playlist_id: str) -> dict[str, Any]:
        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            return deepcopy_dict(pl)

    def get_playlist_tracks(self, playlist_id: str) -> dict[str, Any]:
        """Return ordered full song objects for a playlist plus any missing IDs."""
        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            songs: list[dict[str, Any]] = []
            missing: list[str] = []
            for t in pl.get("tracks", []):
                sid = t.get("song_id")
                s = self._songs.get(sid)
                if s is not None:
                    songs.append(deepcopy_dict(s))
                elif sid not in missing:
                    missing.append(sid)
            return {
                "playlist_id": pl["id"],
                "name": pl["name"],
                "count": len(songs),
                "songs": songs,
                "missing_song_ids": missing,
            }

    def create_playlist(
        self,
        name: Any,
        description: str | None = None,
        tags: list[str] | None = None,
        extra: dict[str, Any] | None = None,
        song_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Playlist 'name' must be a non-empty string.")
        if description is not None and not isinstance(description, str):
            raise ValueError("Playlist 'description' must be a string or null.")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("Playlist 'tags' must be a list of strings.")
        if extra is not None and not isinstance(extra, dict):
            raise ValueError("Playlist 'extra' must be an object.")
        song_ids = list(song_ids or [])
        if not isinstance(song_ids, list) or not all(isinstance(s, str) for s in song_ids):
            raise ValueError("'song_ids' must be a list of song IDs.")

        with self._lock:
            self._validate_song_ids_exist_locked(song_ids)
            pl = new_playlist_document(name.strip(), description=description, tags=tags, extra=extra)
            now = utc_now_iso()
            # Preserve duplicates if explicitly supplied on creation.
            pl["tracks"] = [
                {"song_id": sid, "position": i, "added_at": now, "notes": None, "extra": {}}
                for i, sid in enumerate(song_ids)
            ]
            self.playlists_dir.mkdir(parents=True, exist_ok=True)
            self._persist_playlist_locked(pl, touch=False)
            result = deepcopy_dict(pl)

        self.refresh_catalog()
        return result

    def update_playlist(self, playlist_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Request body must be a JSON object.")
        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            updated = deepcopy_dict(pl)
            changed = False

            for key, val in patch.items():
                if key in ("id", "kind", "schema_version", "tracks", "created_at"):
                    continue
                if key == "name":
                    if not isinstance(val, str) or not val.strip():
                        raise ValueError("Playlist 'name' must be a non-empty string.")
                    updated["name"] = val.strip()
                elif key == "description":
                    updated["description"] = None if val is None else str(val)
                elif key == "tags":
                    if val is None:
                        updated["tags"] = []
                    elif isinstance(val, list) and all(isinstance(t, str) for t in val):
                        updated["tags"] = val
                    else:
                        raise ValueError("Playlist 'tags' must be a list of strings.")
                elif key in ("extra", "cover_art"):
                    if not isinstance(val, dict):
                        raise ValueError(f"'{key}' must be an object.")
                    updated[key] = deep_merge(updated.get(key) or {}, val)
                    if key == "cover_art" and updated["cover_art"].get("song_id"):
                        self._validate_song_ids_exist_locked([updated["cover_art"]["song_id"]])
                elif key == "smart":
                    if val is not None and not isinstance(val, dict):
                        raise ValueError("'smart' must be an object or null.")
                    updated["smart"] = val
                else:
                    # Preserve unknown top-level fields added by other apps.
                    updated[key] = val
                changed = True

            if changed:
                self._persist_playlist_locked(updated, touch=True)
                result = deepcopy_dict(updated)
            else:
                result = deepcopy_dict(pl)

        if changed:
            self.refresh_catalog()
        return result

    def delete_playlist(self, playlist_id: str) -> bool:
        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                return False
            path = self._playlist_paths.get(playlist_id)
            if path is not None:
                path.unlink(missing_ok=True)
            self._playlists.pop(playlist_id, None)
            self._playlist_paths.pop(playlist_id, None)
            self._playlist_mtime_ns.pop(playlist_id, None)
        self.refresh_catalog()
        return True

    def add_songs_to_playlist(
        self,
        playlist_id: str,
        song_ids: list[str],
        position: int | None = None,
        allow_duplicates: bool = False,
    ) -> tuple[dict[str, Any], int]:
        if not isinstance(song_ids, list) or not song_ids or not all(isinstance(s, str) for s in song_ids):
            raise ValueError("'song_ids' must be a non-empty list of song IDs.")

        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            self._validate_song_ids_exist_locked(song_ids)

            existing_ids = {t["song_id"] for t in pl["tracks"]}
            to_add: list[str] = []
            for sid in song_ids:
                if not allow_duplicates and (sid in existing_ids or sid in to_add):
                    continue
                to_add.append(sid)

            if not to_add:
                return deepcopy_dict(pl), 0

            now = utc_now_iso()
            new_entries = [
                {"song_id": sid, "position": 0, "added_at": now, "notes": None, "extra": {}}
                for sid in to_add
            ]
            insert_at = len(pl["tracks"]) if position is None else max(0, min(int(position), len(pl["tracks"])))
            pl["tracks"][insert_at:insert_at] = new_entries
            self._reindex_tracks(pl)
            self._persist_playlist_locked(pl, touch=True)
            result = deepcopy_dict(pl)

        self.refresh_catalog()
        return result, len(to_add)

    def remove_song_from_playlist(self, playlist_id: str, song_id: str) -> tuple[dict[str, Any], int]:
        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            before = len(pl["tracks"])
            pl["tracks"] = [t for t in pl["tracks"] if t.get("song_id") != song_id]
            removed = before - len(pl["tracks"])
            if removed:
                self._reindex_tracks(pl)
                self._persist_playlist_locked(pl, touch=True)
                result = deepcopy_dict(pl)
            else:
                result = deepcopy_dict(pl)
        if removed:
            self.refresh_catalog()
        return result, removed

    def set_playlist_tracks(self, playlist_id: str, song_ids: list[str]) -> dict[str, Any]:
        """Replace the full ordered tracklist (also used for drag-and-drop reordering).

        - Preserves `added_at` of the first existing occurrence of each song_id.
        - Reindexes `position` to 0..N-1.
        """
        if not isinstance(song_ids, list) or not all(isinstance(s, str) for s in song_ids):
            raise ValueError("'song_ids' must be a list of song IDs.")

        with self._lock:
            pl = self._playlists.get(playlist_id)
            if pl is None:
                raise LibraryNotFoundError(f"Playlist not found: {playlist_id}")
            self._validate_song_ids_exist_locked(song_ids)

            now = utc_now_iso()
            added_at_map: dict[str, str] = {}
            for t in pl["tracks"]:
                added_at_map.setdefault(t["song_id"], t.get("added_at") or now)

            new_tracks = [
                {"song_id": sid, "position": i, "added_at": added_at_map.get(sid, now), "notes": None, "extra": {}}
                for i, sid in enumerate(song_ids)
            ]
            if new_tracks != pl["tracks"]:
                pl["tracks"] = new_tracks
                self._reindex_tracks(pl)
                self._persist_playlist_locked(pl, touch=True)
            result = deepcopy_dict(pl)

        self.refresh_catalog()
        return result
