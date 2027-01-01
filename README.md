# BragiSrv

A small self-hosted web app that downloads YouTube audio with **yt-dlp** and writes **MP3** files straight to your music share (NFS mount, mapped drive, or UNC path).

## Features

- Web UI to paste one or many YouTube links (`watch`, `youtu.be`, Shorts, Music links, playlists).
- Background download queue (configurable concurrency) — submitting links never blocks the browser.
- Live progress bars with speed, ETA, playlist position, and **Cancel** support.
- Converts to MP3 (128–320 kbps) with **ffmpeg**, and embeds title/artist metadata and cover art.
- Skips songs that already exist on disk instead of overwriting them.
- Shows your music share's library with instant client-side filtering and a built-in audio player.
- Cross-platform-safe filenames (`windowsfilenames`) so files work over NFS and SMB/Windows.
- **Rich, extensible JSON metadata for external player apps** — per-song sidecars (`Song.mp3.json`), playlists with many-to-many song membership, and an all-in-one `bragi-catalog.json` snapshot on the share, plus a matching HTTP API (`/api/v1/...`).
  - **See [`METADATA_FORMAT.md`](METADATA_FORMAT.md) for the full schema, examples, and integration guide** (including TypeScript types in `schemas/types.ts` and JSON Schema files in `schemas/`).

## How it writes to NFS

The app writes to a normal directory (`MUSIC_DIR`). On a Linux server you mount the NFS export to a local path (for example `/mnt/music`) and point BragiSrv at it — either directly (bare metal / systemd) or by bind-mounting it into the container (`/mnt/music:/music`).

## Quick start with Docker (recommended on a server)

1. **Install Docker + Docker Compose** and **ffmpeg is already included in the image**.

2. **Mount your NFS share on the host** (skip if already mounted):

   ```bash
   sudo mkdir -p /mnt/music
   sudo mount -t nfs nas.example.com:/volume1/music /mnt/music
   ```

   To mount it automatically at boot, add to `/etc/fstab`:

   ```fstab
   nas.example.com:/volume1/music  /mnt/music  nfs  defaults,_netdev  0  0
   ```

3. **Configure and start BragiSrv**:

   ```bash
   cp .env.example .env
   # Edit .env and set NFS_MOUNT_PATH=/mnt/music (and PORT if you don't want 8080).
   docker compose up -d --build
   ```

4. Open **`http://<server-ip>:8080`**.

### NFS permissions note (important)

Many NAS devices enable **`root_squash`** on NFS exports, which maps root to `nobody` and blocks writes. If the UI says the music folder is not writable (or jobs fail with permission errors):

