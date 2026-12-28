"""Smart title / artist parsing for messy YouTube titles and reupload filenames.

Pure functions (no network I/O) that turn strings like:
  - "Mega Tubes feat (Alena Spanger) by Moon Hooch XxSi1v3rxX"
  - "DJ Hazard - Machete JoeANewman"
  - "Otaku Boy - S3RL ft Jukebox AI S3RL"
  - "Relient K - Be My Escape (Official Music Video) Gotee Records"
into ordered (artist, title) hypotheses so retrieval can try the best one first and
fall back to alternatives cleanly.
"""

from __future__ import annotations

import re
from typing import Any

BRACKET_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
BY_SPLIT_RE = re.compile(r"\bby\s+", re.IGNORECASE)
FEAT_SPLIT_RE = re.compile(r"\b(?:feat(?:uring)?|ft)\.?\s+", re.IGNORECASE)
FEAT_BRACKET_RE = re.compile(
    r"[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^\)\]]+?)\s*[\)\]]",
    re.IGNORECASE,
)
FEAT_AFTER_WORD_RE = re.compile(
    r"\bfeat\s*\(\s*([^\)]+?)\s*\)",
    re.IGNORECASE,
)
LABEL_TAIL_RE = re.compile(
    r"\s+[\w&'.-]+(?:\s+[\w&'.-]+){0,3}\s+(?:Records|Recordings|Label)\s*$",
    re.IGNORECASE,
)
PIPE_LABEL_RE = re.compile(
    r"\s*\|\s*[^|]*(?:records|recordings|label|copyright)[^|]*$",
    re.IGNORECASE,
)
TRAIL_UNBRACKETED_NOISE_RE = re.compile(
    r"(?:\s+|^)(?:official\s+(?:music\s+)?video|official\s+audio|music\s+video|lyric\s+video|lyrics?|visualizer|visualiser|m/v)\s*$",
    re.IGNORECASE,
)


