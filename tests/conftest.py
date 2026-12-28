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