- Give the directory write access for a regular user/group on the NAS, and uncomment `user: "1000:1000"` in `docker-compose.yml` (using your user's UID:GID), **or**
- Adjust the NFS export permissions / squash settings on your NAS for the server's IP.

### Alternative: Docker mounts NFS directly

If you don't want to mount NFS on the host first, see the commented `driver_opts: type: nfs` block at the bottom of `docker-compose.yml`. Docker then mounts the NFS export straight into `/music`.

## Test locally on Windows (this PC)

The easiest way on this machine — `ffmpeg` is already downloaded to `tools/ffmpeg` and Python dependencies are already in `.venv`:

- **Double-click `start-local.bat`**, or in PowerShell run:
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1
  ```
- Opens `http://127.0.0.1:8080` in your browser and saves test downloads to **`local-music\`** inside this project (keeping your real NFS share untouched).
- To point it at another folder (including a mapped NFS drive or UNC path):
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1 -MusicDir "Z:\Music" -Port 8080
  ```

## Deploy on CasaOS

See **[`CASAOS_SETUP.md`](CASAOS_SETUP.md)** for a step-by-step guide tailored to CasaOS (mounting NFS on the host, building the `bragisrv:local` image over SSH, and importing the app with an icon into CasaOS via **Install a customized App**).

Quick summary on your Windows PC:
1. Run `.\build-deploy-zip.ps1` to create `BragiSrv-casaos.zip` (already generated in the project root) and keep `icon.png` handy.
2. Follow `CASAOS_SETUP.md` Steps 1–3 and paste `casaos/docker-compose.casaos.yml` into CasaOS's custom app installer.

## Run without Docker

You need **Python 3.10+**, **ffmpeg** (on `PATH`), and the NFS share mounted.

### Linux

```bash
sudo apt install ffmpeg python3-venv   # Debian/Ubuntu

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export MUSIC_DIR=/mnt/music
python app.py
```

Optional systemd unit (`/etc/systemd/system/bragisrv.service`):

```ini
[Unit]
Description=BragiSrv YouTube downloader
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/bragisrv
Environment=MUSIC_DIR=/mnt/music
Environment=PORT=8080
ExecStart=/opt/bragisrv/.venv/bin/python /opt/bragisrv/app.py
Restart=on-failure
# User=youruser

[Install]
WantedBy=multi-user.target
```

### Windows

Mount the NFS share as a drive letter (e.g. `Z:`) or use a UNC path (`\\server\music`).

```powershell
# Install ffmpeg once (if you don't have it):
winget install --id Gyan.FFmpeg -e

py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
$env:MUSIC_DIR = "Z:\Music"
.\.venv\Scripts\python app.py
```

By default BragiSrv runs on `http://0.0.0.0:8080` using the **waitress** WSGI server (single process, multi-threaded — required so all threads share one in-memory queue; don't run multiple worker processes against the same app instance).

## Configuration (environment variables)

| Variable | Default | Description |
| --- | --- | --- |
| `MUSIC_DIR` | `./music` (`/music` in Docker) | Folder where MP3s are saved (your mounted NFS share). |
| `HOST` | `0.0.0.0` | Listen address. |
| `PORT` | `8080` | Listen port. |
| `MAX_CONCURRENT_DOWNLOADS` | `1` | Number of parallel downloads (1–8). Increase if the server has sufficient memory. |
| `AUDIO_FORMAT` | `mp3` | Default format: `mp3`, `m4a`, or `best` (no re-encode). |
| `AUDIO_QUALITY` | `320` | Default bitrate for mp3/m4a: `128`, `192`, `256`, `320`. |
| `YTDLP_COOKIES_FILE` | unset | Path to a `cookies.txt` file for YouTube authentication. |
| `YTDLP_PROXY` | unset | Proxy URL passed to yt-dlp. |
| `YTDLP_PLAYER_CLIENT` | unset | YouTube player client override (e.g. `mweb`, `tv`, `android`) for troubleshooting extractor blocks. |
| `FFMPEG_LOCATION` | unset | Path to `ffmpeg` binary if it isn't on `PATH`. |
| `WRITE_SIDECARS` | `1` (`true`) | Write `<audio>.json` sidecar metadata files onto the share. |
| `SYNC_ID3` | `1` (`true`) | Write metadata edits back into MP3 ID3 tags as well as sidecars. |
| `YTDLP_JS_RUNTIMES` | auto-detected (`deno`, `node`, `bun`) | Comma-separated JS runtimes for YouTube challenges, or `none` to disable. |
| `YTDLP_REMOTE_COMPONENTS` | `ejs:github` | Comma-separated yt-dlp remote components (lets Node fetch its EJS solver script; set `""` to disable). |
| `CORS_ALLOWED_ORIGINS` | unset (CORS off) | Initial comma-separated CORS origins on first start (overridden once saved via `/options` or `PUT /api/v1/options`). |
| `AUTH_JSON_FILE` | `<MUSIC_DIR>/.bragisrv/auth.json` | Path to the cleartext JSON users file for login. |
| `AUTH_DEFAULT_ENABLED` | `1` (enabled with `admin`/`admin`) | Set to `0` to start with login off when `auth.json` doesn't exist yet. |
| `SECRET_KEY` | auto-generated & saved on share | Flask session signing key (auto-persisted at `.bragisrv/flask_secret.key` so logins survive restarts). |

> **JavaScript runtime for YouTube (yt-dlp 2026+):** modern YouTube player extraction requires a JS runtime (**Deno >= 2.3** or **Node >= 22**) to solve YouTube's signature/`n` challenges and avoid missing formats. BragiSrv auto-detects `deno` / `node` on `PATH`. The Docker image bundles Deno automatically. On Windows/PC, Node 22+ or Deno on PATH is used automatically; Node's EJS solver script is fetched once from GitHub and cached (disable via `YTDLP_REMOTE_COMPONENTS=""` if you prefer offline-only).

## YouTube "Sign in to confirm you're not a bot"

Servers and datacenter/VPS IPs frequently get bot-checked by YouTube. If downloads fail with that message:

1. Export cookies from a browser where you are logged into YouTube using a browser extension such as **"Get cookies.txt LOCALLY"**, or with yt-dlp itself:
   ```bash
   yt-dlp --cookies-from-browser firefox --cookies cookies.txt --skip-download "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
   ```
2. Put `cookies.txt` next to `docker-compose.yml` and uncomment these two lines:
   - In `environment:` — `YTDLP_COOKIES_FILE: /config/cookies.txt`
   - In `volumes:` — `./cookies.txt:/config/cookies.txt:ro`
3. Restart: `docker compose up -d`.

> Keep `cookies.txt` private — it grants access to your YouTube account session. It is excluded from Docker build context and git via `.dockerignore` / `.gitignore`.

## Keeping yt-dlp up to date

YouTube changes its site often, and yt-dlp releases fixes regularly. Rebuild the image periodically to pull a fresh yt-dlp release:

```bash
docker compose build --no-cache
docker compose up -d
```

For bare-metal installs: `.venv/bin/pip install -U yt-dlp` (or `.\.venv\Scripts\python -m pip install -U yt-dlp` on Windows).

## Notes & behavior

- **Only YouTube URLs are accepted** (`youtube.com`, `youtu.be`, `youtube-nocookie.com` and subdomains) — validated on the server to prevent misuse.
- By default, a link that contains both a video and a playlist (`watch?v=...&list=...`) downloads **only that song** unless **Download full playlist** is checked.
- Filenames are always **`trk_<youtube_id>.mp3`** (e.g. `trk_zFv2tt8dNo0.mp3`) — short, filesystem-safe, collision-free, and naturally deduplicated. Human-readable `title` and `artist` are stored in the MP3's ID3 tags and sidecar JSON; the BragiSrv library list displays those titles rather than the `trk_...` filenames.
- Downloaded songs get ID3 metadata and embedded cover art; chapter markers from YouTube chapters are omitted.
- The queue is kept **in memory**: restarting the service clears job history, but files already written to the share stay there. Existing files are skipped rather than re-downloaded (`overwrites: False`).
- The library view scans `MUSIC_DIR` recursively (ignoring hidden folders, `@eaDir`, `#recycle`, etc.) and updates automatically when a download finishes.

### Deleting a song and its metadata
Click a song's **title** in the library list to open its metadata pop-up, then click the red **Delete…** button (top-right toolbar). A confirmation step inside the pop-up lists the exact files before anything is deleted:
- **Delete permanently** deletes the **MP3 audio file** and its **`.json` sidecar metadata file** from the music share (permanent on NFS — cannot be undone), removes the song from **all playlists** and `bragi-catalog.json`, clears any pending review proposals for it, and stops playback if it is currently playing.
- **Cancel** (or `Esc`) aborts without deleting anything.

## Metadata enrichment (Deezer, MusicBrainz + Discogs)

BragiSrv can look up song metadata online from **Deezer**, **MusicBrainz**, and **Discogs** — great for YouTube downloads whose tags only contain a video title and channel name. Deezer and MusicBrainz need no credentials. Discogs requires a personal access token, configured under **Options → Metadata services**.

### What it fills in
- **MusicBrainz:** canonical recording title & artists (when overwrite is enabled), studio album title (prefers Official, non-compilation `Album` releases over compilations), release year/date, **genres**, `musicbrainz_recording` / `musicbrainz_release` / `musicbrainz_artist` IDs in `external_ids`. Cover art fallback via **Cover Art Archive**.
- **Deezer:** `bpm`, `isrc`, high-resolution album cover art (embedded directly into MP3 ID3 `APIC` tags), `deezer_track` / `deezer_album` / `deezer_artist` IDs, track/disc numbers when Deezer's album matches the chosen album, and **album genres** (e.g. `Rock`, `Metal` from Deezer's album record). Genres prefer MusicBrainz when available, then Deezer album genres, then Discogs genres/styles. Manual matches also save genres supplied by the selected provider.
- **Discogs:** release and track title/artist, album, release date, genres/styles, track number, cover art, and a `discogs_release` ID. Discogs is disabled by default until enabled in Options and a personal access token is configured.
- **Cross-source consistency & match scoring:** candidates are scored on title similarity (penalizing mismatched live/remix/karaoke/sped-up versions), artist similarity, and duration closeness. It prefers original studio releases over compilations/reissues and never writes a compilation's track number onto a different album's title.
- **Non-destructive by default:** by default it keeps your existing `title` and `artist` and only fills missing fields (plus replacing YouTube's generic `["Music"]` genre and placeholder upload-date `release_date`, and merging IDs). Check **Overwrite existing title & artist tags** to replace them with canonical values.
- **Saved match flag & green badge:** matched songs get `"matched": true` (plus `matched_at` and `match_sources`) in `library` metadata on the sidecar — and as a custom `TXXX:BRAGI_MATCH` tag inside the MP3 itself. The BragiSrv library list shows a green **✓ Matched** badge next to matched songs. You can filter via `GET /api/v1/songs?matched=true` or set/clear `{"library": {"matched": true/false}}` via `PATCH`.
- **Provenance:** each enriched song records details in `extra.enrichment` (`status`, `sources`, `score`, per-source scores, `enriched_at`, and any `warnings`).
- **Resilient to API outages:** MusicBrainz's public server often returns `503 busy`. BragiSrv rate-limits itself to ~1 request/sec and retries with backoff — and if MusicBrainz is unreachable it still saves the Deezer results and records a warning (never loses a song's enrichment because one source was down). Unmatched songs are left untouched in their tags.

