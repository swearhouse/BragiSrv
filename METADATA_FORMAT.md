# BragiSrv Metadata & Playlist Format (`schema_version: 1`)

This document is the integration contract for **any external audio player app** that wants to read audio files and rich metadata — either **directly from the music share** (local/NFS folder) or **over HTTP** from BragiSrv.

## 1. Design choices & guarantees

- **Plain JSON on the share, not a database on NFS.**
  - SQLite databases stored on an NFS share are risky when read/written by more than one machine or process (byte-range locking over NFS is unreliable and can corrupt the DB).
  - JSON files are written **atomically** (write temp file in the same folder, then `os.replace`). Readers never see a half-written file.
  - Metadata lives **next to the audio it describes**, so copying a folder of MP3s to another machine or player keeps its metadata.
- **Every document is self-describing:**
  - `kind`: `"song"`, `"playlist"`, or `"catalog"`
  - `schema_version`: integer (`1` currently)
  - `id`: immutable UUID string (never reused, never changes on tag edits or file renames)
- **Predictable shape:** every documented field is always present in documents written by BragiSrv. Unset values are `null` (scalars), `[]` (lists), or `{}` (objects). You don't need defensive `obj.get(...)` chains.
- **Extensible without breaking:**
  - Every object has `extra` (`{}` by default) reserved for custom app-specific data, and `additionalProperties: true` (unknown keys are allowed).
  - BragiSrv **never strips unknown keys** — not in `extra`, not in `tracks[].extra`, and not even custom top-level keys another app adds by editing a JSON file directly.
- **Relative paths:** all paths stored inside metadata (`audio.path`, `artwork.path`, `cover_art.path`) are POSIX-style paths (`/`-separated) **relative to the music share root (`MUSIC_DIR`)**.
  - So `"/mnt/music"` on Linux, `"/Volumes/music"` on macOS, and `"Z:/Music"` on Windows can all open the same song with `os.path.join(mount_root, song["audio"]["path"])`.

## 2. Files on the music share

```
<MUSIC_DIR>/                              # The music share root (e.g. /mnt/music)
  trk_zFv2tt8dNo0.mp3                     # Audio file (named trk_<youtube_video_id>.mp3)
  trk_zFv2tt8dNo0.mp3.json                # Song sidecar document (kind="song")
  bragi-catalog.json                      # Aggregate snapshot (kind="catalog", derived cache)
  .bragisrv/
    playlists/
      8d1b6f7c-....json                   # One Playlist document per file (kind="playlist")
```

> **Important for players:** BragiSrv names downloaded files `trk_<youtube_id>.mp3` (e.g. `trk_zFv2tt8dNo0.mp3`) so filenames never collide and are safe on any filesystem. **Do not show the filename as the track name in your player UI** — always display `song.title` and `song.artist` from the metadata (or embedded ID3 tags). Filenames of pre-existing MP3s scanned from your share are kept as-is.

| Artifact | Location | What it contains | Who writes it |
| --- | --- | --- | --- |
| **Song sidecar** | `<audio filename>.json` right next to the audio file (e.g. `trk_zFv2tt8dNo0.mp3.json`, *not* `trk_zFv2tt8dNo0.json`) | Full `SongMetadata` for that track | BragiSrv (and you, if you edit carefully) |
| **Playlist file** | `.bragisrv/playlists/<playlist_id>.json` | Full `Playlist` document | BragiSrv |
| **`bragi-catalog.json`** | `<MUSIC_DIR>/bragi-catalog.json` (share root) | `{"schema_version": 1, "kind": "catalog", "generated_at": "...", "songs": [...], "playlists": [...]}` | BragiSrv (derived snapshot) |

**Tip for large libraries over NFS:** reading `bragi-catalog.json` once (a single file read) is much faster than opening 5,000 sidecar files over NFS. BragiSrv refreshes it atomically after every change, and `generated_at` only changes when content changes. If you need hard guarantees of up-to-the-second freshness (e.g. another app edited files directly on the share), read sidecars directly or call `POST /api/v1/library/scan`.

