# Dockerfile — TRAM standalone image
#
# Single-node deployment: combines manager and worker roles in one container.
# Use this for development, testing, or small single-node production deployments.
# For distributed deployments use Dockerfile.manager + Dockerfile.worker instead.
#
# Includes all tested extras from both manager and worker images plus AI features.
# Not yet tested (disabled; re-enable per image when validated):
#   mqtt, amqp, nats, gnmi, influxdb, redis, elasticsearch, opensearch
#
# Stage 0  ui-builder  — builds tram-ui static assets (Node 20)
# Stage 1  builder     — builds the Python wheel
# Stage 2  runtime     — final image (wheel + bundled MIB assets + UI assets)

# ── Stage 0: build web UI ────────────────────────────────────────────────────
# $BUILDPLATFORM: run node natively on the build host regardless of target arch.
# The output (static JS/CSS) is architecture-independent; running node under
# QEMU emulation on the arm64 leg is slow and prone to libuv/V8 deadlocks.
FROM --platform=$BUILDPLATFORM node:20-alpine AS ui-builder

WORKDIR /ui-src
COPY tram/ui/package.json tram/ui/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY tram/ui/ ./
RUN npm run build

# ── Stage 0b: build next-gen web UI ─────────────────────────────────────────
FROM --platform=$BUILDPLATFORM node:20-alpine AS ui-next-builder

WORKDIR /ui-next-src
COPY tram/ui-next/package.json tram/ui-next/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY tram/ui-next/ ./
RUN npm run build

# ── Stage 1: build wheel ─────────────────────────────────────────────────────
FROM python:3.13-slim AS builder

WORKDIR /build
COPY pyproject.toml README.md ./
COPY tram/ ./tram/

RUN --mount=type=cache,target=/root/.cache/pip pip install build && python -m build --wheel

# ── Stage 2: runtime image ────────────────────────────────────────────────────
FROM python:3.13-slim

# Apply Debian security updates (libssl3t64, etc.)
RUN apt-get update && \
    apt-get upgrade -y && \
    rm -rf /var/lib/apt/lists/*

# Non-root user
RUN useradd -m -u 1000 -s /bin/bash tram

WORKDIR /app

# Standalone extras: union of manager + worker images plus AI features.
# All serializer extras are baked in (GH #79): avro, protobuf_ser (grpcio-tools),
# protobuf, asn1, msgpack_ser, parquet — the image matches the /api/plugins registry
# (schema_mismatch stays empty) and every advertised serializer works in-cluster.
# Excluded to keep the image lean (install individually as needed):
#   s3           — boto3/botocore (~60 MB): pip install tram[s3]
#   gcs          — google-cloud-storage (~50 MB): pip install tram[gcs]
#   azure        — azure-storage-blob (~30 MB): pip install tram[azure]
#   otel         — opentelemetry-sdk + OTLP exporter (~15 MB): pip install tram[otel]
# Not yet tested (disabled; re-enable when validated):
#   mqtt, amqp, nats, gnmi, influxdb, redis, elasticsearch, opensearch
# corba (omniORBpy) excluded: not on PyPI; install python3-omniorb via apt in a custom layer.
COPY --from=builder /build/dist/*.whl .
RUN --mount=type=cache,target=/root/.cache/pip whl=$(ls *.whl) && \
    pip install \
        "${whl}[manager,worker,k8s,metrics,watch,mib,protobuf_ser,protobuf,asn1,msgpack_ser,parquet,kafka,snmp,avro,jmespath,sql,websocket,prometheus_rw,ai-anthropic,ai-openai,http_accel]" && \
    rm *.whl && \
    pip uninstall -y pip && \
    rm -rf /usr/local/lib/python3.13/ensurepip

# Copy bundled SNMP MIB assets from the repo
COPY files/mibs_compiled/ /mibs/
COPY files/mibs/ /mib-sources/

# Copy web UI static assets from ui-builder stage
COPY --from=ui-builder /ui-src/dist /ui
COPY --from=ui-next-builder /ui-next-src/dist /ui-next

# Bundle pipeline templates (read-only reference examples, always available)
COPY pipelines/ /tram-templates/

# Create default pipeline, data, MIB, and schema directories; set ownership
RUN mkdir -p /pipelines /data /data/pipelines /data/mibs /data/mib-sources /mibs /mib-sources /schemas && \
    mkdir -p /home/tram/.tram && \
    chown -R tram:tram /pipelines /data /mibs /mib-sources /schemas /home/tram /app /ui /ui-next

# Same tram account; kubelet can verify a numeric UID under runAsNonRoot.
USER 1000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import os,ssl,urllib.request; p=os.environ.get('TRAM_PORT','8765'); tls=bool(os.environ.get('TRAM_TLS_CERTFILE')); ctx=ssl._create_unverified_context() if tls else None; urllib.request.urlopen(f'{\"https\" if tls else \"http\"}://localhost:{p}/api/health', context=ctx)" || exit 1

EXPOSE 8765

ENV MALLOC_ARENA_MAX=2
ENV TRAM_HTTP_ACCELERATED=1
ENV TRAM_MIB_DIR=/mibs
ENV TRAM_MIB_BUNDLED_SOURCE_DIR=/mib-sources
ENV TRAM_SCHEMA_DIR=/schemas
ENV TRAM_UI_DIR=/ui
ENV TRAM_UI_NEXT_DIR=/ui-next
ENV TRAM_UI_DEFAULT=next
ENV TRAM_TEMPLATES_DIR=/tram-templates

ENTRYPOINT ["tram"]
CMD ["daemon"]