### Smart search for messy YouTube titles / filenames

Automatic enrichment (`Enrich library` in both review and `"apply": true` modes, plus single-song **Auto-suggest**) uses a shared multi-hypothesis retrieval pipeline in `title_parser.py` + `enrich.py`:

- **Multi-hypothesis parsing:** re-parses from original YouTube `source.title` and `source.channel` (and sidecar/ID3 tags for scanned MP3s) into ordered candidate `(artist, title)` interpretations rather than trusting one guess:
  - Strips uploader/channel names glued onto titles (`Machete JoeANewman` -> `Machete`), comparing alphanumeric forms (`Joe A Newman` == `JoeANewman`).
  - Strips non-musical tags like `(Official Music Video)` / `[4K]` **anywhere** in the string, not only at the end, plus trailing record-label/copyright suffixes (`Gotee Records`, `℗ ...`).
  - Handles `"Title ... by Artist"` (`by Moon Hooch`), `feat (Name)` / `(feat. Name)` / `ft` syntax, and **reversed `"Title - Artist"` order** (`ft` cue on right side prioritizes swapped hypothesis).
- **Query ladder with early exit:** tries hypotheses in priority order and **stops early** as soon as a strong match is found (clean songs stay fast). Falls back to broader unquoted queries and core-prefix / title-only fallback queries only for songs that didn't match cleanly. Deduplicated MusicBrainz ISRC check runs once per song.
- **Two strictness modes:**
  - **Review mode (`apply: false`, default):** broader suggestions are proposed with their score shown for you to Accept/Decline.
  - **Unreviewed auto-apply (`apply: true`):** non-fallback matches need `score >= 0.78` and fallback guesses require strict title match (`score >= 0.85`) plus duration agreement — preventing weak title-only guesses from silently tagging the wrong song.