## 3. How to consume metadata

### Option A: Read the share directly (no server needed)

1. Mount/access the music share in your player app (NFS mount, SMB mount, USB copy, etc.).
2. Read `bragi-catalog.json` for instant startup, or walk audio files and load `<audio_path> + ".json"` if you want strictly per-file reads.
3. Build an in-memory index `songs_by_id = {song["id"]: song for song in songs}`.
4. Resolve audio paths via `os.path.join(share_root, song["audio"]["path"])`.
5. Play audio with your audio engine (BASS, libmpv, pygame, AVPlayer, Media3/ExoPlayer, Web Audio, HTMLAudioElement, etc.). Cover art is embedded in the MP3 (read via `artwork.embedded` with your tag library) or available via `artwork.path` / HTTP artwork URL.

### Option B: Read via BragiSrv HTTP API (`/api/v1/...`)

Every `/api/v1/...` response uses the **exact same JSON schema** plus two optional convenience fields added on the fly (never written to disk):
- `audio.stream_url` — ready-to-use URL path to stream the audio, e.g. `"/media/Artist%20-%20Title.mp3"`. Supports **HTTP `Range` requests (`206 Partial Content`)** so players can seek without downloading the whole file first.
- `artwork.url` — `"/api/v1/songs/<id>/artwork"` when artwork exists (embedded in MP3 or an image file), `null` otherwise.

Example full audio URL in a browser/mobile player:
`player.src = "http://<server>:8080" + song.audio.stream_url`

## 4. Song metadata structure (`SongMetadata`)

All fields listed below are always present in documents produced by BragiSrv.

### Identity & musical tags (top level)

| Field | Type | Notes |
| --- | --- | --- |
| `schema_version` | `int` | `1` |
| `kind` | `"song"` | Document discriminator |
| `id` | `string` | Immutable UUID. **Use this to reference songs from playlists or your own app's DB.** |
| `title` | `string` | Clean song title (never empty) |
| `artist` | `string \| null` | Display artist string, e.g. `"Daft Punk, Guest"` |
| `artists` | `string[]` | Individual credited artists, e.g. `["Daft Punk", "Guest"]` |
| `album` | `string \| null` | Album name |
| `album_artist` | `string \| null` | Album artist (for compilations) |
| `track_number` | `int \| null` | Track number on disc |
| `disc_number` | `int \| null` | Disc number |
| `genres` | `string[]` | Genres from ID3 tags / YouTube metadata |
| `tags` | `string[]` | **User/library tags** (e.g. `"workout"`, `"favorites"`) — separate from YouTube tags |
| `mood` | `string[]` | Mood labels |
| `year` | `int \| null` | Release year (derived from `release_date`) |
| `release_date` | `string \| null` | `"YYYY-MM-DD"` or `"YYYY"` |
| `bpm` | `number \| null` | Tempo |
| `musical_key` | `string \| null` | Musical key (ID3 `TKEY`), e.g. `"F#m"` |
| `language` | `string \| null` | Language code (ID3 `TLAN`) |
| `isrc` | `string \| null` | ISRC code (ID3 `TSRC`) |
| `external_ids` | `object` | Service IDs from enrichment, e.g. `musicbrainz_recording`, `musicbrainz_release`, `musicbrainz_artist`, `deezer_track`, `deezer_album`, `deezer_artist` |
| `credits` | `object` | Role -> credit(s), e.g. `{"composer": ["Thomas Bangalter"]}` — free-form keys allowed |
| `extra` | `object` | **Your custom key/value data goes here.** Preserved verbatim by BragiSrv. |

### Nested objects

- **`lyrics`**: `{ "plain": string | null, "synced": [{"time_ms": int, "text": string}] | null }`
  - `plain` is populated from embedded `USLT` lyrics tags when present.
  - `synced` is ready for time-synced lyrics (`time_ms` in milliseconds, sorted ascending; extra keys like word timings are allowed).
