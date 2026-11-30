"""Adapter export to S3-compatible object storage.

Given a trained adapter directory on the workspace, uploads all files
to an S3 bucket configured via values.yaml + a Kubernetes Secret. The
result is intended to be consumed by external serving stacks (MLIS with
vLLM --enable-lora, etc.) that mount from S3.

Credentials are read from environment variables at pod startup — the
chart wires the `minio-credentials` Secret's keys into the orchestrator
container's env. No credentials appear in code, values.yaml, or logs.

Design notes:
- Synchronous: total upload for a typical LoRA adapter (~60MB) completes
  in a few seconds over in-cluster networking. If a customer's adapter
  grows into full-parameter merged models (multi-GB), we revisit — but
  for LoRA-only, sync-with-timeout is the right shape.
- Overwrite semantics: existing objects with the same key are replaced.
  This matches how MLIS deployments will re-pull from S3 on restart.
- Path style addressing: MinIO defaults to path-style (bucket in URL path,
  not subdomain). We force this — virtual-host style requires DNS wildcards
  MinIO doesn't have by default.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from .models import ExportAdapterResponse
from .settings import Settings

log = logging.getLogger("orchestrator.s3_export")


@dataclass(frozen=True)
class S3Credentials:
    """Loaded from container env at request time (not import time —
    if the operator rotates the secret, we pick up the new value on
    the next call rather than needing a pod restart)."""
    endpoint: str
    access_key: str
    secret_key: str
    bucket: str

    @classmethod
    def from_env(cls) -> "S3Credentials":
        """Read from the env vars the chart injects from `minio-credentials`.

        Missing vars → raises RuntimeError with a clear message so the
        endpoint returns 500 with a fix-forward hint rather than a
        cryptic AWS error later in the upload.
        """
        endpoint = os.environ.get("S3_ENDPOINT", "").strip()
        access_key = os.environ.get("S3_ACCESS_KEY", "").strip()
        secret_key = os.environ.get("S3_SECRET_KEY", "").strip()
        bucket = os.environ.get("S3_BUCKET", "").strip()
        missing = [
            name for name, val in [
                ("S3_ENDPOINT", endpoint),
                ("S3_ACCESS_KEY", access_key),
                ("S3_SECRET_KEY", secret_key),
                ("S3_BUCKET", bucket),
            ]
            if not val
        ]
        if missing:
            raise RuntimeError(
                f"S3 credentials not configured: missing env vars {missing}. "
                f"Ensure the chart's s3.credentialsSecret references a Secret with "
                f"keys 'endpoint', 'access-key', 'secret-key', and 'bucket'."
            )
        return cls(endpoint=endpoint, access_key=access_key,
                   secret_key=secret_key, bucket=bucket)


def _iter_adapter_files(adapter_dir: Path) -> list[tuple[Path, str]]:
    """Return [(local_path, key_suffix), ...] for every file to upload.

    Walks the adapter directory recursively. The key_suffix is the path
    relative to adapter_dir with forward slashes (S3 keys are always
    slash-separated regardless of the client's OS).

    Skips typical noise:
      - Hidden files/directories (leading '.')
      - Files larger than 5GB (S3 single-PUT limit; if we hit these,
        we need multipart, which we defer to a later release since LoRA
        adapters don't approach this size)
    """
    entries: list[tuple[Path, str]] = []
    for path in sorted(adapter_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(adapter_dir)
        # Skip hidden paths at any level
        if any(part.startswith(".") for part in rel.parts):
            continue
        # Skip oversized files — we don't do multipart yet
        try:
            if path.stat().st_size > 5 * 1024 * 1024 * 1024:
                log.warning("Skipping %s: exceeds 5GB single-PUT limit", path)
                continue
        except OSError:
            continue
        key_suffix = "/".join(rel.parts)  # forward slashes always
        entries.append((path, key_suffix))
    return entries


def export_adapter_to_s3(
    settings: Settings,
    adapter_path: str,
    s3_key_prefix: str,
    timeout_seconds: int = 90,
) -> ExportAdapterResponse:
    """Upload every file under adapter_path to s3://<bucket>/<key_prefix>/.

    Returns the S3 URI + counts. Raises RuntimeError on any upload failure
    (surfaced as 500 with details).
    """
    adapter_dir = Path(adapter_path)
    if not adapter_dir.exists() or not adapter_dir.is_dir():
        # Convert to ValueError so the endpoint can return 400 (client error)
        # instead of 500 (server error). Missing adapter is a user mistake.
        raise ValueError(
            f"adapter_path {adapter_path!r} does not exist or is not a directory"
        )

    # Normalize the key prefix: strip leading/trailing slashes, disallow
    # traversal patterns. This is user-supplied so we treat it defensively.
    key_prefix = s3_key_prefix.strip().strip("/")
    if not key_prefix:
        raise ValueError("s3_key_prefix must be non-empty")
    if ".." in key_prefix.split("/") or key_prefix.startswith("/"):
        raise ValueError(f"s3_key_prefix contains disallowed patterns: {s3_key_prefix!r}")

    creds = S3Credentials.from_env()

    # Build the boto3 client. force_path_style is required for MinIO
    # (virtual-host style requires DNS wildcards).
    client = boto3.client(
        "s3",
        endpoint_url=creds.endpoint,
        aws_access_key_id=creds.access_key,
        aws_secret_access_key=creds.secret_key,
        config=BotoConfig(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=10,
            read_timeout=timeout_seconds,
        ),
        # verify=False here would be an HPE-internal-CA workaround, but
        # MinIO on the demo cluster is plain HTTP so we don't need it.
        # If a customer runs MinIO with TLS + internal CA, add a values.yaml
        # toggle for verify path here.
    )

    entries = _iter_adapter_files(adapter_dir)
    if not entries:
        raise ValueError(f"No files found under {adapter_path!r} to upload")

    total_bytes = 0
    uploaded_keys: list[str] = []

    for local_path, key_suffix in entries:
        key = f"{key_prefix}/{key_suffix}"
        size = local_path.stat().st_size
        log.info("Uploading %s (%d bytes) to s3://%s/%s",
                 local_path, size, creds.bucket, key)
        try:
            client.upload_file(str(local_path), creds.bucket, key)
        except (ClientError, BotoCoreError) as e:
            raise RuntimeError(
                f"Failed to upload {local_path} to s3://{creds.bucket}/{key}: {e}"
            ) from e
        total_bytes += size
        uploaded_keys.append(key)

    s3_uri = f"s3://{creds.bucket}/{key_prefix}"
    log.info("Uploaded %d files (%d bytes) to %s",
             len(uploaded_keys), total_bytes, s3_uri)

    return ExportAdapterResponse(
        ok=True,
        s3_uri=s3_uri,
        bucket=creds.bucket,
        key_prefix=key_prefix,
        n_files=len(uploaded_keys),
        total_bytes=total_bytes,
        endpoint=creds.endpoint,
    )