- **MusicBrainz circuit breaker:** if MusicBrainz fails/503s ISRC retries or a text-search step, BragiSrv stops further MusicBrainz queries for that song instead of stalling for minutes and saves the Deezer results (with warnings noted in `extra.enrichment`). Provenance records `strategy` and `queries_tried` (viewable in the review card and metadata pop-up under `extra.enrichment`).

### How to use — review, accept/decline & manual match

By default, pressing **Enrich** runs in **review mode**: BragiSrv finds the best match and shows it to you **without changing any tags yet**. You decide for each proposal:

- **✓ Accept** (or keyboard `A` / `Enter`) — writes the metadata into the sidecar JSON and MP3 ID3 tags, embeds cover art, and marks `library.matched = true`.
- **✕ Decline** (or keyboard `D`) — dismisses the suggestion and leaves the song completely untouched.
- **Search manually…** — opens a search box prefilled with the song's title & artist **without searching yet** — edit the query first, then click **Search** (or press Enter) and click **Use this match** on whichever candidate you want.

Other details:
- **Ignore songs you can't find matches for:** click **Ignore** in the review pop-up (shortcut `I`), **Ignore this song** inside manual search, or toggle **Ignore enrich / Ignored ✓** in a song's metadata pop-up. Ignored songs get `library.enrich_ignored = true` (saved in sidecar JSON and MP3 `TXXX:BRAGI_IGNORE`), show a muted **Ignored** badge in the library list, have their pending review proposals cleared, and are **always skipped by bulk Enrich library runs** (even with *Skip songs already matched* unchecked). You can still match ignored songs manually anytime — use the metadata pop-up toggle to unignore them so library runs include them again. (API: `POST /api/v1/songs/<id>/ignore` with `{"ignored": true/false}`, or filter `GET /api/v1/songs?enrich_ignored=true`.)
- The **Review (N)** button in the Enrich card reopens pending proposals anytime; proposals persist across restarts (`.bragisrv/proposals.json`).
- **Accept all** is available in the review dialog when you want to accept multiple proposals at once.
- **Manual match from any song:** click a song's **`⇄`** button in the library list (opens edit-first manual search with no auto-search on open), click **Manual match** in a song's metadata pop-up (available in the metadata pop-up on **Library**, **Playlists**, and **Songs table** pages — source checkboxes and View-saved-metadata round trip are available on Playlists/Songs), or use the dropdown in the review dialog when the queue is empty. If you *do* want automatic suggestions for that one song, click **Auto-suggest** inside the manual search window on `/`.
- **Genre tags on search candidates:** manual match result rows show **genre pills** (Deezer album genres fetched concurrently; MusicBrainz genres/tags from search results) so you can tell tracks apart by genre before clicking **Use this match**.
- **No automatic match found:** for single-song searches that find nothing, the review dialog automatically switches to manual search prefilled with the song's title & artist.
- Want automatic application without review? Pass `"apply": true` in the API request body.
- **HTTP API**:

  | Method & Path | Description |
  | --- | --- |
  | `POST /api/v1/enrich` | Start an enrichment job. Body (all optional): `song_ids`, `sources`, `overwrite` (`false`), `fetch_artwork` (`true`), `only_unenriched` (`true`), `min_score` (`0.65`), **`apply` (`false` = queue proposals for review; `true` = auto-apply)**. Returns `201` job object. |
  | `GET /api/v1/enrich/proposals` | List pending review proposals (`{count, proposals}`), each with `song_snapshot`, `proposal.patch`, `proposal.display`, `proposal.cover_urls`, and `proposal.score`. |
  | `POST /api/v1/enrich/proposals/<proposal_id>/accept` | Apply that proposal to the song (`library.matched=true`, cover art embedded, sidecar & ID3 updated). |
  | `POST /api/v1/enrich/proposals/<proposal_id>/decline` | Dismiss proposal without touching song. |
  | `POST /api/v1/enrich/proposals/accept-all` | Apply all remaining proposals (`{accepted, failed, remaining}`). |
  | `POST /api/v1/enrich/search` | Search candidates manually. Body: `query` (free text, e.g. `"artist title"`) or `title`+`artist`, `sources` (`["deezer","musicbrainz","discogs"]`), `limit` (`8`). Returns `{candidates: [{source, candidate_id, title, artist, album, year, duration, isrc, thumbnail, url, score}], warnings}`. |
  | `POST /api/v1/songs/<song_id>/match` | Manually apply a specific candidate: `{source: "deezer"\|"musicbrainz"\|"discogs", candidate_id: "...", fetch_artwork: true}`. Sets `library.matched=true` and clears pending proposals for that song. |
  | `GET /api/v1/enrich` | List recent enrichment jobs (`{count, active, jobs, active_song_ids}`). |
  | `GET /api/v1/enrich/<job_id>` | Get one job's live progress and recent results. |
  | `POST /api/v1/enrich/<job_id>/cancel` | Cancel a queued/running job. |
  | `POST /api/v1/enrich/cancel-all` | Cancel all queued and running enrichment jobs (`{cancelled: N}`). |
  | `POST /api/v1/songs/<song_id>/enrich` | Enqueue enrichment for one song (`only_unenriched` is ignored for explicit song IDs). |

