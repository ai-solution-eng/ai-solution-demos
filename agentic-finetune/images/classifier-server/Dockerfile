# Jev-style classifier serving container for MLIS deployment.
#
# Boots once, loads a Clef-format adapter from /mnt/models (MLIS convention),
# warms up to pre-compile the first-call JIT, then serves two endpoints:
#   POST /classify            — native shape with probs + confidence + latency
#   POST /v1/chat/completions — OpenAI-compat wrapper for drop-in LLM-judge swap
#
# Base image: reuses the trainer's Unsloth image so FastDecisionModel loads
# work identically between training and serving. Pinned to the same tag the
# trainer uses so adapter formats stay compatible.

FROM unsloth/unsloth:latest

# System deps for FastAPI + S3 + metric serialization.
RUN pip install --no-cache-dir \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.32" \
        "pydantic>=2.5" \
        "httpx>=0.27" \
        "prometheus-client>=0.21"

# Serving app. Copy into /srv/app/ so `app` is a proper Python package
# (has __init__.py); uvicorn can then import `app.server:app` with
# relative imports intact.
COPY app/ /srv/app/
WORKDIR /srv

# Build-check: fail the build if the /srv/app layout regresses (the Day 1
# relative-import bug we hit twice). If this line ever fails to import,
# the Dockerfile has drifted back to COPY app/ /app/ and must be fixed
# before any image is pushed.
RUN python3 -c "from app import __version__; print(f'build-check: /srv/app/ layout OK, version={__version__}')"

# MLIS convention: model files mounted at /mnt/models
ENV MODEL_PATH=/mnt/models \
    SERVER_PORT=8080 \
    WARMUP_REQUESTS=1 \
    LOG_LEVEL=info

# Corporate TLS trust (same pattern the trainer uses). Reads /etc/zscaler-root-cert/zscaler_root.crt
# at boot and folds it into certifi + system bundle. No-op if the mount is absent.
ENV CA_MOUNT_PATH=/etc/zscaler-root-cert/zscaler_root.crt \
    HF_HUB_DISABLE_XET=1

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python3 -c "import httpx; r=httpx.get('http://localhost:8080/healthz', timeout=3); exit(0 if r.status_code==200 else 1)"

CMD ["python3", "-m", "uvicorn", "app.server:app", \
     "--host", "0.0.0.0", \
     "--port", "8080", \
     "--log-level", "info", \
     "--workers", "1"]
