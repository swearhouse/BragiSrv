FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MUSIC_DIR=/music \
    HOST=0.0.0.0 \
    PORT=8080

# ffmpeg is required for MP3 conversion and embedding cover art/metadata.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Deno (>= 2.3) is yt-dlp's preferred JavaScript runtime for YouTube signature/n challenges,
# and its solver script is bundled in the yt-dlp package. Download static binary per arch.
ARG TARGETARCH=amd64
RUN python -c "\
import urllib.request, zipfile, os; \
arch = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(os.environ.get('TARGETARCH', 'amd64'), 'x86_64'); \
url = f'https://github.com/denoland/deno/releases/latest/download/deno-{arch}-unknown-linux-gnu.zip'; \
urllib.request.urlretrieve(url, '/tmp/deno.zip'); \
zipfile.ZipFile('/tmp/deno.zip').extractall('/usr/local/bin'); \
os.chmod('/usr/local/bin/deno', 0o755); \
os.remove('/tmp/deno.zip')" \
    && deno --version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py downloader.py metadata.py tags_io.py library.py enrich.py title_parser.py options_store.py auth_store.py ./
COPY templates ./templates
COPY static ./static
COPY schemas ./schemas

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["python", "app.py"]
