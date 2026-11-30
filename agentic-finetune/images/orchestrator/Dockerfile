FROM python:3.11-slim AS base

# Non-root UID matching the chart's securityContext (runAsUser: 1000)
RUN groupadd -g 1000 app && useradd -u 1000 -g 1000 -m -s /bin/bash app

WORKDIR /app

# System deps: just curl for healthcheck convenience. Slim image already has tini-like init via uvicorn.
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Python deps in their own layer for caching
COPY pyproject.toml ./
RUN pip install --no-cache-dir \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.32" \
        "pydantic>=2.5" \
        "pyyaml>=6.0" \
        "kubernetes>=31.0" \
        "httpx>=0.27" \
        "boto3>=1.35"

# App code
COPY app/ ./app/

# Read-only root filesystem friendly: ensure no writes needed outside /workspace + /tmp
USER 1000:1000

EXPOSE 8080

# Liveness/readiness probes hit /healthz — kept absurdly cheap on purpose.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8080/healthz || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--log-level", "info"]
