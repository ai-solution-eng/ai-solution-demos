"""Merged-model export to S3.

Given a trained LoRA adapter, spawn a Kubernetes Job that:
  1. Reads adapter_config.json to find the base model
  2. Runs `llamafactory-cli export` to merge base + adapter into a
     full-parameter model (~6 GB for Qwen2.5-3B)
  3. Uploads the merged output directory to S3

Async by design — merge + upload takes 2-5 minutes for a 3B model. Returns
a merge_id immediately; caller polls status and reads final result.

Why merged vs adapter-only:
  - Adapter-only (export_adapter_to_s3) is the LoRA-native path — needs a
    serving stack that supports vLLM's --enable-lora + --lora-modules.
  - Merged is the point-and-click path — a full model directory that any
    OpenAI-compatible serving stack can load with just --model /mnt/models.
  - MLIS's default deploy flow expects a merged model (config.json + weights
    at the mount root), so this is the path most demos will use.
"""

from __future__ import annotations

import json
import logging
import random
import re
import string
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException

from .jobs import _ensure_loaded as _ensure_k8s_loaded
from .models import MergeExportStatusResponse, MergeExportLaunchResponse
from .settings import Settings

log = logging.getLogger("orchestrator.merge_export")


def _new_merge_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{suffix}"


def _merge_job_name(merge_id: str) -> str:
    return f"merge-{merge_id}"


def _derive_training_id(adapter: Path, workspace_dir: Path) -> str:
    """Same convention as custom_eval — adapter under jobs/<id>/output/ → <id>.
    Falls back to adapter basename for non-convention paths."""
    jobs_dir = workspace_dir / "jobs"
    try:
        adapter_resolved = adapter.resolve()
        if adapter_resolved.parent.parent == jobs_dir.resolve():
            return adapter_resolved.parent.name
    except (OSError, ValueError):
        pass
    return adapter.name or "unknown"


def _read_adapter_base_model(adapter_dir: Path) -> Optional[str]:
    """Read adapter_config.json and return the base_model_name_or_path.
    Returns None if the file is missing or malformed."""
    config_file = adapter_dir / "adapter_config.json"
    if not config_file.exists():
        return None
    try:
        data = json.loads(config_file.read_text())
        return data.get("base_model_name_or_path")
    except (OSError, json.JSONDecodeError):
        return None


def _substitute(text: str, subs: dict[str, Any]) -> str:
    """Same $((TOKEN)) substitution pattern as jobs.py and custom_eval.py."""
    def repl(match: re.Match) -> str:
        key = match.group(1)
        if key not in subs:
            raise KeyError(f"Template token $(({key})) has no substitution value")
        return str(subs[key])
    result = re.sub(r"\$\(\(([A-Z_]+)\)\)", repl, text)
    leftover = re.findall(r"\$\(\(([A-Z_]+)\)\)", result)
    if leftover:
        raise KeyError(f"Unfilled template tokens: {leftover}")
    return result