- **Environment variables:**
  - `MUSICBRAINZ_USER_AGENT` — override User-Agent sent to MusicBrainz/Cover Art Archive (MusicBrainz asks for `AppName/Version (contact info)`; set your contact email/URL for large runs).
  - `DISCOGS_USER_TOKEN` — optional Discogs personal access token; can also be added or replaced in Options. The token is stored in `.bragisrv/options.json` and is not exposed by the options API.
  - `ENRICH_MIN_SCORE` — minimum match confidence threshold (`0.1`–`1.0`, default `0.65`).

## Playlists page (`/playlists`)

Open **`/playlists`** (or click **Playlists** in the top navigation bar on the Library page) to manage playlists visually. Playlists are stored as JSON documents in `.bragisrv/playlists/<playlist_id>.json` on the music share and exposed via `/api/v1/playlists`.

- **Create / search / switch:** left sidebar has a quick create form (name + optional description), a playlist search box, and track counts & durations.
- **Edit:** **Edit** button on an active playlist opens inline fields for **name**, **description**, and **tags** — saved via `PATCH /api/v1/playlists/<id>` to the playlist JSON on disk.
- **Delete (playlist only):** **Delete** opens an inline confirmation that explicitly keeps all MP3 files and their metadata intact on the share — only the playlist JSON file is deleted.
- **Bulk add songs:** right-hand **Add songs** panel has:
  - Text search + status filter (`Not in this playlist` default, `All songs`, `Not matched yet`, `Matched`).
  - **▶ Preview button on every row** (including already-added songs) plays that song in the bottom player without selecting its checkbox — clicking again pauses/resumes, and **next / prev** (plus auto-advance) steps through the songs currently visible in the Add songs list.
  - **Every matching song is rendered** (no 200-row cap). Clicking a **song name** opens the exact same metadata pop-up as the Library page (Overview / Raw JSON, Copy JSON, Ignore toggle, and **Delete…** to permanently delete the MP3 + its `.json` sidecar and remove it from playlists & disk).
  - Per-song checkboxes (selections stay selected while you change search terms!) + **Select visible** + **Add selected (N)**.
  - **Add all visible (M)** one-click bulk add of all matching new songs currently visible in the picker.
  - Songs already in the playlist are shown dimmed with an `In playlist ✓` chip when viewing `All songs`.
  - All picker rows share a **uniform single-line height** (the `In playlist ✓` / `Also in: …` badges sit inline on the artist/duration line with ellipsis so they never wrap rows to different heights).
