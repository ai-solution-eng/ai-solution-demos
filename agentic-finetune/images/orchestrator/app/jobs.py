"""K8s Job creation, status polling, and LF stdout loss parsing.

Each `launch_training` call:
  1. Generates a unique job_id (timestamp + random suffix).
  2. Renders the LF training config from the template ConfigMap → writes to
     /workspace/jobs/{job_id}/config.yaml.
  3. Renders the K8s Job manifest from the template ConfigMap.
  4. Applies the Job via the kubernetes Python client.
  5. Records job metadata in /workspace/registry/jobs.json.

`get_job_status` polls:
  - K8s Job conditions (Pending / Active / Succeeded / Failed).
  - The first Pod owned by the Job → reads its logs.
  - Parses LF's stdout for "loss: X.XX" lines to surface progress.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import string
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException

from .datasets import prepare_split
from .models import JobStatusResponse
from .registry import jobs_get, jobs_put
from .settings import Settings

log = logging.getLogger("orchestrator.jobs")


# ---------- K8s client setup ---------------------------------------------------------------------


def _load_kube() -> None:
    """Load in-cluster config when running in a pod; fall back to kubeconfig for local dev."""
    try:
        config.load_incluster_config()
        log.info("loaded in-cluster k8s config")
    except config.ConfigException:
        config.load_kube_config()
        log.info("loaded local kubeconfig")


_loaded = False
def _ensure_loaded() -> None:
    global _loaded
    if not _loaded:
        _load_kube()
        _loaded = True


# ---------- job_id minting ------------------------------------------------------------------------


def _new_job_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{suffix}"


def _job_name(job_id: str) -> str:
    # K8s names: ≤63 chars, lowercase alphanum + '-', start/end alphanumeric. Always safe.
    return f"ft-{job_id}"


# ---------- LF training config rendering ----------------------------------------------------------


# These keys mirror the $((PLACEHOLDER)) tokens in the ConfigMap's lf-config-template.yaml.
LF_PLACEHOLDERS = (
    "JOB_ID",
    "BASE_MODEL",
    "DATASET",
    "TEMPLATE",
    "LORA_RANK",
    "MAX_STEPS",
    "LEARNING_RATE",
    "CUTOFF_LEN",
    "PER_DEVICE_TRAIN_BATCH_SIZE",
    "GRADIENT_ACCUMULATION_STEPS",
)


def _substitute(template_text: str, subs: dict[str, str]) -> str:
    """Replace $((KEY)) tokens. Unknown keys remaining = bug; we error loudly."""
    out = template_text
    for k, v in subs.items():
        out = out.replace(f"$(({k}))", str(v))
    # Detect leftover placeholders
    leftover = re.findall(r"\$\(\(([A-Z_]+)\)\)", out)
    if leftover:
        raise ValueError(f"Unresolved placeholders after substitution: {sorted(set(leftover))}")
    return out


# Map LF dataset "format" to LF chat template name. Conservative defaults.
DATASET_FORMAT_TO_TEMPLATE = {
    "alpaca": "default",
    "sharegpt": "qwen",
    "openai": "qwen",
}


def _infer_template(base_model: str, dataset_format: Optional[str]) -> str:
    if dataset_format and dataset_format in DATASET_FORMAT_TO_TEMPLATE:
        return DATASET_FORMAT_TO_TEMPLATE[dataset_format]
    # Fall back to model-family heuristics
    bm = base_model.lower()
    if "qwen" in bm:
        return "qwen"
    if "llama-3" in bm or "llama3" in bm:
        return "llama3"
    return "default"


# ---------- the public functions ----------------------------------------------------------------


def launch_training(
    settings: Settings,
    dataset: str,
    base_model: Optional[str] = None,
    lora_rank: Optional[int] = None,
    max_steps: Optional[int] = None,
    learning_rate: Optional[float] = None,
    template: Optional[str] = None,
    per_device_train_batch_size: Optional[int] = None,
    gradient_accumulation_steps: Optional[int] = None,
    dataset_format: Optional[str] = None,
) -> tuple[str, str]:
    """Create the K8s Job. Returns (job_id, job_name)."""
    _ensure_loaded()
    d = settings.defaults

    job_id = _new_job_id()
    name = _job_name(job_id)

    chosen_base_model = base_model or d.base_model
    chosen_lora_rank = lora_rank or d.lora_rank
    chosen_max_steps = max_steps or d.max_steps
    chosen_lr = learning_rate or d.learning_rate
    chosen_template = template or _infer_template(chosen_base_model, dataset_format)
    chosen_bs = per_device_train_batch_size or d.per_device_train_batch_size
    chosen_ga = gradient_accumulation_steps or d.gradient_accumulation_steps

    # Ensure the dataset has train/eval splits registered. Idempotent — no-ops
    # if prepare_split was already called via /datasets/prep with the same
    # parameters. Done here defensively so launch_training can be called even
    # if the agent skipped explicit dataset_prep.
    split_result = prepare_split(settings.workspace_dir, dataset)
    if not split_result["ok"]:
        raise ValueError(
            f"Cannot launch training: dataset split preparation failed: "
            f"{split_result['error']}"
        )
    train_dataset = split_result["train_dataset_name"]
    eval_dataset = split_result["eval_dataset_name"]

    job_dir = settings.workspace_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # 1. Render the LF training config and write it to the workspace
    lf_subs = {
        "JOB_ID": job_id,
        "BASE_MODEL": chosen_base_model,
        "TRAIN_DATASET": train_dataset,
        "EVAL_DATASET": eval_dataset,
        "TEMPLATE": chosen_template,
        "LORA_RANK": chosen_lora_rank,
        "MAX_STEPS": chosen_max_steps,
        "LEARNING_RATE": chosen_lr,
        "CUTOFF_LEN": d.cutoff_len,
        "PER_DEVICE_TRAIN_BATCH_SIZE": chosen_bs,
        "GRADIENT_ACCUMULATION_STEPS": chosen_ga,
        "EVAL_STEPS": d.eval_steps,
        "PER_DEVICE_EVAL_BATCH_SIZE": d.per_device_eval_batch_size,
    }
    lf_template_text = settings.lf_config_template_path.read_text()
    rendered_lf_config = _substitute(lf_template_text, lf_subs)
    (job_dir / "config.yaml").write_text(rendered_lf_config)

    # 2. Render the K8s Job manifest
    job_template_text = settings.job_template_path.read_text()
    job_subs = {
        "JOB_ID": job_id,
        "JOB_NAME": name,
        "DATASET": dataset,
        "BASE_MODEL": chosen_base_model,
    }
    rendered_job_yaml = _substitute(job_template_text, job_subs)
    job_manifest = yaml.safe_load(rendered_job_yaml)

    # 3. Apply via K8s Python client
    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(namespace=settings.job_template.namespace, body=job_manifest)
    except ApiException as e:
        # Surface to the agent via the jobs registry
        jobs_put(
            settings.workspace_dir,
            job_id,
            {
                "name": name,
                "state": "failed",
                "message": f"Failed to create Job: {e.reason} (status {e.status})",
                "dataset": dataset,
                "base_model": chosen_base_model,
            },
        )
        raise

    # 4. Record in jobs registry
    jobs_put(
        settings.workspace_dir,
        job_id,
        {
            "name": name,
            "state": "pending",
            "dataset": dataset,
            "base_model": chosen_base_model,
            "lora_rank": chosen_lora_rank,
            "max_steps": chosen_max_steps,
            "config_path": str(job_dir / "config.yaml"),
            "output_dir": str(job_dir / "output"),
        },
    )
    log.info("launched job %s (k8s name %s)", job_id, name)
    return job_id, name


# ---------- status polling ----------------------------------------------------------------------

# LF writes one JSON object per line to trainer_log.jsonl in the output dir.
# Train-step lines have a "loss" key; eval-step lines have an "eval_loss" key.
# This is reliable, structured, and decoupled from the pod's lifecycle —
# we read it directly from the shared workspace volume, no kubectl logs needed.


def _job_phase(job: Any) -> tuple[str, Optional[str]]:
    """Return (state, message) from a K8s Job object."""
    status = job.status
    if status is None:
        return ("pending", None)
    if status.succeeded:
        return ("succeeded", None)
    if status.failed:
        msg = None
        if status.conditions:
            for c in status.conditions:
                if c.type == "Failed":
                    msg = c.message or c.reason
                    break
        return ("failed", msg)
    if status.active:
        return ("running", None)
    return ("pending", None)


def _read_trainer_log_jsonl(output_dir: Path) -> list[dict]:
    """Read LF's trainer_log.jsonl, returning a list of dicts (one per line).

    Returns an empty list if the file doesn't exist yet (training too early to
    have logged) or can't be read. Lines that don't parse as JSON are skipped.
    """
    path = output_dir / "trainer_log.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    return out


def _last_train_loss_and_step(log_entries: list[dict]) -> tuple[Optional[float], Optional[int]]:
    """Find the most recent training-step entry (one with a 'loss' key).

    LF interleaves train and eval entries in trainer_log.jsonl. We discriminate
    by which keys are present — train entries have 'loss' and 'lr'; eval entries
    have 'eval_loss' and no 'lr'. Step numbers come from 'current_steps'.
    """
    last_loss: Optional[float] = None
    last_step: Optional[int] = None
    for entry in reversed(log_entries):
        if "loss" in entry and "eval_loss" not in entry:
            try:
                last_loss = float(entry["loss"])
            except (ValueError, TypeError):
                continue
            try:
                last_step = int(entry.get("current_steps", 0)) or None
            except (ValueError, TypeError):
                pass
            return last_loss, last_step
    return None, None


def get_job_status(settings: Settings, job_id: str) -> JobStatusResponse:
    _ensure_loaded()
    namespace = settings.job_template.namespace

    batch = client.BatchV1Api()

    # Local registry first — if we have no record, the job doesn't exist
    registry_entry = jobs_get(settings.workspace_dir, job_id)
    if not registry_entry:
        return JobStatusResponse(
            job_id=job_id, state="unknown", message="No record of this job_id."
        )

    # 0.5.0: always read the K8s Job name from the registry entry, not
    # from _job_name(job_id). SFT uses an 'ft-' prefix, classification
    # uses 'cls-' — recomputing with a fixed prefix mis-names classification
    # Jobs and makes K8s return 404, which gets mis-reported as "GC'd".
    name = registry_entry.get("name") or _job_name(job_id)

    try:
        job = batch.read_namespaced_job(name=name, namespace=namespace)
    except ApiException as e:
        if e.status == 404:
            # Job was GC'd by TTL — trust the registry's last-known state.
            return JobStatusResponse(
                job_id=job_id,
                state=registry_entry.get("state", "unknown"),
                last_loss=registry_entry.get("last_loss"),
                last_step=registry_entry.get("last_step"),
                message="Job no longer exists in cluster (likely GC'd).",
            )
        raise

    state, msg = _job_phase(job)

    # Read trainer_log.jsonl directly from the shared workspace volume. This is
    # faster than fetching pod logs via the K8s API, doesn't require the pod to
    # still exist, and gives structured data we can parse reliably.
    last_loss: Optional[float] = None
    last_step: Optional[int] = None
    output_dir_str = registry_entry.get("output_dir")
    if output_dir_str:
        log_entries = _read_trainer_log_jsonl(Path(output_dir_str))
        last_loss, last_step = _last_train_loss_and_step(log_entries)

    progress_pct: Optional[float] = None
    max_steps = registry_entry.get("max_steps")
    if last_step is not None and max_steps:
        progress_pct = min(100.0, 100.0 * last_step / max_steps)

    # Persist what we learned to the registry
    update = {"state": state}
    if last_loss is not None:
        update["last_loss"] = last_loss
    if last_step is not None:
        update["last_step"] = last_step
    if msg is not None:
        update["message"] = msg
    jobs_put(settings.workspace_dir, job_id, update)

    return JobStatusResponse(
        job_id=job_id,
        state=state,
        progress_pct=progress_pct,
        last_loss=last_loss,
        last_step=last_step,
        message=msg,
    )
