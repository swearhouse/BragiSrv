"""Reading and writing audio tags via mutagen (ID3 for MP3, generic easy tags for others)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import mutagen
from mutagen.id3 import (
    APIC,
    TALB,
    TBPM,
    TCOM,
    TCON,
    TDRC,
    TIT2,
    TKEY,
    TLAN,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TSRC,
    TXXX,
    USLT,
    ID3,
    ID3NoHeaderError,
    POPM,
)

from metadata import normalize_upload_date, year_from_date

LOSSLESS_EXTS = {".flac", ".wav", ".alac", ".aiff"}

# 1..5 stars <-> ID3 POPM (0..255) mapping.
STARS_TO_POPM = {1: 32, 2: 96, 3: 160, 4: 224, 5: 255}
BRAGI_POPM_EMAIL = "bragisrv"


def popm_to_stars(rating: int) -> int | None:
    if rating <= 0:
        return None
    if rating < 52:
        return 1
    if rating < 103:
        return 2
    if rating < 154:
        return 3
    if rating < 205:
        return 4
    return 5


def _parse_leading_int(text: str | None) -> int | None:
    if not text:
        return None
    head = str(text).split("/", 1)[0].strip()
    if head.isdigit():
        return int(head)
    return None


def _extract_id3(tags: ID3) -> dict[str, Any]:
    out: dict[str, Any] = {}

    if tags.get("TIT2"):
        val = str(tags["TIT2"]).strip()
        if val:
            out["title"] = val

    if tags.get("TPE1"):
        raw_artists = getattr(tags["TPE1"], "text", []) or [str(tags["TPE1"])]
        artists = [str(a).strip() for a in raw_artists if str(a).strip()]
        if artists:
            out["artists"] = artists
            out["artist"] = ", ".join(artists)

    if tags.get("TALB"):
        val = str(tags["TALB"]).strip()
        if val:
            out["album"] = val
    if tags.get("TPE2"):
        val = str(tags["TPE2"]).strip()
        if val:
            out["album_artist"] = val

    track = _parse_leading_int(str(tags["TRCK"]) if tags.get("TRCK") else None)
    if track is not None:
        out["track_number"] = track
    disc = _parse_leading_int(str(tags["TPOS"]) if tags.get("TPOS") else None)
    if disc is not None:
        out["disc_number"] = disc

    if tags.get("TCON"):
        genres = getattr(tags["TCON"], "genres", None) or [str(tags["TCON"])]
        genres = [str(g).strip() for g in genres if str(g).strip()]
        if genres:
            out["genres"] = genres

    if tags.get("TDRC"):
        date_str = normalize_upload_date(str(tags["TDRC"]))
        if date_str:
            out["release_date"] = date_str
            y = year_from_date(date_str)
            if y is not None:
                out["year"] = y

    if tags.get("TBPM"):
        try:
            out["bpm"] = int(float(str(tags["TBPM"]).strip()))
        except ValueError:
            pass
    if tags.get("TKEY"):
        val = str(tags["TKEY"]).strip()
        if val:
            out["musical_key"] = val
    if tags.get("TLAN"):
        langs = [str(x).strip() for x in tags["TLAN"].text if str(x).strip() and str(x) != "und"]
        if langs:
            out["language"] = langs[0]
    if tags.get("TSRC"):
        val = str(tags["TSRC"]).strip()
        if val:
            out["isrc"] = val

    if tags.get("TCOM"):
        composers = [str(c).strip() for c in tags["TCOM"].text if str(c).strip()]
        if composers:
            out.setdefault("credits", {})["composer"] = composers

    uslts = [u for u in tags.getall("USLT") if getattr(u, "text", "")]
    if uslts:
        preferred = next((u for u in uslts if u.lang == "eng"), uslts[0])
        out.setdefault("lyrics", {})["plain"] = str(preferred.text)

    # Prefer BragiSrv's own POPM frame; otherwise highest rating present.
    popms = tags.getall("POPM")
    if popms:
        own = next((p for p in popms if p.email == BRAGI_POPM_EMAIL), None)
        chosen = own or max(popms, key=lambda p: p.rating)
        stars = popm_to_stars(chosen.rating)
        if stars is not None:
            out.setdefault("library", {})["rating"] = stars

    # TXXX extras: ReplayGain & MusicBrainz IDs.
    audio_extra: dict[str, Any] = {}
    ext_ids: dict[str, Any] = {}
    for txxx in tags.getall("TXXX"):
        desc = str(getattr(txxx, "desc", "")).lower()
        texts = getattr(txxx, "text", []) or []
        if not texts:
            continue
        val = str(texts[0]).strip()
        if desc == "replaygain_track_gain" and val:
            try:
                audio_extra["replaygain_track_gain_db"] = float(val.lower().replace("db", "").strip())
            except ValueError:
                pass
        elif desc in ("musicbrainz recording id", "musicbrainz track id") and val:
            ext_ids["musicbrainz_recording"] = val
        elif desc == "musicbrainz release id" and val:
            ext_ids["musicbrainz_release"] = val
        elif desc == "musicbrainz artist id" and val:
            ext_ids["musicbrainz_artist"] = val
        elif desc == "bragi_ignore" and val and val != "0":
            out.setdefault("library", {})["enrich_ignored"] = True
        elif desc == "bragi_match" and val and val != "0":
            srcs = [s.strip() for s in val.split(",") if s.strip() and s.strip() != "1"]
            out.setdefault("library", {})["matched"] = True
            if srcs:
                out["library"]["match_sources"] = srcs

    if audio_extra:
        out["audio"] = audio_extra
    if ext_ids:
        out["external_ids"] = ext_ids

    # Embedded cover art info (front cover preferred).
    apics = tags.getall("APIC")
    if apics:
        front = next((a for a in apics if int(a.type) == 3), apics[0])
        out["artwork"] = {"embedded": True, "mime_type": front.mime or "image/jpeg"}

    # Comments (yt-dlp puts source webpage_url in comment; don't map to user notes blindly).
    for comm in tags.getall("COMM"):
        txt = str(comm).strip()
        if txt and not txt.startswith(("http://", "https://")):
            out.setdefault("extra", {})["comment"] = txt
            break

    return out


def _extract_easy(tags: Any) -> dict[str, Any]:
    """Extract common tags from mutagen EasyTags (FLAC, M4A/MP4, Ogg)."""
    out: dict[str, Any] = {}

    def first(key: str) -> str | None:
        vals = tags.get(key)
        if vals:
            v = str(vals[0]).strip()
            return v or None
        return None

    title = first("title")
    if title:
        out["title"] = title
    artists = [str(a).strip() for a in (tags.get("artist") or []) if str(a).strip()]
    if artists:
        out["artists"] = artists
        out["artist"] = ", ".join(artists)
    album = first("album")
    if album:
        out["album"] = album
    album_artist = first("albumartist")
    if album_artist:
        out["album_artist"] = album_artist

    track = _parse_leading_int(first("tracknumber"))
    if track is not None:
        out["track_number"] = track
    disc = _parse_leading_int(first("discnumber"))
    if disc is not None:
        out["disc_number"] = disc

    genres = [str(g).strip() for g in (tags.get("genre") or []) if str(g).strip()]
    if genres:
        out["genres"] = genres

    date_str = normalize_upload_date(first("date"))
    if date_str:
        out["release_date"] = date_str
        y = year_from_date(date_str)
        if y is not None:
            out["year"] = y

    bpm = first("bpm")
    if bpm:
        try:
            out["bpm"] = int(float(bpm))
        except ValueError:
            pass

    lyrics = first("lyrics")
    if lyrics:
        out["lyrics"] = {"plain": lyrics}

    return out


def _fill_audio_tech(info: Any, out: dict[str, Any]) -> None:
    if info is None:
        return
    audio_out = out.setdefault("audio", {})
    length = getattr(info, "length", None)
    if length:
        audio_out["duration"] = round(float(length), 3)
    bitrate = getattr(info, "bitrate", None)
    if bitrate:
        audio_out["bitrate"] = int(bitrate)
    sample_rate = getattr(info, "sample_rate", None)
    if sample_rate:
        audio_out["sample_rate"] = int(sample_rate)
    channels = getattr(info, "channels", None)
    if channels:
        audio_out["channels"] = int(channels)


def read_tags_and_audio(path: Path) -> dict[str, Any]:
    """Read embedded metadata and technical audio info. Never raises on bad files."""
    path = Path(path)
    suffix = path.suffix.lower()
    out: dict[str, Any] = {
        "audio": {
            "codec": suffix.lstrip(".") or "mp3",
            "lossless": suffix in LOSSLESS_EXTS,
        }
    }

    try:
        if suffix == ".mp3":
            tags = None
            try:
                audio = mutagen.File(str(path))
                if audio is not None:
                    _fill_audio_tech(getattr(audio, "info", None), out)
                    tags = getattr(audio, "tags", None)
            except Exception:
                tags = None
            if not isinstance(tags, ID3):
                try:
                    tags = ID3(str(path))
                except Exception:
                    tags = None
            if tags is not None:
                extracted = _extract_id3(tags)
                _merge_into(out, extracted)
        else:
            try:
                audio = mutagen.File(str(path), easy=True)
                if audio is not None:
                    _fill_audio_tech(getattr(audio, "info", None), out)
                    if getattr(audio, "tags", None) is not None:
                        _merge_into(out, _extract_easy(audio.tags))
                # Artwork presence check without loading picture data.
                full = mutagen.File(str(path))
                if full is not None:
                    art = _extract_artwork_from_obj(full)
                    if art is not None:
                        _, mime = art
                        out["artwork"] = {"embedded": True, "mime_type": mime}
            except Exception:
                pass
    except Exception:
        # Corrupted tags should never break library scanning.
        pass

    return out


def _merge_into(target: dict[str, Any], source: dict[str, Any]) -> None:
    for k, v in source.items():
        if isinstance(v, dict) and isinstance(target.get(k), dict):
            target[k].update(v)
        else:
            target[k] = v


def _extract_artwork_from_obj(audio: Any) -> tuple[bytes, str] | None:
    try:
        tags = getattr(audio, "tags", None)
        if tags is not None:
            if isinstance(tags, ID3):
                apics = tags.getall("APIC")
                if apics:
                    front = next((a for a in apics if int(a.type) == 3), apics[0])
                    return bytes(front.data), front.mime or "image/jpeg"
            covr = tags.get("covr")
            if covr:
                pic = covr[0]
                fmt = getattr(pic, "imageformat", None)
                mime = "image/png" if fmt == 14 else "image/jpeg"
                return bytes(pic), mime
        pictures = getattr(audio, "pictures", None)
        if pictures:
            front = next((p for p in pictures if int(getattr(p, "type", 3)) == 3), pictures[0])
            return bytes(front.data), front.mime or "image/jpeg"
    except Exception:
        pass
    return None


def read_artwork(path: Path) -> tuple[bytes, str] | None:
    """Return (image_bytes, mime_type) for embedded cover art, or None."""
    path = Path(path)
    audio = None
    try:
        audio = mutagen.File(str(path))
    except Exception:
        audio = None

    if audio is not None:
        art = _extract_artwork_from_obj(audio)
        if art is not None:
            return art

    # Fallback: read ID3 tag container directly (handles non-MP3 containers with ID3 too).
    if path.suffix.lower() == ".mp3":
        try:
            tags = ID3(str(path))
            apics = tags.getall("APIC")
            if apics:
                front = next((a for a in apics if int(a.type) == 3), apics[0])
                return bytes(front.data), front.mime or "image/jpeg"
        except Exception:
            pass
    return None


def _set_text_frame(tags: ID3, cls: Any, text: str | None) -> None:
    tags.delall(cls.__name__)
    if text is not None and str(text).strip():
        tags.add(cls(encoding=3, text=[str(text).strip()]))


def write_tags(path: Path, doc: dict[str, Any]) -> bool:
    """Write core document fields into audio file tags. Non-fatal on failure."""
    path = Path(path)
    try:
        if path.suffix.lower() == ".mp3":
            try:
                tags = ID3(str(path))
            except ID3NoHeaderError:
                tags = ID3()
            except Exception:
                tags = ID3()

            _set_text_frame(tags, TIT2, doc.get("title"))
            artists = doc.get("artists") or ([doc["artist"]] if doc.get("artist") else [])
            tags.delall("TPE1")
            if artists:
                tags.add(TPE1(encoding=3, text=[str(a) for a in artists]))
            _set_text_frame(tags, TALB, doc.get("album"))
            _set_text_frame(tags, TPE2, doc.get("album_artist"))
            _set_text_frame(tags, TRCK, str(doc["track_number"]) if doc.get("track_number") is not None else None)
            _set_text_frame(tags, TPOS, str(doc["disc_number"]) if doc.get("disc_number") is not None else None)
            tags.delall("TCON")
            if doc.get("genres"):
                tags.add(TCON(encoding=3, text=[str(g) for g in doc["genres"]]))

            date_val = doc.get("release_date") or (str(doc["year"]) if doc.get("year") else None)
            _set_text_frame(tags, TDRC, date_val)
            _set_text_frame(tags, TBPM, str(doc["bpm"]) if doc.get("bpm") is not None else None)
            _set_text_frame(tags, TKEY, doc.get("musical_key"))
            _set_text_frame(tags, TLAN, doc.get("language"))
            _set_text_frame(tags, TSRC, doc.get("isrc"))

            composers = (doc.get("credits") or {}).get("composer")
            if isinstance(composers, str):
                composers = [composers]
            _set_text_frame(tags, TCOM, ", ".join(composers) if composers else None)

            # Persist BragiSrv match flag inside the MP3 as a custom TXXX frame too.
            for k in list(tags.keys()):
                if k.startswith("TXXX") and str(getattr(tags[k], "desc", "")).lower() == "bragi_match":
                    del tags[k]
            lib_doc = doc.get("library") or {}
            for k in list(tags.keys()):
                if k.startswith("TXXX") and str(getattr(tags[k], "desc", "")).lower() == "bragi_ignore":
                    del tags[k]
            if lib_doc.get("enrich_ignored"):
                tags.add(TXXX(encoding=3, desc="BRAGI_IGNORE", text=["1"]))

            if lib_doc.get("matched"):
                m_sources = lib_doc.get("match_sources") or []
                m_val = ",".join(m_sources) if m_sources else "1"
                tags.add(TXXX(encoding=3, desc="BRAGI_MATCH", text=[m_val]))

            # Lyrics: only touch if plain lyrics are present (avoid wiping unsynced external lyrics).
            plain_lyrics = (doc.get("lyrics") or {}).get("plain")
            if plain_lyrics:
                tags.delall("USLT")
                tags.add(USLT(encoding=3, lang="eng", desc="", text=str(plain_lyrics)))

            # Rating: replace only BragiSrv's POPM frame so other players' ratings remain.
            for k in list(tags.keys()):
                if k.startswith("POPM"):
                    frame = tags[k]
                    if getattr(frame, "email", "") == BRAGI_POPM_EMAIL:
                        del tags[k]
            stars = (doc.get("library") or {}).get("rating")
            if stars in STARS_TO_POPM:
                tags.add(POPM(email=BRAGI_POPM_EMAIL, rating=STARS_TO_POPM[stars], count=int((doc.get("library") or {}).get("play_count") or 0)))

            tags.save(str(path), v2_version=4, v1=2)
            return True

        # Generic easy tags for M4A / FLAC / Ogg.
        audio = mutagen.File(str(path), easy=True)
        if audio is None or audio.tags is None:
            return False
        t = audio.tags
        t["title"] = [str(doc["title"])] if doc.get("title") else []
        artists = doc.get("artists") or ([doc["artist"]] if doc.get("artist") else [])
        t["artist"] = [str(a) for a in artists]
        t["album"] = [str(doc["album"])] if doc.get("album") else []
        t["genre"] = [str(g) for g in (doc.get("genres") or [])]
        date_val = doc.get("release_date") or (str(doc["year"]) if doc.get("year") else None)
        if date_val:
            t["date"] = [str(date_val)]
        if doc.get("track_number") is not None:
            t["tracknumber"] = [str(doc["track_number"])]
        audio.save()
        return True
    except Exception:
        return False


def embed_artwork(path: Path, image_bytes: bytes, mime_type: str = "image/jpeg") -> bool:
    """Embed cover art into an audio file (replacing any existing front cover).

    Supports MP3 (ID3 APIC), FLAC (pictures), and M4A/MP4 (covr). Returns True on success.
    """
    if not image_bytes or not mime_type.startswith("image/"):
        return False
    path = Path(path)
    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            try:
                tags = ID3(str(path))
            except Exception:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime_type, type=3, desc="Cover", data=image_bytes))
            tags.save(str(path), v2_version=4, v1=2)
            return True

        if suffix == ".flac":
            from mutagen.flac import FLAC, Picture

            f = FLAC(str(path))
            f.clear_pictures()
            pic = Picture()
            pic.type = 3
            pic.mime = mime_type
            pic.desc = "Cover"
            pic.data = image_bytes
            f.add_picture(pic)
            f.save()
            return True

        if suffix in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover

            m = MP4(str(path))
            if m.tags is None:
                m.add_tags()
            fmt = MP4Cover.FORMAT_PNG if "png" in mime_type.lower() else MP4Cover.FORMAT_JPEG
            m.tags["covr"] = [MP4Cover(image_bytes, imageformat=fmt)]
            m.save()
            return True

        return False
    except Exception:
        return False
