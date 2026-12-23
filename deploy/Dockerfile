# syntax=docker/dockerfile:1
FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/MolinRE/YaMusic2Lastfm" \
      org.opencontainers.image.description="Scrobble Yandex Music to Last.fm via Ynison" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Устанавливаем только прод-зависимости из колеса.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

ENV DB_PATH=/data/state.db \
    YANDEX_SESSION_FILE=/data/yandex_session.json
VOLUME ["/data"]

ENTRYPOINT ["ynison-scrobbler"]
CMD ["run"]
