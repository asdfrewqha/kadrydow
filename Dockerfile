FROM python:3.11-slim-bookworm

ARG GIT_BRANCH=docker
ARG GIT_COMMIT=local
ARG GIT_TAG=v3.1.0

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    KADRO_DOCKER=1 \
    KADRO_GIT_BRANCH=${GIT_BRANCH} \
    KADRO_GIT_COMMIT=${GIT_COMMIT} \
    KADRO_GIT_TAG=${GIT_TAG}

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        aria2 \
        python3-libtorrent \
        ca-certificates \
        fonts-dejavu-core \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --root-user-action=ignore --upgrade pip && pip install --root-user-action=ignore --no-cache-dir -r requirements.txt

# Make apt-installed python3-libtorrent visible alongside pip packages
ENV PYTHONPATH=/usr/lib/python3/dist-packages

COPY app ./app
COPY static ./static
COPY presets ./presets

RUN mkdir -p /app/data /app/logs /app/tmp

EXPOSE 8780

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8780/api/system/status >/dev/null || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8780", "--timeout-graceful-shutdown", "5"]
