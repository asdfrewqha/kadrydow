FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    KADRO_DOCKER=1 \
    KADRO_DEFAULT_DISK1=/disks/disk1 \
    KADRO_DEFAULT_DISK2=/disks/disk2 \
    KADRO_DEFAULT_DISK3=/disks/disk3

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        aria2 \
        python3-libtorrent \
        git \
        ca-certificates \
        fonts-dejavu-core \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt

# Make apt-installed python3-libtorrent visible alongside pip packages
ENV PYTHONPATH=/usr/lib/python3/dist-packages

COPY app ./app
COPY static ./static
COPY presets ./presets
COPY scripts ./scripts
COPY tests ./tests
COPY README.md ИНСТРУКЦИЯ.md ./

RUN mkdir -p /app/data /app/logs /app/tmp /disks/disk1 /disks/disk2 /disks/disk3

EXPOSE 8780

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8780/api/system/status >/dev/null || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8780"]
