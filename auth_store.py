"""Simple cleartext JSON username/password authentication store.

Stored at `<music_dir>/.bragisrv/auth.json` (or AUTH_JSON_FILE override) in plain,
human-editable cleartext JSON, e.g.:
  {
    "enabled": true,
    "users": [
      {"username": "admin", "password": "secret"}
    ]
  }

Also accepts a shorthand mapping on load (`"users": {"admin": "secret"}`) so
hand-edited files stay easy to write. External edits are picked up automatically
by watching file mtime/size (no server restart needed).
"""

from __future__ import annotations

import hmac
import os
import secrets
import threading
from pathlib import Path
from typing import Any

from metadata import META_DIR_NAME, read_json_safe, write_atomic_json


def normalize_users(raw: Any) -> list[dict[str, str]]:
    """Normalize user entries into [{"username": ..., "password": ...}] (cleartext)."""
    if raw is None:
        return []
    pairs: list[tuple[Any, Any]] = []
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("Each user entry must be an object with 'username' and 'password'.")
            pairs.append((item.get("username"), item.get("password")))
    else:
        raise ValueError("'users' must be a list of {username, password} objects (or a username: password map).")

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for u_raw, p_raw in pairs:
        if u_raw is None or p_raw is None:
            raise ValueError("Each user must have both 'username' and 'password'.")
        if not isinstance(u_raw, str) or not isinstance(p_raw, str):
            raise ValueError("'username' and 'password' must be strings.")
        username = u_raw.strip()
        password = p_raw
        if not username:
            raise ValueError("Username cannot be empty.")
        if not password:
            raise ValueError(f"Password for user '{username}' cannot be empty.")
        if username.lower() in seen:
            raise ValueError(f"Duplicate username '{username}'.")
        seen.add(username.lower())
        out.append({"username": username, "password": password})
    return out


class AuthStore:
    DEFAULT_USERNAME = "admin"
    DEFAULT_PASSWORD = "admin"

    def __init__(self, path: Path, default_enabled: bool | None = None) -> None:
        self.path = Path(path)
        if default_enabled is None:
            env_val = os.environ.get("AUTH_DEFAULT_ENABLED", "1").strip().lower()
            default_enabled = env_val not in ("0", "false", "no", "off")
        self._default_enabled = bool(default_enabled)
        self._lock = threading.RLock()
        self._sig: tuple[int, int] | None = None
        self._config: dict[str, Any] = {"enabled": False, "users": []}
        self._load_from_disk_locked(force=True)

    def _write_initial_default_locked(self) -> None:
        doc = {
            "enabled": True,
            "protect_api": False,
            "users": [{"username": self.DEFAULT_USERNAME, "password": self.DEFAULT_PASSWORD}],
        }
        try:
            write_atomic_json(self.path, doc)
            self._config = doc
            self._sig = self._file_sig()
        except OSError:
            self._config = doc
            self._sig = None

    def _file_sig(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @staticmethod
    def _normalize_doc(loaded: Any) -> dict[str, Any]:
        if not isinstance(loaded, dict):
            return {"enabled": False, "protect_api": False, "users": []}

        # Support {"username": "...", "password": "..."} single-user shorthand on load too.
        if "users" not in loaded and "username" in loaded:
            raw_users: Any = [{"username": loaded.get("username"), "password": loaded.get("password", "")}]
        else:
            raw_users = loaded.get("users", [])
        users = normalize_users(raw_users)

        if "enabled" in loaded:
            enabled = bool(loaded.get("enabled"))
        else:
            # Default: enable login automatically when users are present in JSON.
            enabled = bool(users)
        # Never lock everyone out with an empty user list.
        if not users:
            enabled = False
        protect_api = bool(loaded.get("protect_api", False))
        return {"enabled": enabled, "protect_api": protect_api, "users": users}

    def _load_from_disk_locked(self, force: bool = False) -> None:
        sig = self._file_sig()
        if not force and sig == self._sig:
            return
        if sig is None:
            if force and self._default_enabled:
                # Fresh share / missing file at startup: create cleartext admin/admin file and require login.
                self._write_initial_default_locked()
            else:
                self._config = {"enabled": False, "protect_api": False, "users": []}
                self._sig = None
            return
        loaded = read_json_safe(self.path)
        try:
            self._config = self._normalize_doc(loaded)
        except ValueError:
            # Leave malformed manual edits from breaking the whole server; keep last good config.
            return
        self._sig = sig

    def reload_if_changed(self) -> None:
        with self._lock:
            self._load_from_disk_locked(force=False)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            self._load_from_disk_locked(force=False)
            return {
                "enabled": bool(self._config["enabled"]),
                "protect_api": bool(self._config.get("protect_api", False)),
                "users": [dict(u) for u in self._config["users"]],
            }

    def is_enabled(self) -> bool:
        with self._lock:
            self._load_from_disk_locked(force=False)
            return bool(self._config["enabled"] and self._config["users"])

    def protect_api_enabled(self) -> bool:
        with self._lock:
            self._load_from_disk_locked(force=False)
            return bool(self._config.get("protect_api", False))

    def valid_usernames(self) -> set[str]:
        with self._lock:
            self._load_from_disk_locked(force=False)
            return {u["username"] for u in self._config["users"]}

    def verify(self, username: str | None, password: str | None) -> bool:
        if username is None or password is None:
            return False
        with self._lock:
            self._load_from_disk_locked(force=False)
            for u in self._config["users"]:
                if hmac.compare_digest(u["username"], str(username)) and hmac.compare_digest(u["password"], str(password)):
                    return True
            return False

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object.")
        with self._lock:
            current = self.get_config()
            users_raw = payload["users"] if "users" in payload else current["users"]
            users = normalize_users(users_raw)
            enabled = bool(payload["enabled"]) if "enabled" in payload else current["enabled"]
            if enabled and not users:
                raise ValueError("Cannot enable login with zero users — add at least one user or disable login.")
            protect_api = bool(payload["protect_api"]) if "protect_api" in payload else bool(current.get("protect_api", False))
            new_cfg = {"enabled": enabled, "protect_api": protect_api, "users": users}
            write_atomic_json(self.path, new_cfg)
            self._config = new_cfg
            self._sig = self._file_sig()
            return self.get_config()


def load_or_create_flask_secret(music_dir: Path) -> str:
    """Persistent random SECRET_KEY so login sessions survive server restarts."""
    secret_file = Path(music_dir) / META_DIR_NAME / "flask_secret.key"
    try:
        if secret_file.exists():
            val = secret_file.read_text(encoding="utf-8").strip()
            if len(val) >= 32:
                return val
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        val = secrets.token_hex(32)
        secret_file.write_text(val, encoding="utf-8")
        return val
    except OSError:
        return secrets.token_hex(32)
