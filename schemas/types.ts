/**
 * TypeScript definitions for BragiSrv metadata (schema_version 1).
 * Keep in sync with schemas/song.schema.json, playlist.schema.json, catalog.schema.json.
 *
 * Note: index signatures allow forward-compatible custom keys — BragiSrv never strips them.
 */

export type ISODateTimeString = string; // e.g. "2026-12-28T17:05:00Z"

export interface SyncedLyricLine {
  time_ms: number;
  text: string;
  [key: string]: unknown;
}

export interface LyricsMetadata {
  plain: string | null;
  synced: SyncedLyricLine[] | null;
  [key: string]: unknown;
}

export interface AudioFileInfo {
  /** POSIX path relative to the music share root. */
  path: string;
  filename: string;
  container: string;
  codec: string;
  duration: number | null;
  /** Bits per second. */
  bitrate: number | null;
  sample_rate: number | null;
  channels: number | null;
  size_bytes: number;
  lossless: boolean;
  /** Unix epoch seconds. */
  mtime: number;
  replaygain_track_gain_db: number | null;
  /** Added by the HTTP API (`/api/v1/...`), not stored on disk. */
  stream_url?: string;
  [key: string]: unknown;
}

export interface ArtworkInfo {
  embedded: boolean;
  mime_type: string | null;
  /** Image path relative to share root, or null. */
  path: string | null;
  /** Added by the HTTP API (`/api/v1/...`), not stored on disk. */
  url?: string | null;
  [key: string]: unknown;
}

export interface PlaybackHints {
  trim_start_ms: number;
  trim_end_ms: number | null;
  [key: string]: unknown;
}

export interface SourceInfo {
  provider: string | null;
  id: string | null;
  url: string | null;
  title: string | null;
  channel: string | null;
  channel_id: string | null;
  channel_url: string | null;
  upload_date: string | null;
  duration: number | null;
  description: string | null;
  thumbnail_url: string | null;
  tags: string[];
  categories: string[];
  [key: string]: unknown;
}

export interface LibraryStats {
  date_added: ISODateTimeString;
  rating: number | null; // 1..5
  favorite: boolean;
  /** True when matched by online metadata enrichment (also stored in MP3 TXXX:BRAGI_MATCH). */
  matched: boolean;
  /** When true, skipped by bulk Enrich library runs (manual matching still allowed). */
  enrich_ignored: boolean;
  matched_at: ISODateTimeString | null;
  match_sources: string[];
  play_count: number;
  skip_count: number;
  last_played_at: ISODateTimeString | null;
  notes: string | null;
  [key: string]: unknown;
}

export interface SongMetadata {
  schema_version: number;
  kind: "song";
  id: string;
  title: string;
  artist: string | null;
  artists: string[];
  album: string | null;
  album_artist: string | null;
  track_number: number | null;
  disc_number: number | null;
  genres: string[];
  tags: string[];
  mood: string[];
  year: number | null;
  release_date: string | null;
  bpm: number | null;
  musical_key: string | null;
  language: string | null;
  isrc: string | null;
  external_ids: Record<string, unknown>;
  credits: Record<string, unknown>;
  lyrics: LyricsMetadata;
  audio: AudioFileInfo;
  artwork: ArtworkInfo;
  playback: PlaybackHints;
  source: SourceInfo;
  library: LibraryStats;
  extra: Record<string, unknown>;
  [key: string]: unknown;
}

export interface PlaylistTrackEntry {
  song_id: string;
  position: number;
  added_at: ISODateTimeString;
  notes: string | null;
  extra: Record<string, unknown>;
  [key: string]: unknown;
}

export interface PlaylistCoverArt {
  song_id: string | null;
  path: string | null;
  url: string | null;
  [key: string]: unknown;
}

export interface Playlist {
  schema_version: number;
  kind: "playlist";
  id: string;
  name: string;
  description: string | null;
  tags: string[];
  cover_art: PlaylistCoverArt;
  /** Reserved for smart/dynamic playlists. */
  smart: Record<string, unknown> | null;
  created_at: ISODateTimeString;
  updated_at: ISODateTimeString;
  tracks: PlaylistTrackEntry[];
  extra: Record<string, unknown>;
  [key: string]: unknown;
}

export interface Catalog {
  schema_version: number;
  kind: "catalog";
  generated_at: ISODateTimeString;
  songs: SongMetadata[];
  playlists: Playlist[];
  [key: string]: unknown;
}
