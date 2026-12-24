# syntax=docker/dockerfile:1.7

# Immutable multi-platform index for Docker Official Image
# python:3.12.16-slim-bookworm, recorded 2026-12-22.  Keeping the patch and
# digest together makes the image identity a reviewable input to later
# measured-image attestation rather than a moving tag.
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS dependencies

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_PROGRESS=1

WORKDIR /build/creek-tools
COPY creek-tools/pyproject.toml creek-tools/uv.lock ./

# Install the committed production resolution directly from uv.lock into a
# relocatable venv. The source tree is copied only in the final stage, so
# dependency reuse never risks retaining operator files. The only extras are
# the SDKs for the vendors a managed vault advertises in
# `request_key_providers` (ADR-0015), the parsers POST /v1/uploads routes
# documents, spreadsheets and presentations to, and the embeddings cache
# stack (numpy + pyarrow) the pool-route bulk link pass behind POST /v1/links
# needs to persist 00-Creek-Meta/embeddings.parquet (#1904): without them a
# relayed key, an uploaded .docx or a link pass dies on ModuleNotFoundError.
# The local embedding model (the `embeddings` extra: sentence-transformers and
# torch) is deliberately absent; a managed vault embeds through the pool. OCR
# is deliberately absent (it also needs system binaries; the image ingestor
# degrades without it). tests/test_container_image_contract.py pins the exact
# set and walks uv.lock to prove the model stack stays out.
RUN python -m pip install --no-cache-dir "uv==0.13.4" \
    && uv sync --locked --no-dev --no-install-project \
       --extra anthropic --extra openai \
       --extra documents --extra spreadsheets --extra presentations \
       --extra embeddings-cache

FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

LABEL org.opencontainers.image.source="https://github.com/Geoffe-Ga/Creek-Vault" \
      org.opencontainers.image.title="Creek single-vault runtime" \
      org.opencontainers.image.description="One authenticated /v1 consumer over one mounted Creek vault"

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/opt/creek/creek-tools" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY --from=dependencies /opt/venv /opt/venv
COPY creek-tools/creek /opt/creek/creek-tools/creek
COPY creek-tools/creek_mcp /opt/creek/creek-tools/creek_mcp
COPY docs/Ontology /opt/creek/docs/Ontology

# The runtime user cannot write beside the source, so what is not compiled here
# is compiled again on every start: the standard library (the base image ships
# it without bytecode), every dependency and Creek. On a shared-cpu-1x that ran
# a woken vault's first reflection past its 30 seconds.
RUN python -m compileall -q -x '/tests?/' \
        --invalidation-mode unchecked-hash \
        /usr/local/lib/python3.12 /opt/venv/lib /opt/creek

# A newly-created named volume inherits /vault's ownership. Bind mounts must
# grant uid/gid 10001 access before startup; the entry point never escalates.
RUN groupadd --gid 10001 creek \
    && useradd --uid 10001 --gid 10001 --no-create-home \
       --home-dir /nonexistent --shell /usr/sbin/nologin creek \
    && mkdir --mode=0750 /vault \
    && chown 10001:10001 /vault

EXPOSE 8823
STOPSIGNAL SIGTERM
USER 10001:10001

# Do not declare VOLUME: Docker would silently supply an anonymous volume and
# defeat the entry point's "operator explicitly mounted durable storage" gate.
HEALTHCHECK --interval=10s --timeout=4s --start-period=20s --retries=3 CMD ["python", "-m", "creek_mcp.container_health"]
ENTRYPOINT ["python", "-m", "creek_mcp.container_runtime"]
