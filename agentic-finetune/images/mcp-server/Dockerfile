FROM python:3.11-slim AS base

# Non-root UID matching the chart's securityContext (runAsUser: 1000)
RUN groupadd -g 1000 app && useradd -u 1000 -g 1000 -m -s /bin/bash app

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
# mcp pinned to <2: v2.x renamed FastMCP → MCPServer and shuffled several
# module paths. See https://py.sdk.modelcontextprotocol.io/v2/migration/
# Bumping past 2.0 requires a code migration — not just a version bump.
RUN pip install --no-cache-dir \
        "mcp[cli]>=1.2,<2" \
        "httpx>=0.27" \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.32" \
        "pydantic>=2.5"

COPY app/ ./app/

USER 1000:1000

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8765/healthz || exit 1

CMD ["python", "-m", "app.server"]
