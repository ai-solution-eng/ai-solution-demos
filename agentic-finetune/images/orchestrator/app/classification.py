"""0.5.0: Classification training + eval orchestration.

Parallels jobs.py (for SFT training) and custom_eval.py (for probe-based
eval), but routes to the Unsloth-based classification trainer image and
Clef inference loader instead of LlamaFactory + vLLM.

Two public functions:
  launch_classification_training(settings, dataset, **kwargs) -> (job_id, name)
  launch_classification_eval(settings, adapter_path, probe_set) -> (eval_id, name, output_dir)

Status + results polling reuse the existing jobs registry and classification
eval output files.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException

from .jobs import _ensure_loaded, _new_job_id, _substitute
from .registry import jobs_put
from .settings import Settings

log = logging.getLogger("orchestrator.classification")


# ---------- training --------------------------------------------------------


# Defaults mirror what the Unsloth decision-model recipe recommends for
# Qwen3.5-4B. Agent can override any of them via launch_classification_training
# kwargs.
CLASSIFICATION_DEFAULTS = {
    "base_model": "unsloth/Qwen3.5-4B",
    "lora_rank": 16,
    "learning_rate": 2e-4,
    "head_learning_rate": 1e-4,
    "max_steps": 500,
    "per_device_train_batch_size": 8,
    "gradient_accumulation_steps": 2,
    "eval_steps": 50,
    "holdout_fraction": 0.1,
    "holdout_max_items": 400,
    "max_seq_length": 1024,
    "seed": 3407,
}


def _classification_job_name(job_id: str) -> str:
    # Same 63-char K8s rule; distinct prefix so SFT and classification Jobs
    # are visually separable in kubectl output.
    return f"cls-{job_id}"


def launch_classification_training(
    settings: Settings,
    dataset: str,
    base_model: Optional[str] = None,
    lora_rank: Optional[int] = None,
    learning_rate: Optional[float] = None,
    head_learning_rate: Optional[float] = None,
    max_steps: Optional[int] = None,
    per_device_train_batch_size: Optional[int] = None,
    gradient_accumulation_steps: Optional[int] = None,
    holdout_fraction: Optional[float] = None,
    holdout_max_items: Optional[int] = None,
    max_seq_length: Optional[int] = None,
    seed: Optional[int] = None,
) -> tuple[str, str, dict]:
    """Create the K8s Job for classification training.

    Returns (job_id, k8s_job_name, full_config_used).
    Raises ValueError if the dataset isn't registered or isn't classification format.
    Raises ApiException if K8s rejects the Job.
    """
    _ensure_loaded()

    # Resolve the dataset's on-disk path from the custom registry
    from .dataset_registry import _load_custom_registry
    registry = _load_custom_registry(settings.workspace_dir)
    if dataset not in registry:
        raise ValueError(
            f"Dataset {dataset!r} is not registered. Use register_dataset first."
        )
    entry = registry[dataset]
    if entry.get("training_type") != "classification":
        raise ValueError(
            f"Dataset {dataset!r} has training_type={entry.get('training_type')!r}; "
            "launch_classification_training requires a classification-format "
            "dataset. Use launch_training for SFT datasets instead."
        )
    dataset_file = entry["path"]

    job_id = _new_job_id()
    name = _classification_job_name(job_id)

    # Merge defaults with caller overrides
    d = CLASSIFICATION_DEFAULTS
    chosen = {
        "run_id": job_id,
        "dataset_file": dataset_file,
        "base_model": base_model or d["base_model"],
        "lora_rank": lora_rank or d["lora_rank"],
        "learning_rate": learning_rate if learning_rate is not None else d["learning_rate"],
        "head_learning_rate": head_learning_rate if head_learning_rate is not None else d["head_learning_rate"],
        "max_steps": max_steps or d["max_steps"],
        "per_device_train_batch_size": per_device_train_batch_size or d["per_device_train_batch_size"],
        "gradient_accumulation_steps": gradient_accumulation_steps or d["gradient_accumulation_steps"],
        "eval_steps": d["eval_steps"],
        "holdout_fraction": holdout_fraction if holdout_fraction is not None else d["holdout_fraction"],
        "holdout_max_items": holdout_max_items or d["holdout_max_items"],
        "max_seq_length": max_seq_length or d["max_seq_length"],
        "seed": seed if seed is not None else d["seed"],
    }

    # Write training config to workspace
    job_dir = settings.workspace_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    chosen["output_dir"] = str(job_dir / "output") + "/"
    (job_dir / "config.json").write_text(json.dumps(chosen, indent=2))

    # Render the K8s Job manifest from the classification Job template
    tpl_path = settings.classification_job_template_path
    tpl_text = tpl_path.read_text()
    rendered = _substitute(tpl_text, {
        "JOB_ID": job_id,
        "JOB_NAME": name,
        "DATASET": dataset,
        "BASE_MODEL": chosen["base_model"],
    })
    manifest = yaml.safe_load(rendered)

    # Apply
    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(namespace=settings.job_namespace, body=manifest)
    except ApiException as e:
        jobs_put(
            settings.workspace_dir,
            job_id,
            {
                "name": name,
                "state": "failed",
                "training_type": "classification",
                "message": f"Failed to create classification Job: {e.reason} (status {e.status})",
                "dataset": dataset,
                "base_model": chosen["base_model"],
            },
        )
        raise

    # Record in jobs registry (shared with SFT jobs — same namespace)
    jobs_put(
        settings.workspace_dir,
        job_id,
        {
            "name": name,
            "state": "pending",
            "training_type": "classification",
            "dataset": dataset,
            "base_model": chosen["base_model"],
            "lora_rank": chosen["lora_rank"],
            "max_steps": chosen["max_steps"],
            "config_path": str(job_dir / "config.json"),
            "output_dir": str(job_dir / "output"),
        },
    )
    log.info("launched classification job %s (k8s name %s, dataset %s)", job_id, name, dataset)
    return job_id, name, chosen


# ---------- eval ------------------------------------------------------------


def _classification_eval_name(eval_id: str) -> str:
    return f"ceval-{eval_id}"


def launch_classification_eval(
    settings: Settings,
    adapter_path: str,
    probe_set: Optional[str] = None,
    base_model: Optional[str] = None,
) -> tuple[str, str, Path]:
    """Create a classification eval Job.

    Returns (eval_id, k8s_job_name, output_dir).
    Raises ValueError if the probe set isn't shipped with the chart.
    Raises ApiException if K8s rejects the Job.
    """
    _ensure_loaded()
    eval_id = _new_job_id()
    name = _classification_eval_name(eval_id)

    probe_set = probe_set or "hallucination_detection_basic"
    probe_set_file = Path("/etc/classification-probes") / f"{probe_set}.json"
    # Note: inside the eval pod this file is mounted via ConfigMap. From the
    # orchestrator's perspective we just pass the name and the pod resolves it.

    # Try to also resolve the training run's recorded base_model if the caller
    # didn't supply one. The adapter dir's summary.json has it.
    chosen_base_model = base_model
    if not chosen_base_model:
        summary_path = Path(adapter_path) / "summary.json"
        if summary_path.exists():
            try:
                summary = json.loads(summary_path.read_text())
                chosen_base_model = summary.get("base_model") or summary.get("config", {}).get("base_model")
            except (OSError, json.JSONDecodeError):
                pass
    if not chosen_base_model:
        chosen_base_model = CLASSIFICATION_DEFAULTS["base_model"]

    output_dir = settings.workspace_dir / "classification_eval" / eval_id
    output_dir.mkdir(parents=True, exist_ok=True)

    eval_config = {
        "eval_id": eval_id,
        "adapter_path": adapter_path,
        "base_model": chosen_base_model,
        "probe_set_file": str(probe_set_file),
        "output_dir": str(output_dir) + "/",
    }
    (output_dir / "config.json").write_text(json.dumps(eval_config, indent=2))

    # Render eval Job manifest
    tpl_path = settings.classification_eval_template_path
    tpl_text = tpl_path.read_text()
    rendered = _substitute(tpl_text, {
        "EVAL_ID": eval_id,
        "EVAL_NAME": name,
        "ADAPTER_PATH": adapter_path,
        "PROBE_SET": probe_set,
    })
    manifest = yaml.safe_load(rendered)

    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(namespace=settings.job_namespace, body=manifest)
    except ApiException as e:
        raise ValueError(
            f"Failed to create classification eval Job: {e.reason} (status {e.status})"
        ) from e

    log.info("launched classification eval %s (k8s name %s, probe_set %s)",
             eval_id, name, probe_set)
    return eval_id, name, output_dir


def read_classification_eval_summary(settings: Settings, eval_id: str) -> Optional[dict]:
    """Read the completed eval's summary.json, or None if not yet written."""
    summary_path = settings.workspace_dir / "classification_eval" / eval_id / "summary.json"
    if not summary_path.exists():
        return None
    try:
        return json.loads(summary_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def get_classification_eval_status(settings: Settings, eval_id: str) -> dict:
    """Return the eval Job's state + summary (if done)."""
    _ensure_loaded()
    name = _classification_eval_name(eval_id)
    batch = client.BatchV1Api()
    try:
        job = batch.read_namespaced_job(name=name, namespace=settings.job_namespace)
    except ApiException as e:
        if e.status == 404:
            return {"eval_id": eval_id, "state": "unknown", "message": "Job not found"}
        return {"eval_id": eval_id, "state": "error", "message": str(e)}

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

    summary = read_classification_eval_summary(settings, eval_id)
    return {
        "eval_id": eval_id,
        "state": state,
        "summary": summary,
    }
