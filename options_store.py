"""Persistent server options stored on the music share (`.bragisrv/options.json`).

Designed to grow: new options are added as fields in DEFAULT_OPTIONS plus an
optional validator. Currently provides configurable CORS origins that are applied
live by Flask's after_request hook (no server restart required).
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from metadata import META_DIR_NAME, deep_merge, deepcopy_dict, read_json_safe, write_atomic_json

MAX_CORS_ORIGINS = 100


def normalize_cors_origins(raw: Any) -> list[str]:
    """Validate and normalize CORS origins into a de-duplicated list of strings.

    Accepts a list of origins or a single string separated by commas, semicolons
    or whitespace/newlines. '*' enables allow-all. Origins must be http(s) scheme
    with optional port and no path/query/credentials; trailing '/' is stripped.
    """
    if isinstance(raw, str):
        items = [p for p in re.split(r"[\s,;]+", raw.strip()) if p]
    elif isinstance(raw, list):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError("Each CORS origin must be a string.")
            # Also allow entries pasted with commas inside list items.
            items.extend(p for p in re.split(r"[\s,;]+", entry.strip()) if p)
    else:
        raise ValueError("'cors_origins' must be a list of strings (or a comma/newline separated string).")

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = item.strip()
        if not s:
            continue
        if s == "*":
            norm = "*"
        else:
            s = s.rstrip("/")
            parsed = urlparse(s)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.netloc
                or "@" in parsed.netloc
                or " " in parsed.netloc
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    f"Invalid CORS origin '{item.strip()}'. Use format http://host[:port] or https://host[:port] (or '*')."
                )
            # Validate port if supplied (raises ValueError on non-numeric / out-of-range port).
            try:
                _ = parsed.port
            except ValueError as exc:
                raise ValueError(f"Invalid port in CORS origin '{item.strip()}'.") from exc
            norm = s

        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)

    if len(out) > MAX_CORS_ORIGINS:
        raise ValueError(f"Too many CORS origins (maximum {MAX_CORS_ORIGINS}).")
    return out


def _env_default_cors() -> list[str]:
    raw = os.environ.get("CORS_ALLOWED_ORIGINS", "")
    if not raw.strip():
        return []
    try:
        return normalize_cors_origins(raw)
    except ValueError:
        # Keep valid items individually so one typo in env doesn't drop all origins or crash startup.
        valid: list[str] = []
        for part in re.split(r"[\s,;]+", raw.strip()):
            if not part:
                continue
            try:
                for n in normalize_cors_origins(part):
                    if n not in valid:
                        valid.append(n)
            except ValueError:
                continue
        return valid


DEFAULT_OPTIONS: dict[str, Any] = {
    "cors_origins": [],
}

# Per-field validators keyed by option name. Adding a new option = add to DEFAULT_OPTIONS + here.
VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "cors_origins": normalize_cors_origins,
}


class OptionsStore:
    """Thread-safe, atomically persisted server options on `<music_dir>/.bragisrv/options.json`."""

    def __init__(self, music_dir: Path) -> None:
        self.music_dir = Path(music_dir)
        self.path = self.music_dir / META_DIR_NAME / "options.json"
        self._lock = threading.RLock()

        defaults = deepcopy_dict(DEFAULT_OPTIONS)
        defaults["cors_origins"] = _env_default_cors()
        self._defaults = defaults

        loaded = read_json_safe(self.path) if self.path.exists() else None
        data = deep_merge(defaults, loaded) if isinstance(loaded, dict) else defaults
        # Re-validate loaded cors_origins defensively.
        try:
            data["cors_origins"] = normalize_cors_origins(data.get("cors_origins", []))
        except ValueError:
            data["cors_origins"] = list(self._defaults["cors_origins"])
        self._data = data

    def get(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy_dict(self._data)

    def cors_origins(self) -> list[str]:
        with self._lock:
            return list(self._data.get("cors_origins") or [])

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Expected a JSON object.")

        with self._lock:
            updated = deepcopy_dict(self._data)
            for key, value in patch.items():
                if key in VALIDATORS:
                    updated[key] = VALIDATORS[key](value)
                elif key in DEFAULT_OPTIONS:
                    updated[key] = value
                else:
                    raise ValueError(f"Unknown option '{key}'.")

            write_atomic_json(self.path, updated)
            self._data = updated
            return deepcopy_dict(self._data)
