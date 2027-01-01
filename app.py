"""Flask web application for BragiSrv."""

from __future__ import annotations

import copy
import os
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yt_dlp
from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.exceptions import RequestEntityTooLarge

from downloader import (
    SUPPORTED_FORMATS,
    SUPPORTED_QUALITIES,
    DownloadManager,
    Settings,
)
from enrich import EnrichConflictError, MetadataEnricher
from library import LibraryNotFoundError, LibraryStore, ScanInProgressError
from auth_store import AuthStore, load_or_create_flask_secret
from metadata import META_DIR_NAME, SCHEMA_VERSION
from options_store import OptionsStore

MAX_REQUEST_BYTES = 4 * 1024 * 1024  # 4 MiB: allows bulk tracklist updates & custom metadata.
SCHEMA_FILES = {"song.schema.json", "playlist.schema.json", "catalog.schema.json"}


def _bool_param(value: str | None, default: bool | None = None) -> bool | None:
    if value is None:
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def _int_param(value: str | None, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def create_app(
    settings: Settings | None = None,
    manager: DownloadManager | None = None,
    store: LibraryStore | None = None,
    enricher: MetadataEnricher | None = None,
    background_scan: bool = True,
) -> Flask:
    settings = settings or Settings.from_env()
    settings.music_dir.mkdir(parents=True, exist_ok=True)

    store = store or LibraryStore(
        settings.music_dir,
        write_sidecars=settings.write_sidecars,
        sync_id3=settings.sync_id3,
    )
    manager = manager or DownloadManager(settings, library_store=store)
    manager.library_store = store
    options_store = OptionsStore(settings.music_dir)
    enricher = enricher or MetadataEnricher(store, discogs_token=options_store.discogs_token())
    if hasattr(enricher, "set_discogs_token"):
        enricher.set_discogs_token(options_store.discogs_token())

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    # Never serve a stale compiled template paired with newer JS on disk.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.extensions["download_manager"] = manager
    app.extensions["settings"] = settings
    app.extensions["library_store"] = store
    app.extensions["enricher"] = enricher
    app.extensions["options_store"] = options_store

    auth_path = Path(os.environ["AUTH_JSON_FILE"]) if os.environ.get("AUTH_JSON_FILE") else (settings.music_dir / META_DIR_NAME / "auth.json")
    auth_store = AuthStore(auth_path)
    app.extensions["auth_store"] = auth_store
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or load_or_create_flask_secret(settings.music_dir)
    app.permanent_session_lifetime = timedelta(days=30)

    schemas_dir = Path(__file__).resolve().parent / "schemas"

    @app.context_processor
    def _inject_asset_version():
        # Cache-bust static CSS/JS URLs by file mtime so browsers never pair new
        # HTML with an old cached app.js (or vice versa).
        try:
            static_dir = Path(app.static_folder or "static")
            version = int(max(
                (static_dir / name).stat().st_mtime
                for name in ("app.js", "playlists.js", "songs-table.js", "metadata-modal.js", "manual-match.js", "options-page.js", "style.css")
                if (static_dir / name).exists()
            ))
        except OSError:
            version = 1
        return {
            "asset_version": version,
            "current_user": session.get("user"),
            "auth_enabled": auth_store.is_enabled(),
        }

    if background_scan:
        def _initial_scan() -> None:
            try:
                store.scan()
            except Exception:
                # Initial background scan errors surface via /api/v1/library/status / explicit scan.
                pass

        threading.Thread(target=_initial_scan, daemon=True, name="bragi-initial-scan").start()

    def to_api_song(doc: dict[str, Any], compact: bool = False) -> dict[str, Any]:
        out = copy.deepcopy(doc)
        rel = out["audio"]["path"]
        out["audio"]["stream_url"] = "/media/" + quote(rel, safe="/")
        out["artwork"]["url"] = (
            f"/api/v1/songs/{out['id']}/artwork"
            if (out["artwork"].get("embedded") or out["artwork"].get("path"))
            else None
        )
        if compact:
            # Keep exact schema shape but drop bulky text blobs for fast list views.
            if isinstance(out.get("source"), dict):
                out["source"]["description"] = None
            out["lyrics"] = {"plain": None, "synced": None}
        return out

    # ------------------------------------------------------------- Web & jobs

    @app.errorhandler(RequestEntityTooLarge)
    def handle_too_large(_err: RequestEntityTooLarge):
        return jsonify({"error": "Request body is too large."}), 413

    @app.errorhandler(LibraryNotFoundError)
    def handle_library_not_found(err: LibraryNotFoundError):
        return jsonify({"error": str(err)}), 404

    @app.errorhandler(ScanInProgressError)
    def handle_scan_in_progress(err: ScanInProgressError):
        return jsonify({"error": str(err)}), 409

    @app.errorhandler(EnrichConflictError)
    def handle_enrich_conflict(err: EnrichConflictError):
        return jsonify({"error": str(err)}), 409

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/playlists")
    def playlists_page():
        return render_template("playlists.html")

    @app.get("/songs")
    def songs_table_page():
        return render_template("songs.html")

    @app.get("/options")
    def options_page():
        return render_template("options.html")

    # ---------------------------------------------------------- CORS headers

    @app.after_request
    def _apply_cors_headers(resp):
        origin = request.headers.get("Origin")
        if not origin:
            return resp
        allowed = options_store.cors_origins()
        if not allowed:
            return resp

        if "*" in allowed:
            matched: str | None = "*"
        else:
            origin_norm = origin.rstrip("/").lower()
            matched = None
            for entry in allowed:
                if entry.lower() == origin_norm:
                    # Echo exact Origin header value so browsers match it.
                    matched = origin
                    break
        if matched is None:
            return resp

        resp.headers["Access-Control-Allow-Origin"] = matched
        if matched != "*":
            vary = resp.headers.get("Vary")
            if not vary:
                resp.headers["Vary"] = "Origin"
            elif "origin" not in vary.lower():
                resp.headers["Vary"] = f"{vary}, Origin"

        if request.method == "OPTIONS":
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
            req_headers = request.headers.get("Access-Control-Request-Headers")
            resp.headers["Access-Control-Allow-Headers"] = req_headers or "Content-Type, Authorization, Range"
            resp.headers["Access-Control-Max-Age"] = "600"

        resp.headers["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges, Content-Type"
        return resp

    @app.get("/api/v1/options")
    def api_v1_get_options():
        return jsonify(options_store.get())

    @app.route("/api/v1/options", methods=["PUT", "PATCH"])
    def api_v1_update_options():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            updated = options_store.update(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if hasattr(enricher, "set_discogs_token"):
            enricher.set_discogs_token(options_store.discogs_token())
        return jsonify(updated)

    # ---------------------------------------------------------- Login / auth

    def _safe_next_target(target: str | None) -> str:
        if not target or not isinstance(target, str):
            return "/"
        if not target.startswith("/") or target.startswith("//") or target.startswith("/\\"):
            return "/"
        if target.split("?", 1)[0] in ("/login", "/logout"):
            return "/"
        return target

    def _unauthorized_response():
        p = request.path
        accept = (request.headers.get("Accept") or "").lower()
        if p.startswith(("/api/", "/media/", "/schemas/")) or ("application/json" in accept and "text/html" not in accept):
            resp = jsonify({"error": "Authentication required."})
            resp.status_code = 401
            resp.headers["WWW-Authenticate"] = 'Basic realm="BragiSrv"'
            return resp
        nxt = request.full_path
        if nxt.endswith("?"):
            nxt = nxt[:-1]
        return redirect(url_for("login_page", next=_safe_next_target(nxt)))

    @app.before_request
    def _require_login_when_enabled():
        if request.method == "OPTIONS":
            return None  # CORS preflights never carry auth headers/cookies
        p = request.path
        if p.startswith("/static/") or p in ("/login", "/logout", "/healthz"):
            return None
        if not auth_store.is_enabled():
            return None

        u = session.get("user")
        if u and u in auth_store.valid_usernames():
            return None

        ba = request.authorization
        if ba and ba.username and auth_store.verify(ba.username, ba.password):
            return None

        # Optionally keep API & audio streaming open for phone/player apps while site pages require login.
        is_api_like = p.startswith(("/api/", "/media/", "/schemas/"))
        is_auth_admin = p == "/api/v1/auth" or p.startswith("/api/v1/auth/")
        if is_api_like and not is_auth_admin and not auth_store.protect_api_enabled():
            return None

        return _unauthorized_response()

    @app.route("/login", methods=["GET", "POST"])
    def login_page():
        if not auth_store.is_enabled():
            return redirect("/")
        nxt = _safe_next_target(request.values.get("next"))
        if request.method == "GET" and session.get("user") in auth_store.valid_usernames():
            return redirect(nxt)

        if request.method == "POST":
            data = request.get_json(silent=True) if request.is_json else None
            if isinstance(data, dict):
                uname = data.get("username") or ""
                pw = data.get("password") or ""
            else:
                uname = request.form.get("username", "")
                pw = request.form.get("password", "")
            if auth_store.verify(str(uname), str(pw)):
                session.clear()
                session["user"] = str(uname)
                session.permanent = True
                if request.is_json:
                    return jsonify({"ok": True, "next": nxt})
                return redirect(nxt)
            if request.is_json:
                return jsonify({"error": "Invalid username or password."}), 401
            return render_template(
                "login.html",
                error="Invalid username or password.",
                next_url=nxt,
                username=str(uname)[:80],
            ), 401

        return render_template("login.html", error=None, next_url=nxt, username="")

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        session.clear()
        return redirect(url_for("login_page"))

    @app.get("/api/v1/auth")
    def api_v1_get_auth():
        return jsonify(auth_store.get_config())

    @app.route("/api/v1/auth", methods=["PUT", "PATCH"])
    def api_v1_update_auth():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            cfg = auth_store.update(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        cur_u = session.get("user")
        if cur_u and cur_u not in {u["username"] for u in cfg["users"]}:
            session.clear()
        return jsonify(cfg)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.get("/api/config")
    def get_config():
        ffmpeg_ok = settings.ffmpeg_available()
        writable_ok = settings.music_dir_writable()
        return jsonify(
            {
                "music_dir": str(settings.music_dir),
                "music_dir_writable": writable_ok,
                "ffmpeg_available": ffmpeg_ok,
                "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
                "defaults": {
                    "format": settings.default_format,
                    "quality": settings.default_quality,
                    "max_workers": settings.max_workers,
                },
                "formats": [
                    {"value": "mp3", "label": "MP3"},
                    {"value": "m4a", "label": "M4A (AAC)"},
                    {"value": "best", "label": "Original audio (no re-encode)"},
                ],
                "qualities": [
                    {"value": "320", "label": "320 kbps (best)"},
                    {"value": "256", "label": "256 kbps"},
                    {"value": "192", "label": "192 kbps"},
                    {"value": "128", "label": "128 kbps"},
                ],
            }
        )

    @app.get("/api/jobs")
    def get_jobs():
        jobs = manager.list_jobs()
        active = sum(1 for job in jobs if job["status"] in ("queued", "downloading", "processing"))
        return jsonify({"jobs": jobs, "active": active})

    @app.post("/api/download")
    def post_download():
        payload: dict[str, Any] = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400

        raw_urls = payload.get("urls", payload.get("url", ""))
        if isinstance(raw_urls, (list, str)):
            pass
        else:
            return jsonify({"error": "'url' or 'urls' must be a string or list of strings."}), 400

        audio_format = payload.get("format") or settings.default_format
        if audio_format not in SUPPORTED_FORMATS:
            return jsonify({"error": f"Invalid format '{audio_format}'."}), 400

        quality = str(payload.get("quality") or settings.default_quality)
        if quality not in SUPPORTED_QUALITIES:
            return jsonify({"error": f"Invalid quality '{quality}'."}), 400

        try:
            jobs = manager.submit(
                raw_urls=raw_urls,
                audio_format=audio_format,
                quality=quality,
                playlist=bool(payload.get("playlist", False)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        return jsonify({"jobs": jobs}), 201

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id: str):
        job = manager.get_job(job_id)
        if job is None:
            return jsonify({"error": "Job not found."}), 404
        return jsonify({"job": job})

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id: str):
        ok = manager.cancel(job_id)
        if not ok:
            return jsonify({"error": "Job not found or already finished."}), 404
        return jsonify({"ok": True})

    @app.post("/api/jobs/<job_id>/retry")
    def retry_job(job_id: str):
        job = manager.retry(job_id)
        if job is None:
            return jsonify({"error": "Job not found or not failed."}), 404
        return jsonify({"job": job}), 202

    @app.post("/api/jobs/clear")
    def clear_jobs():
        removed = manager.clear_finished()
        return jsonify({"removed": removed})

    @app.post("/api/jobs/clear-errors")
    def clear_error_jobs():
        removed = manager.clear_errors()
        return jsonify({"removed": removed})

    @app.get("/api/library")
    def get_library():
        files = manager.list_library()
        ids_by_path = store.get_song_ids_for_paths([f["path"] for f in files])
        for f in files:
            if f["path"] in ids_by_path:
                f["id"] = ids_by_path[f["path"]]
        # Attach human-readable title/artist from sidecar metadata when available.
        for f in files:
            f["matched"] = False
            f["enrich_ignored"] = False
            sid = f.get("id")
            if sid:
                try:
                    meta = store.get_song(sid)
                    f["title"] = meta.get("title")
                    f["artist"] = meta.get("artist")
                    f["duration"] = (meta.get("audio") or {}).get("duration")
                    lib_meta = meta.get("library") or {}
                    f["matched"] = bool(lib_meta.get("matched"))
                    f["enrich_ignored"] = bool(lib_meta.get("enrich_ignored"))
                    f["match_sources"] = lib_meta.get("match_sources") or []
                    enr_meta = (meta.get("extra") or {}).get("enrichment") or {}
                    f["match_score"] = enr_meta.get("score")
                except LibraryNotFoundError:
                    pass
        total_size = sum(f["size"] for f in files)
        return jsonify(
            {
                "files": files,
                "count": len(files),
                "total_size": total_size,
                "music_dir": str(settings.music_dir),
            }
        )

    @app.get("/media/<path:filename>")
    def stream_media(filename: str):
        # send_from_directory uses safe_join, rejects path traversal, and supports
        # HTTP Range requests (206 Partial Content) for audio seeking.
        return send_from_directory(settings.music_dir, filename, as_attachment=False, conditional=True)

    # -------------------------------------------------------- Metadata v1 API
    # Canonical JSON documents are shared 1:1 between disk files and this API.

    @app.get("/api/v1/info")
    def api_v1_info():
        return jsonify(
            {
                "name": "BragiSrv",
                "schema_version": SCHEMA_VERSION,
                "api_version": "v1",
                "music_dir": str(settings.music_dir),
                "catalog_file": str(store.catalog_path),
                "sidecar_pattern": "<audio_filename>.json (next to each audio file)",
                "playlists_dir": str(store.playlists_dir),
                "id_semantics": "song.id is immutable; playlists reference songs by song_id in playlist.tracks[].song_id.",
                "schemas_url": "/schemas/<song.schema.json|playlist.schema.json|catalog.schema.json>",
            }
        )

    @app.get("/schemas/<name>")
    def get_schema_file(name: str):
        if name not in SCHEMA_FILES:
            return jsonify({"error": "Unknown schema."}), 404
        return send_from_directory(schemas_dir, name, mimetype="application/schema+json")

    @app.get("/api/v1/catalog")
    def api_v1_catalog():
        cat = store.get_catalog()
        cat["songs"] = [to_api_song(s) for s in cat.get("songs", [])]
        return jsonify(cat)

    @app.post("/api/v1/library/scan")
    def api_v1_scan():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        stats = store.scan(reload_tags=bool(payload.get("reload_tags", False)))
        return jsonify(stats)

    @app.get("/api/v1/library/status")
    def api_v1_library_status():
        return jsonify(store.status())

    # Songs
    @app.get("/api/v1/songs")
    def api_v1_songs():
        favorite = _bool_param(request.args.get("favorite"))
        compact = bool(_bool_param(request.args.get("compact"), False))
        offset = max(0, _int_param(request.args.get("offset"), 0) or 0)
        limit = _int_param(request.args.get("limit"), None)
        if limit is not None:
            limit = max(0, min(limit, 10000))

        try:
            songs, total = store.list_songs(
                q=request.args.get("q") or None,
                artist=request.args.get("artist") or None,
                album=request.args.get("album") or None,
                genre=request.args.get("genre") or None,
                tag=request.args.get("tag") or None,
                playlist_id=request.args.get("playlist_id") or None,
                favorite=favorite,
                matched=_bool_param(request.args.get("matched")),
                enrich_ignored=_bool_param(request.args.get("enrich_ignored")),
                sort=request.args.get("sort") or None,
                order=request.args.get("order") or None,
                limit=limit,
                offset=offset,
            )
        except LibraryNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404

        return jsonify(
            {
                "total": total,
                "offset": offset,
                "limit": limit,
                "count": len(songs),
                "songs": [to_api_song(s, compact=compact) for s in songs],
            }
        )

    @app.get("/api/v1/songs/<song_id>")
    def api_v1_get_song(song_id: str):
        return jsonify(to_api_song(store.get_song(song_id)))

    @app.patch("/api/v1/songs/<song_id>")
    def api_v1_patch_song(song_id: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        sync_id3 = bool(payload.pop("sync_id3", True))
        lib_patch = payload.get("library") if isinstance(payload.get("library"), dict) else {}
        try:
            doc = store.update_song(song_id, payload, sync_id3=sync_id3)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if lib_patch.get("enrich_ignored") is True:
            try:
                enricher.remove_proposals_for_song(song_id)
            except Exception:
                pass
        return jsonify(to_api_song(doc))

    @app.post("/api/v1/songs/<song_id>/replace-audio")
    def api_v1_replace_song_audio(song_id: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        raw_url = payload.get("url", "")
        if not isinstance(raw_url, str) or not raw_url.strip():
            return jsonify({"error": "Enter a YouTube URL."}), 400
        audio_format = str(payload.get("format") or "mp3").strip().lower()
        if audio_format not in SUPPORTED_FORMATS:
            return jsonify({"error": f"Invalid format '{audio_format}'."}), 400
        quality = str(payload.get("quality") or "320").strip()
        if quality not in SUPPORTED_QUALITIES:
            return jsonify({"error": f"Invalid quality '{quality}'."}), 400
        try:
            job = manager.submit_replacement(song_id, raw_url, audio_format=audio_format, quality=quality)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"job": job}), 202

    @app.post("/api/v1/songs/<song_id>/ignore")
    def api_v1_set_song_ignore(song_id: str):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        ignored = payload.get("ignored", True)
        if not isinstance(ignored, bool):
            return jsonify({"error": "'ignored' must be a boolean."}), 400
        try:
            doc = store.update_song(song_id, {"library": {"enrich_ignored": ignored}}, sync_id3=True)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if ignored:
            try:
                enricher.remove_proposals_for_song(song_id)
            except Exception:
                pass
        return jsonify(to_api_song(doc))

    @app.post("/api/v1/songs/<song_id>/played")
    def api_v1_song_played(song_id: str):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        increment = _int_param(str(payload["increment"]) if payload.get("increment") is not None else None, 1)
        played_at = payload.get("played_at")
        try:
            doc = store.record_play(song_id, increment=increment if increment is not None else 1, played_at=played_at)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(to_api_song(doc))

    @app.get("/api/v1/songs/<song_id>/artwork")
    def api_v1_song_artwork(song_id: str):
        art = store.get_artwork(song_id)
        if art is None:
            return jsonify({"error": "No artwork available for this song."}), 404
        data, mime = art
        resp = Response(data, mimetype=mime)
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.delete("/api/v1/songs/<song_id>")
    def api_v1_delete_song(song_id: str):
        delete_audio = bool(_bool_param(request.args.get("delete_audio"), False))
        try:
            summary = store.delete_song_files(song_id, delete_audio=delete_audio)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError as exc:
            return jsonify({"error": f"Could not delete file from share (check NFS permissions): {exc}"}), 500
        # Also clear any pending review proposals for the deleted song.
        try:
            enricher.remove_proposals_for_song(song_id)
        except Exception:
            pass
        return jsonify({"deleted": True, "id": song_id, **summary})

    # Playlists
    @app.get("/api/v1/playlists")
    def api_v1_playlists():
        playlists = store.list_playlists(contains_song_id=request.args.get("contains") or None)
        return jsonify({"count": len(playlists), "playlists": playlists})

    @app.post("/api/v1/playlists")
    def api_v1_create_playlist():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            pl = store.create_playlist(
                name=payload.get("name"),
                description=payload.get("description"),
                tags=payload.get("tags"),
                extra=payload.get("extra"),
                song_ids=payload.get("song_ids"),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(pl), 201

    @app.get("/api/v1/playlists/<playlist_id>")
    def api_v1_get_playlist(playlist_id: str):
        return jsonify(store.get_playlist(playlist_id))

    @app.patch("/api/v1/playlists/<playlist_id>")
    def api_v1_patch_playlist(playlist_id: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            return jsonify(store.update_playlist(playlist_id, payload))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.delete("/api/v1/playlists/<playlist_id>")
    def api_v1_delete_playlist(playlist_id: str):
        deleted = store.delete_playlist(playlist_id)
        if not deleted:
            return jsonify({"error": f"Playlist not found: {playlist_id}"}), 404
        return jsonify({"deleted": True, "id": playlist_id})

    @app.get("/api/v1/playlists/<playlist_id>/tracks")
    def api_v1_playlist_tracks(playlist_id: str):
        result = store.get_playlist_tracks(playlist_id)
        playlist_doc = store.get_playlist(playlist_id)
        return jsonify(
            {
                "playlist": playlist_doc,
                "count": result["count"],
                "songs": [to_api_song(s) for s in result["songs"]],
                "missing_song_ids": result["missing_song_ids"],
            }
        )

    @app.post("/api/v1/playlists/<playlist_id>/songs")
    def api_v1_playlist_add_songs(playlist_id: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            position = payload.get("position")
            if position is not None and (isinstance(position, bool) or not isinstance(position, int)):
                raise ValueError("'position' must be an integer or null.")
            pl, _added = store.add_songs_to_playlist(
                playlist_id=playlist_id,
                song_ids=payload.get("song_ids"),
                position=position,
                allow_duplicates=bool(payload.get("allow_duplicates", False)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(pl)

    @app.put("/api/v1/playlists/<playlist_id>/songs")
    def api_v1_playlist_set_songs(playlist_id: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            pl = store.set_playlist_tracks(playlist_id, payload.get("song_ids"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(pl)

    @app.delete("/api/v1/playlists/<playlist_id>/songs/<song_id>")
    def api_v1_playlist_remove_song(playlist_id: str, song_id: str):
        try:
            pl, _removed = store.remove_song_from_playlist(playlist_id, song_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(pl)

    # -------------------------------------------------- Metadata enrichment

    def _parse_enrich_options(payload: dict[str, Any]) -> dict[str, Any]:
        min_score = payload.get("min_score")
        if min_score is not None:
            try:
                min_score = float(min_score)
            except (TypeError, ValueError):
                raise ValueError("'min_score' must be a number.")
        sources = payload.get("sources")
        if sources is not None and not isinstance(sources, list):
            raise ValueError("'sources' must be a list of strings ('deezer', 'musicbrainz', 'discogs').")
        sources = _enabled_sources(sources)
        song_ids = payload.get("song_ids")
        if song_ids is not None and not isinstance(song_ids, list):
            raise ValueError("'song_ids' must be a list of song IDs.")
        return {
            "song_ids": song_ids,
            "overwrite": bool(payload.get("overwrite", False)),
            "fetch_artwork": bool(payload.get("fetch_artwork", True)),
            "sources": sources,
            "only_unenriched": bool(payload.get("only_unenriched", True)),
            "min_score": min_score,
            "apply": bool(payload.get("apply", False)),
        }

    def _enabled_sources(requested: list[str] | None) -> list[str]:
        supported = ("deezer", "musicbrainz", "discogs")
        if requested is not None and any(not isinstance(s, str) or s not in supported for s in requested):
            raise ValueError(f"'sources' must contain only {', '.join(supported)}.")
        enabled_cfg = options_store.get().get("enrichment_sources") or {}
        enabled = [s for s in supported if enabled_cfg.get(s, False)]
        selected = enabled if requested is None else [s for s in requested if s in enabled]
        selected = list(dict.fromkeys(selected))
        if not selected:
            raise ValueError("No metadata sources are selected and enabled in Options.")
        return selected

    @app.get("/api/v1/enrich")
    def api_v1_enrich_jobs():
        jobs = enricher.list_jobs()
        active = sum(1 for j in jobs if j["status"] in ("queued", "running"))
        return jsonify({"count": len(jobs), "active": active, "jobs": jobs, "active_song_ids": enricher.active_song_ids()})

    @app.post("/api/v1/enrich")
    def api_v1_submit_enrich():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            opts = _parse_enrich_options(payload)
            job = enricher.submit(**opts)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(job), 201

    @app.get("/api/v1/enrich/<job_id>")
    def api_v1_get_enrich_job(job_id: str):
        return jsonify(enricher.get_job(job_id))

    @app.post("/api/v1/enrich/cancel-all")
    def api_v1_cancel_all_enrich_jobs():
        return jsonify({"cancelled": enricher.cancel_all()})

    @app.post("/api/v1/enrich/<job_id>/cancel")
    def api_v1_cancel_enrich_job(job_id: str):
        if not enricher.cancel(job_id):
            return jsonify({"error": "Enrichment job not found or already finished."}), 404
        return jsonify({"ok": True})

    @app.post("/api/v1/songs/<song_id>/enrich")
    def api_v1_enrich_single_song(song_id: str):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        try:
            opts = _parse_enrich_options(payload)
            opts["song_ids"] = [song_id]
            job = enricher.submit(**opts)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(job), 201

    # Match review queue (accept / decline proposals) & manual matching
    @app.get("/api/v1/enrich/proposals")
    def api_v1_list_proposals():
        return jsonify({"count": enricher.count_proposals(), "proposals": enricher.list_proposals()})

    @app.post("/api/v1/enrich/proposals/accept-all")
    def api_v1_accept_all_proposals():
        result = enricher.accept_all_proposals()
        return jsonify(result)

    @app.post("/api/v1/enrich/proposals/<proposal_id>/accept")
    def api_v1_accept_proposal(proposal_id: str):
        updated = enricher.accept_proposal(proposal_id)
        return jsonify(
            {
                "accepted": True,
                "song": to_api_song(updated),
                "remaining": enricher.count_proposals(),
            }
        )

    @app.post("/api/v1/enrich/proposals/<proposal_id>/decline")
    def api_v1_decline_proposal(proposal_id: str):
        enricher.decline_proposal(proposal_id)
        return jsonify({"declined": True, "remaining": enricher.count_proposals()})

    @app.post("/api/v1/enrich/search")
    def api_v1_manual_search():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        sources = payload.get("sources")
        if sources is not None and not isinstance(sources, list):
            return jsonify({"error": "'sources' must be a list."}), 400
        try:
            limit = int(payload.get("limit", 8))
        except (TypeError, ValueError):
            limit = 8
        try:
            sources = _enabled_sources(sources)
            result = enricher.manual_search(
                query=payload.get("query") or None,
                title=payload.get("title") or None,
                artist=payload.get("artist") or None,
                sources=sources,
                limit=limit,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(result)

    @app.post("/api/v1/songs/<song_id>/match")
    def api_v1_apply_manual_match(song_id: str):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Expected a JSON object."}), 400
        source = payload.get("source")
        candidate_id = payload.get("candidate_id")
        configured_sources = options_store.get().get("enrichment_sources") or {}
        if not isinstance(source, str) or source not in configured_sources or not configured_sources[source]:
            return jsonify({"error": "That metadata source is disabled in Options."}), 400
        try:
            updated = enricher.apply_candidate(
                song_id,
                source=source if isinstance(source, str) else "",
                candidate_id=candidate_id if isinstance(candidate_id, str) else "",
                fetch_artwork=bool(payload.get("fetch_artwork", True)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(to_api_song(updated))

    return app


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    debug = os.environ.get("DEBUG", "0") == "1"

    app = create_app()

    if debug:
        # use_reloader=False avoids spawning duplicate background download threads.
        app.run(host=host, port=port, debug=True, threaded=True, use_reloader=False)
    else:
        from waitress import serve

        print(f"BragiSrv listening on http://{host}:{port}")
        serve(app, host=host, port=port, threads=8, channel_timeout=120)


if __name__ == "__main__":
    main()
