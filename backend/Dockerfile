# syntax=docker/dockerfile:1.7
#
# One image for the API (uvicorn) and the ARQ worker; docker-compose picks the command.

# ---------- builder: dependencies + model weights into an isolated venv ----------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FASTEMBED_CACHE_PATH=/opt/models/fastembed

WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml ./
COPY app ./app
RUN pip install --upgrade pip && pip install .

# Fetch model weights at build time: the runtime user cannot write to site-packages, and a
# worker should never download models on its first job.
#   - RapidOCR detection/recognition ONNX models (stored inside the rapidocr package)
#   - the bge-small embedding model used by the hybrid resolver (FASTEMBED_CACHE_PATH)
RUN python -c "from rapidocr import RapidOCR; RapidOCR()" \
    && python -c "from app.services.embeddings import get_embedding_service as g; g().embed_text('warm up')"

# ---------- runtime: slim image, non-root user ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    FASTEMBED_CACHE_PATH=/opt/models/fastembed \
    UPLOAD_DIR=/app/storage/uploads

# libgomp: ONNX Runtime's OpenMP threads.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system veritas \
    && useradd --system --gid veritas --home-dir /app --shell /usr/sbin/nologin veritas

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder --chown=veritas:veritas /opt/models /opt/models
COPY --chown=veritas:veritas alembic.ini ./alembic.ini
COPY --chown=veritas:veritas alembic ./alembic
COPY --chown=veritas:veritas app ./app

RUN mkdir -p /app/storage/uploads && chown -R veritas:veritas /app/storage

USER veritas
EXPOSE 8000

# Default: migrate, seed (idempotent) and serve. The worker service overrides the command.
CMD ["sh", "-c", "set -e; alembic upgrade head; python -m app.scripts.seed_reference_data; arq app.worker.tasks.WorkerSettings & exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

