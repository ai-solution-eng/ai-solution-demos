"""0.6.0: Export tooling for Jev-style classification adapters.

Two paths:
  * export_classification_adapter_to_s3    — sync, ~260 MB tarball
  * launch_classification_merge_export      — async K8s Job, ~6 GB merged
  * get_classification_merge_export_status  — poll the Job

Parallels merge_export.py for the SFT track but preserves the Clef
decision head + classification_schema.json on both paths so the
exported artifact is deployable via MLIS as a standalone classifier.
"""

from __future__ import annotations

import io
import json
import logging
import os
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException

from .jobs import _ensure_loaded, _new_job_id, _substitute
from .settings import Settings

log = logging.getLogger("orchestrator.export_classification")


# ---------- naming conventions ----------------------------------------------


def _new_merge_id() -> str:
    """Timestamp + random suffix. Same convention as training jobs."""
    return _new_job_id()  # reuse the shared jobs._new_job_id


def _merge_job_name(merge_id: str) -> str:
    """K8s Job name. Prefix distinguishes from SFT merge Jobs (which use merge-)."""
    return f"cmerge-{merge_id}"


# ---------- adapter-only sync export ----------------------------------------


def export_classification_adapter_to_s3(
    settings: Settings,
    adapter_path: str,
    s3_key_prefix: str,
) -> dict[str, Any]:
    """Pack the adapter dir + Clef head + schema + calibration into a tar.gz
    and upload it to S3 under the given prefix.

    Returns {ok, adapter_path, s3_bucket, s3_key, s3_uri, size_bytes, n_files}.
    Raises ValueError on bad input, RuntimeError on S3 failure.
    """
    adapter = Path(adapter_path)
    if not adapter.exists() or not adapter.is_dir():
        raise ValueError(
            f"adapter_path {adapter_path!r} does not exist or is not a directory"
        )

    key_prefix = s3_key_prefix.strip().strip("/")
    if not key_prefix:
        raise ValueError("s3_key_prefix must be non-empty")
    if ".." in key_prefix.split("/") or key_prefix.startswith("/"):
        raise ValueError(f"s3_key_prefix contains disallowed patterns: {s3_key_prefix!r}")

    # Collect files to include. Everything in the adapter dir is relevant
    # except training-intermediate junk (checkpoint subdirs, tensorboard).
    EXCLUDE = (
        "checkpoint-",          # intermediate training checkpoints
        ".unsloth-save-",       # unsloth scratch dirs
        "runs",                 # tensorboard
        "wandb",                # wandb cache
    )
    files: list[Path] = []
    for path in sorted(adapter.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(adapter)
        if any(part.startswith(EXCLUDE) or part == exc.rstrip("-")
               for part in rel.parts for exc in EXCLUDE):
            continue
        # Skip very large files that are training byproducts, not needed to serve.
        if path.stat().st_size > 2 * 1024 * 1024 * 1024:  # >2 GB
            log.warning(f"skipping oversized file for adapter export: {rel} "
                        f"({path.stat().st_size / 1e9:.1f} GB)")
            continue
        files.append(path)

    if not files:
        raise RuntimeError(f"No files found under {adapter_path} to package")

    # Build tar.gz in-memory. Size cap for adapter-only path is ~500MB
    # practical — if it exceeds that, the caller should use the merged
    # Job-based path instead.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for f in files:
            tar.add(f, arcname=str(f.relative_to(adapter)))
    tarball_bytes = buf.getvalue()

    if len(tarball_bytes) > 500 * 1024 * 1024:
        raise RuntimeError(
            f"Adapter tarball is {len(tarball_bytes) / 1e6:.0f} MB — exceeds the "
            f"500 MB sync-upload cap. Use launch_classification_merge_export for "
            f"this adapter instead (it spawns a Job that can handle larger payloads)."
        )

    # Upload. S3 credentials pulled from the same env the orchestrator Pod gets.
    import boto3
    endpoint = os.environ.get("S3_ENDPOINT")
    access = os.environ.get("S3_ACCESS_KEY")
    secret = os.environ.get("S3_SECRET_KEY")
    bucket = os.environ.get("S3_BUCKET")
    if not all((endpoint, access, secret, bucket)):
        raise RuntimeError(
            "S3 not configured. Set S3_ENDPOINT / S3_ACCESS_KEY / S3_SECRET_KEY "
            "/ S3_BUCKET env vars on the orchestrator Pod (via the "
            "minio-credentials Secret) to use S3 export."
        )
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
    )

    # One archive object under the prefix, named by adapter dir basename.
    archive_name = f"{adapter.name}.tar.gz" if adapter.name else "classification-adapter.tar.gz"
    key = f"{key_prefix}/{archive_name}"
    log.info(f"uploading {len(tarball_bytes)} bytes to s3://{bucket}/{key}")
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=tarball_bytes)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"S3 upload failed: {type(e).__name__}: {e}") from e

    return {
        "ok": True,
        "adapter_path": str(adapter),
        "s3_bucket": bucket,
        "s3_key": key,
        "s3_uri": f"s3://{bucket}/{key}",
        "size_bytes": len(tarball_bytes),
        "n_files": len(files),
    }


# ---------- merged async export via K8s Job ---------------------------------