- **Bulk remove songs:** middle tracklist has per-track checkboxes + **Select visible** + **Remove selected**, **Remove all visible (N)** (with confirmation), or per-row `✕` — all done in one atomic tracklist update. **MP3 files are never deleted by playlist operations.**
- **Many-to-many support:** the same song can belong to any number of playlists at different positions. Rows show **`Also in: <other playlists>`** badges so you can see shared memberships at a glance.
- **Reorder & playback:** `↑` / `↓` buttons reorder tracks (saved via `PUT /api/v1/playlists/<id>/songs`), and **Play all** or per-track `▶` plays the playlist in the bottom audio player with previous/next buttons and auto-advance.

## Songs metadata table (`/songs`)

Open **`/songs`** (or click **Songs table** in the top navigation bar) to browse every song on the music share and its metadata in one sortable table.

- **Choose columns:** click **Columns (N) ▾** to show/hide any of ~45 metadata columns (grouped into Track, Status & library, Audio & file, Source & IDs), with **Default**, **Select all**, and **Clear all** presets. Selections persist in the browser via `localStorage`.
- **Sort & filter:** click any column header to sort ascending/descending (empty values stay last); filter live with the text search box, status dropdown (`All statuses`, `Matched`, `Not matched yet`, `Ignored`, `Favorites`) or playlist dropdown. Shows all matching rows (no row-count cap).
- **Metadata pop-up & playback:** click a **title** to open the shared metadata modal (with Ignore and Delete); click **`▶`** on any row to play in the bottom player (steps through the filtered/sorted table with prev/next and auto-advance).

