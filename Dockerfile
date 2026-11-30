# Two stages: the compiler toolchain is needed only to build wheels, so it stays
# in the builder and the runtime image gets just the virtualenv.
# Pinned to a release tag rather than bare `slim` so a base-image change is a
# deliberate edit, not something that happens on the next rebuild.
FROM python:3.11-slim-bookworm AS builder

RUN apt-get update && apt-get install -y --no-install-recommends build-essential && \
    rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# CPU-only PyTorch first. This host has no GPU; the default PyPI torch wheel
# drags in ~4 GB of CUDA/nvidia/triton libraries that are never used. Once torch
# is installed, `pip install -r requirements.txt` keeps it (already satisfied),
# so no CUDA build is pulled back in by sentence-transformers or pyannote.
ARG TORCH_VERSION=2.15.0
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
        "torch==${TORCH_VERSION}" torchaudio

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && \
    ! pip list 2>/dev/null | grep -iE '^(nvidia-|triton |cuda-)'


FROM python:3.11-slim-bookworm

# Runtime system deps: ffmpeg (audio cutting), libsndfile1 (librosa/soundfile),
# curl (container healthcheck).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Everything the container runs is baked in (no bind-mount of ./): alembic for
# migrations, scripts for create_admin and the maintenance jobs, tests for
# `make test`.
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts ./scripts
COPY tests ./tests
COPY init.sql ./

# Run as a non-root user. The HF cache lives in this user's home, which is where
# the compose hf_cache volume mounts.
RUN useradd --create-home --uid 10001 app && \
    mkdir -p /app/data/subs /app/data/rag_index /home/app/.cache/huggingface && \
    chown -R app:app /app /home/app

USER app

EXPOSE 8000

# Liveness only: is uvicorn answering at all? /health returns 503 when the DB,
# Redis or the worker is down; that is reported and handled by
# scripts/healthcheck.sh on the host, not by marking the web container unhealthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -s -o /dev/null -m 4 http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