- **`audio`** (technical file info for your player engine — `path` and `filename` cannot be changed via PATCH):
  - `path` (relative POSIX path to audio), `filename`, `container` (e.g. `"mp3"`), `codec` (e.g. `"mp3"`)
  - `duration` (`float` seconds | `null`), `bitrate` (`int` bps | `null`), `sample_rate` (`int` Hz | `null`), `channels` (`int` | `null`)
  - `size_bytes` (`int`), `lossless` (`bool`), `mtime` (`float` Unix seconds of audio file modification)
  - `replaygain_track_gain_db` (`float` | `null`) — loudness compensation from `TXXX:replaygain_track_gain`
- **`artwork`**: `{ "embedded": bool, "mime_type": string | null, "path": string | null }` (`url` added by HTTP API).
- **`playback`** (player hints — editable via PATCH):
  - `trim_start_ms` (`int`, default `0`): start playback at this offset (handy for skipping silence/fake intros in YouTube rips).
  - `trim_end_ms` (`int | null`, default `null`): stop at this offset (`null` = play to end).
- **`source`** (origin metadata — for downloads from BragiSrv this is rich YouTube info; for pre-existing MP3s on your share it's `null`s with empty lists):
  - `provider` (`"youtube"` or other extractor name), `id` (YouTube video ID), `url`
  - `title` (**original, unmodified YouTube title** — preserved even if `title` was cleaned)
  - `channel`, `channel_id`, `channel_url`, `upload_date` (`YYYY-MM-DD`), `duration` (original video seconds)
  - `description` (full YouTube description — great for "more info" screens or extracting timestamps/credits), `thumbnail_url`
  - `tags` (YouTube tags), `categories` (YouTube categories)
- **`library`** (player/library state — updated via API or directly in sidecars):
  - `date_added` (ISO-8601 UTC, e.g. `"2026-12-28T17:05:00Z"`), `last_played_at` (ISO string | `null`)
  - `rating` (`1`–`5` | `null`, `null` = unrated), `favorite` (`bool`)
  - `matched` (`bool`, default `false`): `true` once matched by online metadata enrichment (MusicBrainz/Deezer). Also written inside MP3 files as ID3 `TXXX:BRAGI_MATCH` so it survives without the sidecar.
  - `enrich_ignored` (`bool`, default `false`): when `true`, **bulk Enrich library runs skip this song** (even with `only_unenriched=false`) so unmatchable songs don't keep getting searched or proposed. Also stored in MP3 `TXXX:BRAGI_IGNORE`. Manual matching and explicit per-song enrich (`POST /api/v1/songs/<id>/enrich`) still work on ignored songs. Toggle via `POST /api/v1/songs/<id>/ignore` (`{"ignored": true/false}`) or `PATCH` `{"library": {"enrich_ignored": ...}}`; filter via `GET /api/v1/songs?enrich_ignored=true`. Setting `ignored=true` also removes any pending review proposals for that song.
  - `matched_at` (`string | null` ISO timestamp) and `match_sources` (`string[]`, e.g. `["deezer", "musicbrainz"]`). Filter songs via `GET /api/v1/songs?matched=true`.
  - `play_count` (`int`, default `0`), `skip_count` (`int`, default `0`)
  - `notes` (`string | null` — personal notes)

### Example `Song` document (`trk_zFv2tt8dNo0.mp3.json`)

```json
{
  "schema_version": 1,
  "kind": "song",
  "id": "5b7f9c2e-1a4b-4e8f-9c3d-2a6b8d1e0f11",
  "title": "Never Gonna Give You Up",
  "artist": "Rick Astley",
  "artists": ["Rick Astley"],
  "album": "Whenever You Need Somebody",
  "album_artist": "Rick Astley",
  "track_number": 2,
  "disc_number": 1,
  "genres": ["Electronic", "House"],
  "tags": ["party", "favorites"],
  "mood": ["uplifting"],
  "year": 1987,
  "release_date": "1987-11-16",
  "bpm": 123,
  "musical_key": "F#m",
  "language": "en",
  "isrc": "GBDUW0100012",
  "external_ids": { "musicbrainz_recording": "6c8d..." },
  "credits": { "composer": ["Thomas Bangalter", "Guy-Manuel de Homem-Christo"] },
  "lyrics": {
    "plain": "One more time\nWe're gonna celebrate",
    "synced": [
      { "time_ms": 12400, "text": "One more time" },
      { "time_ms": 15200, "text": "We're gonna celebrate" }
    ]
  },
  "audio": {
    "path": "trk_zFv2tt8dNo0.mp3",
    "filename": "trk_zFv2tt8dNo0.mp3",
    "container": "mp3",
    "codec": "mp3",
    "duration": 213.08,
    "bitrate": 320000,
    "sample_rate": 44100,
    "channels": 2,
    "size_bytes": 8523280,
    "lossless": false,
    "mtime": 1735390000.0,
    "replaygain_track_gain_db": null
  },
  "artwork": { "embedded": true, "mime_type": "image/jpeg", "path": null },
  "playback": { "trim_start_ms": 0, "trim_end_ms": null },
  "source": {
    "provider": "youtube",
    "id": "zFv2tt8dNo0",
    "url": "https://www.youtube.com/watch?v=zFv2tt8dNo0",
    "title": "Rick Astley - Never Gonna Give You Up (Official Music Video)",
    "channel": "Rick Astley",
    "channel_id": "UCuAXFkgsw1L7xaCfnd5JJOw",
    "channel_url": "https://www.youtube.com/channel/UCuAXFkgsw1L7xaCfnd5JJOw",
    "upload_date": "2009-10-25",
    "duration": 213.0,
    "description": "Official video...",
    "thumbnail_url": "https://i.ytimg.com/vi/zFv2tt8dNo0/maxresdefault.jpg",
    "tags": ["rick astley", "never gonna give you up", "pop"],
    "categories": ["Music"]
  },
  "library": {
    "date_added": "2026-12-28T17:05:00Z",
    "rating": 5,
    "favorite": true,
    "play_count": 12,
    "skip_count": 0,
    "last_played_at": "2026-12-28T18:20:00Z",
    "notes": null
  },
  "extra": {}
}
```

## 5. Playlists & the many-to-many model

### Why playlists store `song_id` references (not embedded song copies)

A playlist never duplicates a song's title/artist/duration. Instead, `playlist.tracks` is an **ordered list of junction entries** referencing `song.id`:

- **One song in many playlists:** include the same `song_id` in the `tracks` arrays of as many playlist files as you want. Its metadata lives in one place (`Song.mp3.json`), so editing a song's tags or cover art updates it everywhere at once.
- **Different positions per playlist:** `song A` can be track #1 in `"Workout"` and track #15 in `"Chill"`.
- **Order & position:** the order of the `tracks` **array is authoritative**. `position` always equals the entry's 0-based index in `tracks` (kept in sync by BragiSrv) so SQL importers have an explicit column too.
- **Per-playlist-entry metadata:** each track entry has `notes` and its own `extra` object — so a song can have playlist-specific notes or overrides without affecting it in other playlists.

```json
{
  "schema_version": 1,
  "kind": "playlist",
  "id": "8d1b6f7c-2c3d-4e5f-8a9b-0c1d2e3f4a5b",
  "name": "Road Trip",
  "description": "Long drives",
  "tags": ["driving"],
  "cover_art": { "song_id": "5b7f9c2e-1a4b-4e8f-9c3d-2a6b8d1e0f11", "path": null, "url": null },
  "smart": null,
  "created_at": "2026-12-28T17:10:00Z",
  "updated_at": "2026-12-28T17:12:00Z",
  "tracks": [
    {
      "song_id": "5b7f9c2e-1a4b-4e8f-9c3d-2a6b8d1e0f11",
      "position": 0,
      "added_at": "2026-12-28T17:10:05Z",
      "notes": null,
      "extra": {}
    }
  ],
  "extra": {}
}
```

Notes on special playlist fields:
- `cover_art.song_id`: if set, use that song's artwork as the playlist cover (plus `path` / `url` fallbacks).
- `smart`: `null` for manual playlists (reserved for future smart-playlist rules).
- **Deleted audio files:** if an MP3 disappears from the share, playlists are *not* silently rewritten (the file might be on an unplugged drive!). `GET /api/v1/playlists/<id>/tracks` simply skips missing IDs in `songs` and lists them in `missing_song_ids` so your player never crashes.

### If your player app uses SQLite internally

`catalog.json` or the `/api/v1` responses import directly into three normalized tables (a classic **many-to-many join table**):

```sql
CREATE TABLE songs (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  artist TEXT,
  duration REAL,
  path TEXT NOT NULL,
  metadata_json TEXT NOT NULL      -- full SongMetadata JSON verbatim for rich fields
);

CREATE TABLE playlists (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  metadata_json TEXT NOT NULL
);

-- Junction table: one song can appear in many playlists.
CREATE TABLE playlist_tracks (
  playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
  song_id     TEXT NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
  position    INTEGER NOT NULL,
  PRIMARY KEY (playlist_id, position)
);

CREATE INDEX idx_playlist_tracks_song ON playlist_tracks(song_id);
```

Import each `playlist["tracks"]` entry as `(playlist_id, entry["song_id"], entry["position"])`. (`PRIMARY KEY (playlist_id, song_id)` would prevent a song appearing twice in the *same* playlist; BragiSrv's default add is deduplicated per playlist unless `allow_duplicates=true`.)

## 6. Reading examples for your player app

### Python — local files on the share (no HTTP, no dependencies beyond stdlib)

```python
import json
from pathlib import Path

share_root = Path("/mnt/music")  # or r"Z:\Music" on Windows

# Fast startup from the derived catalog snapshot:
catalog = json.loads((share_root / "bragi-catalog.json").read_text(encoding="utf-8"))
songs_by_id = {s["id"]: s for s in catalog["songs"]}

# Build a playback queue for any playlist:
playlist = next(p for p in catalog["playlists"] if p["name"] == "Road Trip")

queue = []
for entry in playlist["tracks"]:
    song = songs_by_id.get(entry["song_id"])
    if not song:
        continue  # file not currently on the share
    audio_file = share_root / Path(song["audio"]["path"])
    queue.append({
        "id": song["id"],
        "file": str(audio_file),
        "title": song["title"],
        "artist": song["artist"],
        "duration": song["audio"]["duration"],
        "start_ms": song["playback"]["trim_start_ms"],
        "end_ms": song["playback"]["trim_end_ms"],
        "extra": {**song["extra"], **entry["extra"]},  # merge global + per-playlist custom data
    })
```

Reading a single song's sidecar by audio path:

```python
sidecar = Path(str(audio_path) + ".json")
if sidecar.exists():
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
```

### TypeScript / JavaScript — via HTTP (`schemas/types.ts` included)

```ts
import type { Catalog, Playlist, SongMetadata } from "./schemas/types";

const BASE = "http://192.168.1.50:8080";

// 1) Fetch a playlist's songs already ordered and resolved to full song objects:
async function loadPlaylistQueue(playlistId: string): Promise<SongMetadata[]> {
  const res = await fetch(`${BASE}/api/v1/playlists/${playlistId}/tracks`);
  const data: { songs: SongMetadata[]; missing_song_ids: string[] } = await res.json();
  return data.songs;
}

// 2) Enqueue into an <audio> element using stream_url (Range-enabled seeking):
const songs = await loadPlaylistQueue("8d1b6f7c-...");
const audio = new Audio(BASE + songs[0].audio.stream_url);
audio.currentTime = songs[0].playback.trim_start_ms / 1000;
await audio.play();

// 3) Report a completed play so play_count / last_played_at stay accurate:
await fetch(`${BASE}/api/v1/songs/${songs[0].id}/played`, { method: "POST" });
```

## 7. HTTP API reference (`/api/v1`)

Base URL is `http://<server>:<port>` (default port `8080`).

### Discovery, schemas & catalog

| Method & Path | Description |
| --- | --- |
| `GET /api/v1/info` | API/schema versions, paths on the share, storage conventions |
| `GET /schemas/song.schema.json` | JSON Schema (Draft 2020-12) for songs |
| `GET /schemas/playlist.schema.json` | JSON Schema for playlists |
| `GET /schemas/catalog.schema.json` | JSON Schema for catalog snapshot |
| `GET /api/v1/catalog` | Full catalog snapshot `{schema_version, kind, generated_at, songs: [...], playlists: [...]}` (songs include `stream_url`) |
| `POST /api/v1/library/scan` | Rescan share. Optional body `{"reload_tags": true}` to re-import embedded ID3 tags over sidecar values. Returns stats. |
| `GET /api/v1/library/status` | Scan state, song/playlist counts, file locations |
| `GET /api/v1/options` · `PUT`/`PATCH /api/v1/options` | Server options (stored in `.bragisrv/options.json`). Currently `cors_origins`: list of allowed CORS origin strings (`*` for any) or string list to update. |

### Songs

| Method & Path | Description |
| --- | --- |
| `GET /api/v1/songs` | List songs. Query params below. Response: `{total, offset, limit, count, songs: [...]}` |
| `GET /api/v1/songs/<song_id>` | Full song document (plus `stream_url`, `artwork.url`) |
| `PATCH /api/v1/songs/<song_id>` | Partial update. Deep-merges `extra`, `library`, `playback`, `lyrics`, etc. Protects `id` and `audio.path`. Writes ID3 tags too unless `"sync_id3": false` in body. Returns updated song. |
| `POST /api/v1/songs/<song_id>/played` | Increments `play_count` atomically and sets `last_played_at`. Optional body `{"increment": 1, "played_at": "2026-12-28T20:00:00Z"}`. Returns updated song. |
| `GET /api/v1/songs/<song_id>/artwork` | Returns embedded/file cover art bytes (`image/jpeg`, `image/png`, …) or 404 if none. |
| `DELETE /api/v1/songs/<song_id>` | Removes sidecar metadata from library. **Audio file is kept** unless `?delete_audio=true`. With `delete_audio=true`, permanently deletes the MP3 **and** sidecar `.json` from the share, removes the song from all playlists and `bragi-catalog.json`, and clears pending review proposals. Returns `{deleted, audio_deleted, sidecar_deleted, playlists_updated, warnings}`. |

`GET /api/v1/songs` query parameters:
- `q` — case-insensitive search across title, artist, album, filename, tags, genres
- `artist`, `album` — substring match; `genre`, `tag` — exact (case-insensitive) membership match
- `favorite` — `true`/`false`
- `playlist_id` — songs in that playlist, **in playlist order** (unless `sort` is also given)
- `sort` — `title` (default), `artist`, `album`, `year`, `duration`, `date_added`, `play_count`, `last_played_at`, `track_number`; `order` — `asc` (default) or `desc` (`null` values always sort last)
- `limit` & `offset` — pagination (`total` is always the full match count)
- `compact=1` — returns full schema-valid song objects with heavy text fields nulled out (`source.description = null`, `lyrics = {plain: null, synced: null}`) — much lighter for loading 5,000-item track lists over Wi-Fi!

### Playlists

All playlist create/update/membership endpoints return the **canonical Playlist document** (validate with `playlist.schema.json`).

| Method & Path | Body / Params | Description |
| --- | --- | --- |
| `GET /api/v1/playlists` | optional `?contains=<song_id>` | List playlists (sorted by name). `?contains=` returns only playlists featuring that song. Response `{count, playlists}`. |
| `POST /api/v1/playlists` | `{name, description?, tags?, extra?, song_ids?}` | Create playlist -> **201** playlist doc. |
| `GET /api/v1/playlists/<playlist_id>` | | Get playlist document (404 if missing). |
| `PATCH /api/v1/playlists/<playlist_id>` | `{name?, description?, tags?, cover_art?, extra?, ...}` | Update playlist fields (`extra` deep-merged; unknown top-level keys preserved). |
| `DELETE /api/v1/playlists/<playlist_id>` | | Delete playlist JSON file. **MP3 files are never deleted.** -> `{deleted: true, id}`. |
| `GET /api/v1/playlists/<playlist_id>/tracks` | | Resolved queue: `{playlist, count, songs: [full song docs in playlist order], missing_song_ids}`. |
| `POST /api/v1/playlists/<playlist_id>/songs` | `{song_ids: [...], position?: int, allow_duplicates?: bool}` | Add songs (skips ones already in the playlist unless `allow_duplicates: true`). Optional `position` inserts at index (0-based). |
| `PUT /api/v1/playlists/<playlist_id>/songs` | `{song_ids: [...]}` | **Replace/reorder full tracklist** (send new ordered `song_ids` after drag-and-drop). Preserves `added_at` for already-present songs, reindexes `position` 0..N-1. |
| `DELETE /api/v1/playlists/<playlist_id>/songs/<song_id>` | | Remove song from this playlist (other playlists unaffected), reindex positions. |

Errors return JSON `{"error": "human readable message"}` with HTTP status `400` (invalid value/unknown `song_id` in body), `404` (unknown song/playlist ID in path), or `409` (scan already running).

**Optional login:** when enabled via `/options` or `.bragisrv/auth.json` (`{"enabled": true, "protect_api": false, "users": [...]}`, cleartext), website pages redirect to `/login`. When `"protect_api": true` (default `false` so phone/player API clients work without login), `/api/...`, `/media/...`, and `/schemas/...` also return `401` JSON unless the request carries a valid session cookie (`POST /login`) or HTTP Basic auth (`Authorization: Basic …`). `/api/v1/auth` always requires login. CORS preflight `OPTIONS` and `/healthz` stay unauthenticated. User-management endpoints: `GET`/`PUT`/`PATCH /api/v1/auth` (also require auth once login is enabled; allow bootstrap when disabled).

**CORS for browser-based client apps:** by default no `Access-Control-Allow-Origin` headers are sent (same-origin and native apps are unaffected). Configure allowed origins on **`/options`** (or via `PUT /api/v1/options` / `CORS_ALLOWED_ORIGINS` env var). Changes apply live without restarting: matching origins receive `Access-Control-Allow-Origin` (plus `Vary: Origin`) on API/media/schema responses including error responses, CORS preflight `OPTIONS` responses (mirroring `Access-Control-Request-Headers` and allowing `GET, POST, PATCH, PUT, DELETE, OPTIONS`), and `Access-Control-Expose-Headers: Content-Length, Content-Range, Accept-Ranges, Content-Type` so audio seeking works cross-origin.

### Metadata enrichment (`extra.enrichment`) and enrichment endpoints

Running metadata enrichment via the **Enrich metadata** card in the UI or `/api/v1/enrich` populates `bpm`, `isrc`, `genres`, `album`, `release_date`/`year`, `external_ids` (MusicBrainz + Deezer IDs) and embedded cover art (`artwork.embedded = true`). Each song records a provenance block in `extra.enrichment`:

```json
{
  "status": "matched",
  "sources": ["deezer", "musicbrainz"],
  "score": 0.97,
  "deezer_score": 0.97,
  "musicbrainz_score": 0.99,
  "overwrite": false,
  "enriched_at": "2026-12-28T20:15:30Z"
}
```

- `status` is `"matched"` or `"no_match"`. `sources` lists which services contributed (`"deezer"`, `"musicbrainz"`).
- `/api/v1/enrich` endpoints:
  - `POST /api/v1/enrich` (`{song_ids?, sources?, overwrite?, fetch_artwork?, only_unenriched?, min_score?}`) -> **201** job object.
  - `GET /api/v1/enrich` -> `{count, active, jobs}`; `GET /api/v1/enrich/<job_id>` -> single job (`status` `queued|running|completed|cancelled|error`, `processed`, `total`, `progress`, `current_title`, `current_step`, `matched_count`, `unmatched_count`, `error_count`, `results`).
  - `POST /api/v1/enrich/<job_id>/cancel` -> cancel job; `POST /api/v1/songs/<song_id>/enrich` -> enqueue a single-song job.

## 8. Metadata provenance & precedence

- **New downloads via BragiSrv:**
  - `source` is filled from yt-dlp's metadata (video ID, URL, original title, channel info, ISO upload date, duration, description, thumbnail, tags, categories).
  - Clean `title` / `artist`: uses YouTube Music `track`/`artist`/`artists` when available. Otherwise splits `"Artist - Title"` on `" - "`, strips trailing boilerplate like `(Official Music Video)` / `(Official Audio)` from `title` (original kept in `source.title`), and cleans `"- Topic"` from channel names. You can always edit afterwards.
  - `audio` tech fields (`duration`, `bitrate`, `sample_rate`, `channels`, `codec`) and `artwork.embedded` are read from the actual converted MP3 after ffmpeg finishes.
  - Sidecar is written and catalog refreshed as soon as each job finishes.
- **Pre-existing MP3s on your share:** the initial background scan (or `POST /api/v1/library/scan`) imports embedded ID3 tags into sidecars via `mutagen`: title, artists, album, album artist, track/disc numbers, genres, release date/year, BPM, key, language, ISRC, composer, lyrics (`USLT`), rating (`POPM` 0–255 mapped to 1–5 stars), ReplayGain gain, MusicBrainz IDs, and cover art presence/mime.
  - Once a sidecar exists, **the sidecar is authoritative** — edits you make aren't overwritten by stale ID3 tags. Use `POST /api/v1/library/scan {"reload_tags": true}` if you edited tags in another program and want to force re-import.
- **Editing tags via `PATCH`:** updates both the sidecar and the MP3's embedded ID3 tags (so Windows Explorer, VLC, and other players see them too). BragiSrv manages its own `POPM` rating frame (`email="bragisrv"`) and leaves other players' `POPM` frames intact.
- **File renames on the share:** if you rename an MP3 on the NAS, the next scan matches the orphan sidecar (by stem or exact size + mtime) and **keeps the same `song.id`** — so all playlists containing that song keep working!

## 9. Writing files from another app (do's & don'ts)

If your app writes JSON files directly onto the share rather than using HTTP:

- **DO** write atomically: write to `<target>.tmp` then rename over the target (`os.replace`, `fs.rename`, `Files.move(..., ATOMIC_MOVE)`). Never write partial JSON in place.
- **DO** preserve existing keys you don't recognize, and keep `id` immutable. Put your own state in `extra`.
- **DO** reference songs in playlists by `song_id` (never by file path — paths change on renames).
- **DON'T** write to sidecars/playlists at the exact same instant BragiSrv writes them (writes are atomic so neither corrupts the file, but last-writer-wins applies per file). Calling `POST /api/v1/library/scan` after external bulk edits makes BragiSrv reload them immediately.
- **Configuration toggles:**
  - `WRITE_SIDECARS=0` disables writing sidecar `.json` files (sidecars are enabled by default — set to `1`/`true` for maximum player compatibility).
  - `SYNC_ID3=0` disables writing tag changes back into MP3 files (enabled by default).
