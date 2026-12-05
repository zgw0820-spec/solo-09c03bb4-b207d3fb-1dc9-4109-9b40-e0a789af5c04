FROM python:3.12-slim-bookworm

# QEMU userspace tools (qemu-img / qemu-io for the differential pipeline) and
# the full x86 system emulator (qemu-system-x86_64 + SeaBIOS, pulled via the
# qemu-system-x86 dependency) for the two-round boot drill.  nasm assembles the
# tiny 512-byte drill guest MBR from app/guest/boot.asm at build time.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       qemu-utils \
       qemu-system-x86 \
       seabios \
       nasm \
       ca-certificates \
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

# Rebuild the drill boot sector from source and assert it is a valid 512-byte
# MBR carrying every serial protocol token.  The assembled binary is also
# shipped in app/guest/ as a fallback.
RUN python scripts/build_guest.py

# The service manages image work directories and drill workspaces under the
# bind-mounted /data volume (and QEMU may create lock/temp files there).
# Running as root avoids permission surprises on a host-created ./data mount
# point; the input images themselves are created mode 0444 and are only ever
# opened read-only by the service.
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=45s --retries=8 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# Fixture images (including the bootable drill guest) are generated on first
# startup by the FastAPI lifespan (app.fixtures.ensure_fixtures); a reference
# published product is seeded and interrupted drills are recovered there too.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
