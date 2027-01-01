from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_ffmpeg() -> str | None:
    local = PROJECT_ROOT / "tools" / "ffmpeg" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if local.exists():
        return str(local)
    return shutil.which("ffmpeg")


FFMPEG = find_ffmpeg()


@pytest.fixture(autouse=True)
def _test_auth_default_off(monkeypatch):
    """Existing tests build plain test clients; default fresh-share login is tested explicitly with env set."""
    monkeypatch.setenv("AUTH_DEFAULT_ENABLED", "0")


@pytest.fixture(scope="session")
def base_mp3_bytes(tmp_path_factory) -> bytes:
    if not FFMPEG:
        pytest.skip("ffmpeg not available to synthesize real MP3 for tests")
    out = tmp_path_factory.mktemp("synth") / "base.mp3"
    subprocess.run(
        [FFMPEG, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-b:a", "128k", str(out)],
        check=True,
        capture_output=True,
    )
    return out.read_bytes()
