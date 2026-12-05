FROM python:3.12-slim-bookworm

# QEMU userspace tools provide qemu-img / qemu-io (image create, convert,
# info, file-backed pwrite into qcow2, compare).
RUN apt-get update \
    && apt-get install -y --no-install-recommends qemu-utils ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# The service manages image work directories under the bind-mounted /data
# volume (and QEMU may create lock/temp files there).  Running as root avoids
# permission surprises on a host-created ./data mount point; the input images
# themselves are created mode 0444 and are only ever opened read-only.
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=25s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# Fixture images are generated on first startup by the FastAPI lifespan
# (app.fixtures.ensure_fixtures); the /data volume persists them.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
