FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install fonts/utilities if needed; imageio-ffmpeg bundles ffmpeg,
# but having fontconfig/ca-certificates is helpful for TLS tile fetches.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml requirements.txt README.md ./
COPY src ./src

RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install --no-build-isolation .

VOLUME ["/data"]
WORKDIR /data

ENTRYPOINT ["gmaps-timeline-video"]
CMD ["--help"]
