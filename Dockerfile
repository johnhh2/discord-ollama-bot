FROM python:3.10-slim@sha256:cdbf8193cee2e31639ea8ea85ffdd8fa5cce98ee9abfde96ea5f329490048831 AS builder
WORKDIR /app
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements.lock

# ── lc0 build stage ──────────────────────────────────────────────────────────
# lc0 has no Debian package and no published Linux binaries, so build it
# from source: OpenBLAS CPU backend (no GPU/CUDA), pinned to a tag.
# Its release build hard-codes -march=native, which would tie the binary to
# the build machine's CPU (a CI runner, for published images) and crash on an
# older one. The greps fail the build if a version bump moves that flag.
FROM python:3.10-slim@sha256:cdbf8193cee2e31639ea8ea85ffdd8fa5cce98ee9abfde96ea5f329490048831 AS lc0-builder
ARG LC0_VERSION=v0.31.2
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git ca-certificates build-essential gcc g++ \
      zlib1g-dev libopenblas-dev ninja-build python3-pip \
 && pip install --no-cache-dir meson \
 && git clone --branch ${LC0_VERSION} --depth 1 --recurse-submodules \
      https://github.com/LeelaChessZero/lc0.git /tmp/lc0 \
 && cd /tmp/lc0 \
 && march=$([ "$(dpkg --print-architecture)" = amd64 ] && echo x86-64-v2 || echo armv8-a) \
 && sed -i "s/-march=native/-march=${march}/" meson.build \
 && grep -q -- "-march=${march}" meson.build \
 && ! grep -q -- "-march=native" meson.build \
 && INSTALL_PREFIX=/usr/local ./build.sh \
 && rm -rf /tmp/lc0

# ── Tools stage ──────────────────────────────────────────────────────────────
# yt-dlp (standalone build — current releases need Python 3.11+) and Deno,
# the JS runtime it uses for YouTube, for !announce <youtube link>. Pinned
# by version and sha256 in the script.
FROM python:3.10-slim@sha256:cdbf8193cee2e31639ea8ea85ffdd8fa5cce98ee9abfde96ea5f329490048831 AS tools
ARG TARGETARCH
COPY scripts/fetch_tools.py /fetch_tools.py
RUN python /fetch_tools.py /tools "${TARGETARCH:-$(uname -m)}"

# ── Runtime stage ────────────────────────────────────────────────────────────
FROM python:3.10-slim@sha256:cdbf8193cee2e31639ea8ea85ffdd8fa5cce98ee9abfde96ea5f329490048831
WORKDIR /app
# libcairo2: cairosvg (chess board rendering). libopenblas0: lc0's runtime BLAS.
# libopus0: discord.py's voice encoder (!announce); ffmpeg decodes the audio
# files attached to it.
# The base image is pinned by digest, so `upgrade` is what brings in Debian's
# security fixes between bumps — CI's Trivy scan fails on the stale ones.
# CI passes APT_CACHE_BUST so a persistent runner doesn't reuse an old apt
# layer while keeping builder, lc0-builder and tools cached.
ARG APT_CACHE_BUST=""
RUN : "${APT_CACHE_BUST}" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends libcairo2 stockfish libopenblas0 libopus0 ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY --from=lc0-builder /usr/local/bin/lc0 /usr/local/bin/lc0
COPY --from=tools /tools/deno /usr/local/bin/
COPY --from=builder /install /usr/local
COPY src/ ./src/
COPY assets/ ./assets/
# Read from disk at boot by src/migrations.py — the bot won't start without it.
COPY migrations/ ./migrations/
COPY maia_weights/ ./maia_weights/
COPY main.py ./
RUN useradd --system --uid 1001 --no-create-home bot
# yt-dlp lives in its own dir, owned by the bot, because it updates itself
# (`yt-dlp -U`, run by the bot daily and after a failed resolve). The
# compose file mounts a named volume here: Docker seeds a new volume with
# this pinned copy, and the updated binary then outlives restarts and
# rebuilds. Without the volume the dir is read-only and the seed is used.
RUN mkdir -p /opt/ytdlp && chown bot:bot /opt/ytdlp
COPY --from=tools --chown=bot:bot /tools/yt-dlp /opt/ytdlp/yt-dlp
# No home dir and a read-only rootfs (docker-compose.yml): /tmp is the only
# writable path, so HOME and matplotlib's config dir point there.
ENV HOME=/tmp \
    MPLCONFIGDIR=/tmp/matplotlib \
    DENO_DIR=/tmp/deno \
    YTDLP_PATH=/opt/ytdlp/yt-dlp \
    YTDLP_TMPDIR=/run/ytdlp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER bot
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9090/healthz', timeout=2).status == 200 else 1)" || exit 1
CMD ["python", "main.py"]