def _norm_alnum(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _is_noise_bracket(inner: str) -> bool:
    s = inner.strip().lower()
    if not s:
        return False
    if s in {
        "official music video", "official video", "official audio", "music video",
        "lyric video", "lyric", "lyrics", "visualizer", "visualiser", "m/v", "mv",
        "4k", "hd", "uhd", "hq", "1080p", "720p", "60fps", "4k 60fps", "video", "audio",
        "audio only", "full audio", "full video", "official",
    }:
        return True
    if "official" in s and ("video" in s or "audio" in s):
        return True
    if "4k" in s and ("video" in s or len(s) <= 10):
        return True
    return False


def strip_bracket_noise(text: str) -> str:
    """Remove non-musical brackets like (Official Music Video) / [4K] anywhere in string."""
    out = text or ""
    for _ in range(3):
        def repl(m: re.Match) -> str:
            inner = m.group(1) if m.group(1) is not None else m.group(2)
            return " " if _is_noise_bracket(inner or "") else m.group(0)
        new = BRACKET_RE.sub(repl, out)
        new = re.sub(r"\s{2,}", " ", new).strip()
        if new == out.strip():
            out = new
            break
        out = new
    out = TRAIL_UNBRACKETED_NOISE_RE.sub("", out).strip(" -|:")
    return out.strip()


def strip_label_and_copyright(text: str) -> str:
    """Strip ℗/© copyright tails and trailing record-label names like 'Gotee Records'."""
    s = text or ""
    m = re.search(r"[℗©]", s)
    if m and m.start() > 0:
        s = s[: m.start()]
    for _ in range(2):
        prev = s
        s = LABEL_TAIL_RE.sub("", s).strip()
        s = PIPE_LABEL_RE.sub("", s).strip()
        if s == prev or not s:
            break
    return s.strip(" -|:") or (text or "").strip()


def strip_uploader_suffix(text: str, uploader: str | None) -> str:
    """Strip uploader/channel handle tacked onto end of title (JoeANewman, XxSi1v3rxX).

    Compares alphanumeric-only forms so spacing/case differences ('Joe A Newman' vs
    'JoeANewman') still match.
    """
    s = (text or "").strip()
    up = _norm_alnum(uploader)
    if len(up) < 3 or not s:
        return s

    words = s.split()
    # Find smallest suffix (up to 6 words) whose alnum concatenation equals uploader.
    for k in range(1, min(6, len(words)) + 1):
        tail = "".join(words[-k:])
        if _norm_alnum(tail) == up:
            # Only strip if something real remains before it.
            rest = " ".join(words[:-k]).strip(" -|:")
            if rest:
                return rest
    # Fallback for punctuation-glued case ("Machete(JoeANewman)" without space).
    alnum_full = _norm_alnum(s)
    if alnum_full.endswith(up):
        m = re.search(r"(.{1,30})$", s)
        if m:
            # Walk characters from end matching alnum positions.
            target_chars = []
            idx = len(s) - 1
            while idx >= 0 and len(target_chars) < len(up):
                ch = s[idx]
                if ch.isalnum():
                    target_chars.append(idx)
                idx -= 1
            if len(target_chars) == len(up):
                start = target_chars[-1]
                rest = s[:start].strip(" -|:")
                if rest:
                    return rest
    return s


def strip_repeated_artist_tail(artist_text: str) -> str:
    """Handle 'S3RL ft Jukebox AI S3RL' where main artist token repeats at very end."""
    s = (artist_text or "").strip()
    parts = s.split()
    if len(parts) >= 3:
        first_norm = _norm_alnum(parts[0])
        if len(first_norm) >= 2 and _norm_alnum(parts[-1]) == first_norm:
            s = " ".join(parts[:-1]).strip()
    return s


def extract_features(title: str) -> tuple[str, list[str]]:
    """Remove feature blocks from title text; return (clean_title, feature_artists)."""
    features: list[str] = []

    def add_feat(val: str) -> None:
        v = val.strip(" -|:")
        if v and v not in features:
            features.append(v)

    # 1) 'feat (Name)' special inverted syntax.
    s = title or ""
    def _feat_paren(m: re.Match) -> str:
        add_feat(m.group(1))
        return " "
    s = FEAT_AFTER_WORD_RE.sub(_feat_paren, s)

    # 2) '(feat. Name)' / '[ft Name]' bracketed forms.
    s = FEAT_BRACKET_RE.sub(lambda m: (add_feat(m.group(1)) or " "), s)

    # 3) Bare 'ft Name' / 'feat. Name' at end of title (before label/uploader already stripped).
    s_clean = s.strip()
    m = FEAT_SPLIT_RE.search(s_clean)
    if m and m.start() > 0:
        before = s_clean[: m.start()].strip(" -|:")
        after = s_clean[m.end():].strip(" -|:")
        # Only treat as feature suffix if remainder looks like artist name(s), not whole sentence:
        if before and after and len(after.split()) <= 6:
            add_feat(after)
            s = before

    s = re.sub(r"\s{2,}", " ", s).strip(" -|:")
    return (s or title.strip()), features


def parse_artist_credit(credit: str | None) -> tuple[str | None, list[str]]:
    """Parse artist credit like 'S3RL ft Jukebox' -> ('S3RL', ['Jukebox'])."""
    if not credit:
        return None, []
    s = strip_repeated_artist_tail(credit.strip())
    s = re.sub(r"^by\s+", "", s, flags=re.IGNORECASE).strip()
    s = s.strip(" -|:")
    if not s:
        return None, []
    m = FEAT_SPLIT_RE.search(s)
    if m and m.start() > 0:
        main = s[: m.start()].strip(" -|:")
        feat_part = s[m.end():].strip(" -|:")
        feats = [f.strip() for f in re.split(r"[,&]|\bfeat\.?\b|\bft\.?\b", feat_part, flags=re.IGNORECASE) if f.strip(" -|:")]
        feats = [f.strip(" -|:") for f in feats if f.strip(" -|:")]
        if main:
            return main, feats
    return s, []


def clean_title_segment(text: str, uploader: str | None = None) -> tuple[str, list[str]]:
    s = text or ""
    s = re.sub(r"\s+[–—]\s+", " - ", s)
    s = strip_label_and_copyright(s)
    s = strip_uploader_suffix(s, uploader)
    s = strip_bracket_noise(s)
    s = strip_label_and_copyright(s)
    s = strip_uploader_suffix(s, uploader)
    clean, feats = extract_features(s)
    clean = re.sub(r"\s{2,}", " ", clean).strip(" -|:")
    return clean, feats


def clean_uploader_name(uploader: str | None) -> str | None:
    if not uploader:
        return None
    u = uploader.strip()
    if u.lower().endswith(" - topic"):
        u = u[:-8].strip()
    return u or None


def is_topic_uploader(uploader: str | None) -> bool:
    return bool(uploader and uploader.strip().lower().endswith(" - topic"))


def _words_prefix(title: str, n: int = 3) -> str:
    words = title.split()
    return " ".join(words[:n]) if len(words) > n else title


def build_hypotheses(song: dict[str, Any], max_non_fallback: int = 4, max_fallback: int = 3) -> list[dict[str, Any]]:
    """Build ordered, de-duplicated (artist, title) search hypotheses.

    Non-fallback hypotheses are tried first with normal thresholds; fallback hypotheses
    (title-only, core prefix) only run when non-fallback ones fail and face stricter
    scoring bars for unreviewed auto-apply.
    """
    src = song.get("source") or {}
    uploader = src.get("channel") or None
    raw_yt = src.get("title") or None

    side_title = song.get("title") or None
    side_artist = song.get("artist") or None

    base_title_input = raw_yt or side_title or (song.get("audio", {}) or {}).get("filename", "")
    base_clean_all, _ = clean_title_segment(base_title_input, uploader)
    side_clean_title, _ = clean_title_segment(side_title or "", uploader) if side_title else ("", [])

    # Strip uploader/label/bracket noise from whole raw before splitting on " - " too.
    pre_clean = strip_bracket_noise(strip_uploader_suffix(strip_label_and_copyright(base_title_input or ""), uploader))
    pre_clean = re.sub(r"\s+[–—]\s+", " - ", pre_clean)
    # Strip label/uploader suffix once more after bracket removal.
    pre_clean = strip_uploader_suffix(strip_label_and_copyright(pre_clean), uploader)

    non_fb: list[dict[str, Any]] = []
    fb: list[dict[str, Any]] = []

    def add_non_fb(artist: str | None, title: str, kind: str, features: list[str] | None = None) -> None:
        a = artist.strip(" -|:") if isinstance(artist, str) and artist.strip(" -|:") else None
        t = title.strip(" -|:") if isinstance(title, str) else ""
        if not t:
            return
        if a is None:
            # Artist-less queries go to fallback so unreviewed auto-apply treats them more strictly.
            fb.append({"artist": None, "title": t, "kind": kind, "features": [], "fallback": True})
        else:
            non_fb.append({"artist": a, "title": t, "kind": kind, "features": list(features or []), "fallback": False})

    def add_fb(artist: str | None, title: str, kind: str) -> None:
        a = artist.strip(" -|:") if isinstance(artist, str) and artist.strip(" -|:") else None
        t = title.strip(" -|:") if isinstance(title, str) else ""
        if not t:
            return
        fb.append({"artist": a, "title": t, "kind": kind, "features": [], "fallback": True})

    used_dash = False
    if " - " in pre_clean:
        used_dash = True
        left, right = pre_clean.split(" - ", 1)
        l_clean, l_feats = clean_title_segment(left, uploader)
        r_title_clean, r_feats = clean_title_segment(right, uploader)
        # If right side is feature-containing artist credit, use main artist part for artist field.
        r_main_artist, r_credit_feats = parse_artist_credit(strip_repeated_artist_tail(right))
        l_main_artist, l_credit_feats = parse_artist_credit(left)

        has_feat_right = bool(FEAT_SPLIT_RE.search(right))
        has_feat_left = bool(FEAT_SPLIT_RE.search(left))

        if has_feat_right and not has_feat_left:
            # 'Title - Artist ft Feature' -> swapped hypothesis first.
            add_non_fb(r_main_artist or r_title_clean, l_clean or l_title, "swapped", r_credit_feats)
            add_non_fb(l_main_artist or l_clean, r_title_clean, "primary")
        else:
            # Standard 'Artist - Title'.
            artist_a = l_main_artist or l_clean or (None if uploader and l_clean == uploader else side_artist)
            add_non_fb(artist_a, r_title_clean or l_clean, "primary", r_feats)
            add_non_fb(r_main_artist or (side_artist if side_artist and side_artist != r_title_clean else None), l_clean or base_clean_all, "swapped", l_feats)

    if not used_dash:
        # 'Title ... by Artist' pattern (after uploader/label/bracket/feature cleanup).
        matches = list(BY_SPLIT_RE.finditer(pre_clean))
        by_added = False
        if matches:
            last_m = matches[-1]
            left_part = pre_clean[: last_m.start()]
            right_part = pre_clean[last_m.end():]
            t_by, f_by = clean_title_segment(left_part, uploader)
            right_artist_clean, _ = clean_title_segment(right_part, uploader)
            a_by, _ = parse_artist_credit(right_artist_clean or right_part)
            a_by = clean_uploader_name(a_by) or a_by
            if a_by and t_by and a_by != t_by:
                add_non_fb(a_by, t_by, "by-artist", f_by)
                by_added = True
        if not by_added and (base_clean_all or side_clean_title):
            artist_c = side_artist if (side_artist and side_artist != uploader and _norm_alnum(side_artist) != _norm_alnum(uploader)) else None
            if not artist_c and is_topic_uploader(uploader):
                artist_c = clean_uploader_name(uploader)
            add_non_fb(artist_c, side_clean_title or base_clean_all, "primary")

    # Additional hypotheses from sidecar tags / trusted uploader if distinct.
    if side_artist and side_clean_title:
        if not uploader or (_norm_alnum(side_artist) != _norm_alnum(uploader)):
            add_non_fb(side_artist, side_clean_title, "sidecar")
    if is_topic_uploader(uploader):
        topic_artist = clean_uploader_name(uploader)
        add_non_fb(topic_artist, base_clean_all or side_clean_title, "trusted-uploader")

    # Fallbacks (only tried if non-fallback ones fail):
    # 1) Core prefix (first 3 words of best title + best artist if any).
    best_h = next((h for h in non_fb if h["title"]), None)
    best_title = (best_h or {}).get("title") or side_clean_title or base_clean_all
    best_artist = (best_h or {}).get("artist") or side_artist
    if best_artist and uploader and _norm_alnum(best_artist) == _norm_alnum(uploader) and not is_topic_uploader(uploader):
        best_artist = None
    prefix_title = _words_prefix(best_title, 3)
    if prefix_title and prefix_title.lower() != best_title.lower():
        add_fb(best_artist, prefix_title, "prefix")
    # 2) Title-only without artist constraint (main cleaned title, plus alternate side if swapped).
    add_fb(None, best_title, "title-only")
    if best_h and best_h["kind"] == "swapped":
        add_fb(None, (best_h or {}).get("title") or best_title, "title-only-alt")

    # De-duplicate preserving order.
    def dedupe(items: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for h in items:
            key = ((h["artist"] or "").lower(), h["title"].lower())
            if key not in seen and h["title"]:
                seen.add(key)
                out.append(h)
            if len(out) >= cap:
                break
        return out

    return dedupe(non_fb, max_non_fallback) + dedupe(fb, max_fallback)