## Replacing low-bitrate audio from a YouTube link

Open any song's **metadata pop-up** (click its title on Library `/`, Playlists `/playlists`, or Songs table `/songs`) and go to the **Replace audio** tab to upgrade a low-bitrate file without losing your library organization.

- Paste a YouTube video/song link and pick format/bitrate (defaults to **MP3 · 320 kbps**), then click **Replace audio from YouTube**.
- **Keeps everything except the audio:** `song.id`, playlists & positions, title/artist/album, cover art, lyrics, ratings, play counts, tags, notes, and enrichment provenance are all preserved. Curated ID3 tags are written into the new file and bitrate/duration/sample rate/file size are re-read from the new audio.
- **Safe on failure or cancel:** the new audio downloads into an isolated staging folder inside `.bragisrv/` first; your original audio file is backed up and only swapped once the download succeeds. If the download fails or is cancelled, the original file is untouched and staging files are cleaned up.
- **Same filename:** saved in place with the same filename when the extension matches; if you choose a different format (e.g. `.mp3` → `.m4a`), it saves alongside as `<name>.m4a`, moves the sidecar and removes the old audio file, updating `audio.path` while keeping `song.id`.
- Shows live progress, **Cancel** support, old → new bitrate on completion, and an inline player to listen immediately. Closing the pop-up keeps the download running in the background (also visible in the Library Download queue on `/`).
- API: `POST /api/v1/songs/<song_id>/replace-audio` with `{"url": ..., "format": "mp3", "quality": "320"}` (`202` + job object) and `GET /api/jobs/<job_id>` for status polling.

## Simple username / password login

Simple login backed by a **cleartext JSON file** on the music share — **required by default** on a fresh install/share.

- **Initial login:** when `.bragisrv/auth.json` does not exist yet, BragiSrv creates it as `admin` / `admin` (`{"enabled": true, "protect_api": false, "users": [{"username": "admin", "password": "admin"}]}`) and immediately requires login. Change it on `/options` or edit `auth.json` directly (set `"enabled": false` in `auth.json` to turn login off).
- **Existing `auth.json` is never overwritten:** if you already created a users file (or set `"enabled": false`), BragiSrv respects it on restart. Set env `AUTH_DEFAULT_ENABLED=0` to prevent auto-creating an enabled admin file on a fresh share (starts with login off).

- **Set up via UI:** open **Options → Authentication (username & password)**, add one or more users, click **Save users & login settings**, then follow **Open login page**. A **Log out** link appears in the top bar once signed in.
- **Set up by editing the JSON file directly:** edit **`.bragisrv/auth.json`** on the music share (or set `AUTH_JSON_FILE` to point elsewhere):
  ```json
  {
    "enabled": true,
    "protect_api": false,
    "users": [
      { "username": "admin", "password": "yourpassword" },
      { "username": "second", "password": "otherpass" }
    ]
  }
  ```
  Shorthand forms are also accepted on load (`{"users": {"admin": "yourpassword"}}` or a single `{"username": "admin", "password": "..."}`), and `enabled` defaults to `true` when `users` is non-empty. **Changes to `auth.json` are hot-reloaded automatically (no restart needed)** as long as file mtime/size changes.
