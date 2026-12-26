# Production image for the Klyra Web Studio & HTTP API.
#
# Build:  docker build -t klyra .
# Run:    docker run -p 8765:8765 --env-file .env \
#           -v klyra-docs:/app/docs -v klyra-qdrant:/app/.qdrant \
#           -v klyra-jobs:/app/state klyra

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    docker.io \
    libreoffice \
    pandoc \
    poppler-utils \
    texlive-latex-base \
    texlive-pictures \
    texlive-latex-extra \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user
RUN useradd -m -u 1000 klyra
WORKDIR /app

COPY pyproject.toml .
COPY src/ src/
COPY docker/ docker/

# Install package + dev dependencies (pytest, httpx) so test suites can run inside the container
RUN pip install --no-cache-dir ".[dev]"

# Runtime state directories - see the volume mounts in the docstring above.
RUN mkdir -p /app/docs /app/state /app/.db /app/.qdrant /tmp/crewai_storage \
    && chown -R klyra:klyra /app /tmp/crewai_storage

ENV HOME=/tmp
ENV CREWAI_STORAGE_DIR=/tmp/crewai_storage
ENV KLYRA_CHROMA_DIR=/app/.chroma
ENV KLYRA_QDRANT_DIR=/app/.qdrant
ENV KLYRA_JOBS_DB=/app/state/jobs.sqlite3
ENV FORWARDED_ALLOW_IPS=127.0.0.1

USER klyra
EXPOSE 8765
ENTRYPOINT ["uvicorn", "klyra.web.server:app", "--host", "0.0.0.0", "--port", "8765", "--proxy-headers", "--ws-ping-interval", "30", "--ws-ping-timeout", "120"]