def launch_merge_export(
    settings: Settings,
    adapter_path: str,
    s3_key_prefix: str,
    base_model: Optional[str] = None,
) -> MergeExportLaunchResponse:
    """Spawn the K8s Job that merges the adapter and uploads to S3.

    Validation:
      - adapter_path must exist as a directory
      - s3_key_prefix must be non-empty and path-safe
      - If base_model isn't provided, adapter_config.json must have it
    """
    adapter = Path(adapter_path)
    if not adapter.exists() or not adapter.is_dir():
        raise ValueError(f"adapter_path {adapter_path!r} does not exist or is not a directory")

    key_prefix = s3_key_prefix.strip().strip("/")
    if not key_prefix:
        raise ValueError("s3_key_prefix must be non-empty")
    if ".." in key_prefix.split("/") or key_prefix.startswith("/"):
        raise ValueError(f"s3_key_prefix contains disallowed patterns: {s3_key_prefix!r}")

    resolved_base = base_model or _read_adapter_base_model(adapter)
    if not resolved_base:
        raise ValueError(
            f"Could not determine base model. Either pass base_model explicitly, "
            f"or ensure adapter_config.json has base_model_name_or_path."
        )

    merge_id = _new_merge_id()
    name = _merge_job_name(merge_id)
    training_id = _derive_training_id(adapter, settings.workspace_dir)

    # Merge scratch lives at /workspace/merged/<training_id>/ — orchestrator-writable,
    # sibling to jobs/ and custom_eval/. Container will write the merged output here,
    # then upload, then leave the summary behind (cleaning the ~6GB merged files).
    output_dir = settings.workspace_dir / "merged" / training_id
    output_dir.mkdir(parents=True, exist_ok=True)

    # Config JSON the container reads
    config = {
        "adapter_path": str(adapter),
        "base_model": resolved_base,
        "merge_output_dir": str(output_dir / "output"),
        "summary_file": str(output_dir / "summary.json"),
        "s3_key_prefix": key_prefix,
        "merge_id": merge_id,
    }
    config_path = output_dir / "config.json"
    config_path.write_text(json.dumps(config, indent=2))

    # Render the Job manifest from template
    template_text = settings.merge_export_job_template_path.read_text()
    subs = {
        "MERGE_ID": merge_id,
        "JOB_NAME": name,
        "CONFIG_PATH": str(config_path),
        "TRAINING_ID": training_id,
    }
    rendered_yaml = _substitute(template_text, subs)
    manifest = yaml.safe_load(rendered_yaml)

    _ensure_k8s_loaded()
    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(
            namespace=settings.job_template.namespace,
            body=manifest,
        )
    except ApiException as e:
        raise RuntimeError(f"Failed to create merge export Job {name}: {e}") from e

    log.info("Launched merge export Job %s (adapter=%s, base=%s)",
             name, adapter_path, resolved_base)

    return MergeExportLaunchResponse(
        ok=True,
        merge_id=merge_id,
        job_name=name,
        adapter_path=str(adapter),
        base_model=resolved_base,
        s3_key_prefix=key_prefix,
        output_dir=str(output_dir),
    )


def get_merge_export_state(settings: Settings, merge_id: str) -> MergeExportStatusResponse:
    """Poll K8s for merge Job status. Returns state + reads summary.json if done."""
    _ensure_k8s_loaded()
    batch = client.BatchV1Api()
    job_name = _merge_job_name(merge_id)

    try:
        job = batch.read_namespaced_job(
            name=job_name, namespace=settings.job_template.namespace,
        )
    except ApiException as e:
        if e.status == 404:
            return MergeExportStatusResponse(
                ok=False,
                merge_id=merge_id,
                state="unknown",
                message=f"Job {job_name} not found",
            )
        return MergeExportStatusResponse(
            ok=False, merge_id=merge_id, state="unknown", message=str(e),
        )

    status = job.status
    state = "pending"
    message = None
    if status:
        if status.succeeded:
            state = "succeeded"
        elif status.failed:
            state = "failed"
            if status.conditions:
                for c in status.conditions:
                    if c.type == "Failed":
                        message = c.message or c.reason
                        break
        elif status.active:
            state = "running"

    # If succeeded, read the summary.json to surface S3 URI + file counts
    result: dict = {}
    if state == "succeeded":
        # Reconstruct output_dir from convention. We need to find <training_id>
        # from the job — best kept in Job labels rather than reconstructed.
        try:
            job_labels = job.metadata.labels or {}
            training_id = job_labels.get("agentic-finetune/training-id", "")
            if training_id:
                summary_file = settings.workspace_dir / "merged" / training_id / "summary.json"
                if summary_file.exists():
                    result = json.loads(summary_file.read_text())
        except (OSError, json.JSONDecodeError) as e:
            log.warning("Failed to read merge summary: %s", e)

    return MergeExportStatusResponse(
        ok=state != "unknown",
        merge_id=merge_id,
        state=state,
        message=message,
        s3_uri=result.get("s3_uri"),
        bucket=result.get("bucket"),
        key_prefix=result.get("key_prefix"),
        n_files=result.get("n_files"),
        total_bytes=result.get("total_bytes"),
        merge_seconds=result.get("merge_seconds"),
        upload_seconds=result.get("upload_seconds"),
    )