- **What is protected when enabled:** all website pages (`/`, `/playlists`, `/songs`, `/options` — unauthenticated browsers are redirected to `/login?next=…`). By default `"protect_api": false` so **the API & audio streaming stay open for phone/player apps** while only the website requires login. Set `"protect_api": true` in `auth.json` (or tick **Also require login for the API & audio streaming** on `/options`) to also require login on `/api/...`, `/media/...`, `/schemas/...` (`401` JSON). `/api/v1/auth` (user/password settings) **always** requires login regardless. Always open without login: `/login`, `/logout`, `/healthz` (keeps Docker healthchecks working), `/static/…`, and CORS preflight `OPTIONS` requests.
- **External apps / scripts:** when `"protect_api": false` (default), phone/player apps can call the API with no credentials at all. If you enable `"protect_api": true`, send **HTTP Basic auth** (`Authorization: Basic <base64(user:pass)>`) or log in via session cookie (`POST /login`). Works together with CORS origins on `/options` (just include the allowed web origin in CORS settings too).
- **Anti-lockout & recovery:** login refuses to turn on with zero users, and removing a user immediately invalidates their session. If you forget your password or get locked out, edit `auth.json` on the share and set `"enabled": false` (or fix the password) — applies immediately.
- **Cleartext warning:** passwords are stored and returned unencrypted in `auth.json` (and served over plain HTTP unless behind a TLS proxy) by design. Keep `MUSIC_DIR/.bragisrv` private and use on a trusted LAN.

## Options page (`/options`)

Click **Options** in the top navigation bar (or open **`/options`**) to configure server options, including independently enabling Deezer, MusicBrainz, and Discogs. More options will be added here as cards over time.

- **Storage & live apply:** options are stored atomically on the music share at **`.bragisrv/options.json`** (so they survive restarts and Docker rebuilds) and applied **immediately — no server restart needed**.
- **API & CORS origins (first option):** lets browser apps on other origins (for example a web player at `http://192.168.68.50:5173` or `https://player.example.com`) call BragiSrv's HTTP API and stream audio via `fetch()` directly.
  - CORS is **off by default** (empty list) so cross-origin browser requests are blocked unless allowed. Native apps and non-browser scripts are unaffected by CORS.
  - Type/paste one or more origins (`http://host[:port]` or `https://host`, trailing slashes stripped automatically; also supports pasting comma/newline-separated lists) and click **Save CORS settings** (or `Ctrl+S`).
  - Quick buttons: **+ This site's origin**, **Allow all (`*`)** (permits any origin), **Clear list** (disables CORS again).
  - API endpoints: `GET /api/v1/options` and `PUT`/`PATCH /api/v1/options` with `{"cors_origins": ["http://host:port"]}` (`"cors_origins": "*"` or `["*"]` for wildcard). `CORS_ALLOWED_ORIGINS` env var sets the initial default before any option file is saved.

## Metadata, playlists & building an external player app

BragiSrv stores rich metadata on the share itself (no SQLite-over-NFS locking issues) in versioned, open JSON documents:

- **Songs:** `<audio filename>.json` next to each audio file (`Song.mp3.json`) — includes musical tags (artists list, album, genres, user tags, BPM, key, ISRC, external IDs, credits), plain & synced lyrics structure, technical audio info (duration, bitrate, sample rate, channels, codec), cover art flags, trim/playback hints, full YouTube source info (channel, original title, upload date, description, tags), and library state (rating, favorite, play count, timestamps, notes), plus a custom `extra` bag. Unknown/custom keys are always preserved.
- **Existing MP3s on your share:** on first scan BragiSrv imports their embedded ID3 tags (via `mutagen`) and writes sidecars. Edits via the API also update the MP3's ID3 tags.
- **Playlists (many-to-many):** stored in `.bragisrv/playlists/<id>.json`. Playlists reference songs by immutable `song_id` with per-playlist `position`/`added_at`/`extra`, so one song can be in many playlists at different positions. Renaming an audio file on the share keeps its `song_id` (and therefore playlist memberships) intact.
- **Aggregate snapshot:** `bragi-catalog.json` at the share root is an atomically rewritten, single-read snapshot of all songs and playlists.
- **HTTP API (`/api/v1`):** exposes the exact same documents over HTTP (plus `audio.stream_url` and `artwork.url`), with Range-enabled audio streaming for seeking, artwork endpoint, atomic `/played` counter, filtering/search, and full playlist CRUD/reorder endpoints.

See **[`METADATA_FORMAT.md`](METADATA_FORMAT.md)** for the full field-by-field reference, Python/TypeScript integration examples, and an optional SQLite junction-table mapping for local apps.

## Running tests

Tests mock yt-dlp and use temporary directories, so they don't hit YouTube or require ffmpeg:

```bash
pip install -r requirements-dev.txt
pytest
```
