# WireGuard entries of the proxy pool run through wireproxy.
FROM golang:1 AS wireproxy
RUN CGO_ENABLED=0 go install github.com/windtf/wireproxy/cmd/wireproxy@v1.1.3

FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-wqy-zenhei fonts-noto-core \
      ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY --from=wireproxy /go/bin/wireproxy /usr/local/bin/wireproxy

RUN useradd --create-home --uid 1000 muse
WORKDIR /app

# --build-arg EXTRAS="[film]" adds VieNeu-TTS voice-over for the film maker (large).
ARG EXTRAS=""
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".${EXTRAS}"

ENV MUSE2API_HOST=0.0.0.0 \
    MUSE2API_DATA_DIR=/app/data \
    MUSE2API_CHROMIUM_PATH=/usr/bin/chromium

RUN mkdir -p /app/data && chown -R muse:muse /app
USER muse

EXPOSE 18610
CMD ["muse2api"]