def launch_classification_merge_export(
    settings: Settings,
    adapter_path: str,
    s3_key_prefix: str,
    base_model: Optional[str] = None,
) -> dict[str, Any]:
    """Spawn the Clef-aware merge-export Job. Returns (merge_id, job_name, output_dir).

    The Job merges LoRA into the base model, preserves the Clef decision
    head, packages auxiliary files (schema + calibration), and uploads
    the whole tree to S3 under <s3_key_prefix>/<file-relpath>.
    """
    _ensure_loaded()

    adapter = Path(adapter_path)
    if not adapter.exists() or not adapter.is_dir():
        raise ValueError(
            f"adapter_path {adapter_path!r} does not exist or is not a directory"
        )

    key_prefix = s3_key_prefix.strip().strip("/")
    if not key_prefix:
        raise ValueError("s3_key_prefix must be non-empty")
    if ".." in key_prefix.split("/") or key_prefix.startswith("/"):
        raise ValueError(f"s3_key_prefix contains disallowed patterns: {s3_key_prefix!r}")

    # Resolve base_model: caller override > adapter's summary.json > adapter_config.json
    resolved_base = base_model or _read_adapter_base_model(adapter)
    if not resolved_base:
        raise ValueError(
            f"Could not determine base_model. Either pass base_model explicitly, "
            f"or ensure {adapter / 'summary.json'} or {adapter / 'adapter_config.json'} "
            f"records it."
        )

    merge_id = _new_merge_id()
    name = _merge_job_name(merge_id)
    training_id = _derive_training_id(adapter, settings.workspace_dir)

    # Scratch space for the merged model + summary. Sibling of jobs/ and
    # classification_eval/.
    output_dir = settings.workspace_dir / "merged-classification" / training_id
    output_dir.mkdir(parents=True, exist_ok=True)

    config = {
        "merge_id": merge_id,
        "adapter_path": str(adapter),
        "base_model": resolved_base,
        "merge_output_dir": str(output_dir / "output"),
        "summary_file": str(output_dir / "summary.json"),
        "s3_key_prefix": key_prefix,
    }
    config_path = output_dir / "config.json"
    config_path.write_text(json.dumps(config, indent=2))

    # Render manifest
    tpl_path = settings.merge_export_classification_template_path
    tpl_text = tpl_path.read_text()
    rendered = _substitute(tpl_text, {
        "MERGE_ID": merge_id,
        "JOB_NAME": name,
        "CONFIG_PATH": str(config_path),
        "TRAINING_ID": training_id,
    })
    manifest = yaml.safe_load(rendered)

    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(namespace=settings.job_namespace, body=manifest)
    except ApiException as e:
        raise RuntimeError(
            f"Failed to create classification merge Job {name}: "
            f"{e.reason} (status {e.status})"
        ) from e

    log.info("launched classification merge %s (job %s, adapter %s, base %s)",
             merge_id, name, adapter_path, resolved_base)

    return {
        "ok": True,
        "merge_id": merge_id,
        "job_name": name,
        "adapter_path": str(adapter),
        "base_model": resolved_base,
        "s3_key_prefix": key_prefix,
        "output_dir": str(output_dir),
    }


def get_classification_merge_export_status(
    settings: Settings, merge_id: str,
) -> dict[str, Any]:
    """Poll the merge Job; return state + summary (if done)."""
    _ensure_loaded()
    name = _merge_job_name(merge_id)

    batch = client.BatchV1Api()
    try:
        job = batch.read_namespaced_job(name=name, namespace=settings.job_namespace)
    except ApiException as e:
        if e.status == 404:
            return {
                "ok": False,
                "merge_id": merge_id,
                "state": "unknown",
                "message": f"Job {name} not found. May have been GC'd or never created.",
            }
        raise

    status = job.status
    if status is None:
        state = "pending"
    elif status.succeeded:
        state = "succeeded"
    elif status.failed:
        state = "failed"
    elif status.active:
        state = "running"
    else:
        state = "pending"

    summary = _read_merge_summary(settings, merge_id)
    s3_uri = summary.get("s3_uri") if summary else None

    return {
        "ok": state in ("succeeded", "running", "pending"),
        "merge_id": merge_id,
        "state": state,
        "s3_uri": s3_uri,
        "summary": summary,
    }


# ---------- internals --------------------------------------------------------


def _derive_training_id(adapter: Path, workspace_dir: Path) -> str:
    """The training_id is the Job id that produced the adapter; typically the
    adapter dir's grandparent name (e.g. /workspace/jobs/<id>/output/)."""
    try:
        rel = adapter.resolve().relative_to(workspace_dir.resolve())
        parts = rel.parts
        if len(parts) >= 2 and parts[0] == "jobs":
            return parts[1]
    except (ValueError, RuntimeError):
        pass
    # Fallback: use the adapter's own basename (matches merge_export.py behavior).
    return adapter.name or adapter.parent.name or "unknown"


def _read_adapter_base_model(adapter_dir: Path) -> Optional[str]:
    """Look for the base_model in adapter metadata.

    Priority:
      1. summary.json → config.base_model (written by the 0.5.0+ trainer)
      2. adapter_config.json → base_model_name_or_path (PEFT convention)
    """
    summary_path = adapter_dir / "summary.json"
    if summary_path.exists():
        try:
            data = json.loads(summary_path.read_text())
            bm = data.get("base_model") or data.get("config", {}).get("base_model")
            if bm:
                return bm
        except (OSError, json.JSONDecodeError):
            pass
    cfg_path = adapter_dir / "adapter_config.json"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text())
            return data.get("base_model_name_or_path")
        except (OSError, json.JSONDecodeError):
            pass
    return None


def _read_merge_summary(settings: Settings, merge_id: str) -> Optional[dict]:
    """Walk the merged-classification scratch dirs for summary.json with this merge_id."""
    root = settings.workspace_dir / "merged-classification"
    if not root.exists():
        return None
    for summary_path in root.rglob("summary.json"):
        try:
            data = json.loads(summary_path.read_text())
            if data.get("merge_id") == merge_id:
                return data
        except (OSError, json.JSONDecodeError):
            continue
    return None
