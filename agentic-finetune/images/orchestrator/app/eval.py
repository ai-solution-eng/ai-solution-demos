"""Eval as a thin reader of LlamaFactory's in-training output.

D1 design: training runs with eval_dataset configured and eval_strategy=steps,
so LlamaFactory itself computes eval loss every N steps and writes the results
to disk. run_eval is therefore a metrics reader, not a compute step.

Files we consume from <adapter_path>/:
  - all_results.json     final summary from HF Trainer: train_loss, eval_loss,
                         train_runtime, total_flos, etc. Written at training end.
  - trainer_log.jsonl    one JSON object per line, interleaving train and eval
                         entries. Train entries have 'loss' + 'lr'; eval entries
                         have 'eval_loss'. Both have 'current_steps'.

Perplexity is computed as exp(eval_loss) — standard for causal LM eval. We do
NOT load the model; we trust LF's computed eval_loss against the held-out split
that dataset_prep produced.

EVAL_MODE=stub is preserved for demo recordings where we want a deterministic,
instant response without depending on a real run having completed.
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from typing import Optional

from .models import RunEvalResponse
from .settings import Settings

log = logging.getLogger("orchestrator.eval")


# ---------- public entrypoint -------------------------------------------------------------------


def run_eval(settings: Settings, adapter_path: str) -> RunEvalResponse:
    """Read LF's in-training eval artifacts and return structured metrics.

    Honors EVAL_MODE=stub for demo recordings.
    """
    mode = os.environ.get("EVAL_MODE", "real").lower()
    if mode == "stub":
        log.info("EVAL_MODE=stub — returning synthetic perplexity")
        return _stub_response(adapter_path)
    return _read_eval_artifacts(adapter_path)


# ---------- the actual reader -------------------------------------------------------------------


def _read_eval_artifacts(adapter_path: str) -> RunEvalResponse:
    """Read all_results.json + trainer_log.jsonl from <adapter_path>/."""
    out_dir = Path(adapter_path)
    if not out_dir.exists():
        return _error(adapter_path, f"adapter_path does not exist: {adapter_path}")
    if not out_dir.is_dir():
        return _error(adapter_path, f"adapter_path is not a directory: {adapter_path}")

    # The final summary — written by HF Trainer at the end of training.
    results = _read_json(out_dir / "all_results.json")
    if not results:
        # Fall back to eval_results.json (some LF versions write only this).
        results = _read_json(out_dir / "eval_results.json") or {}

    final_eval_loss = _to_float(results.get("eval_loss"))
    final_train_loss = _to_float(results.get("train_loss"))
    total_flos = _to_float(results.get("total_flos"))

    # Compute perplexity from eval_loss. NLL → perplexity is exp(NLL).
    # Capped at a large finite number for sanity (NaN / inf are real possibilities
    # if the model diverged or the eval set was empty).
    perplexity: Optional[float] = None
    if final_eval_loss is not None and math.isfinite(final_eval_loss):
        try:
            perplexity = math.exp(final_eval_loss)
            if not math.isfinite(perplexity):
                perplexity = None
        except OverflowError:
            perplexity = None

    # Per-step curves — read from trainer_log.jsonl.
    train_curve, eval_curve = _read_curves(out_dir / "trainer_log.jsonl")

    # Eval-set size: we don't have a direct field in all_results.json, but
    # trainer_log.jsonl eval entries don't carry it either. Best effort: look
    # for eval_samples in results, otherwise None.
    num_eval_items = results.get("eval_samples")
    try:
        num_eval_items = int(num_eval_items) if num_eval_items is not None else None
    except (ValueError, TypeError):
        num_eval_items = None

    # Artifact paths — files the K8s MCP (or a human) can fetch later.
    artifacts: dict[str, str] = {}
    for fname in [
        "training_loss.png",
        "training_eval_loss.png",
        "all_results.json",
        "trainer_log.jsonl",
        "adapter_model.safetensors",
        "adapter_config.json",
    ]:
        p = out_dir / fname
        if p.exists():
            artifacts[fname] = str(p)

    if final_eval_loss is None and not train_curve:
        # No eval, no train log — almost certainly the job hasn't completed yet
        # or the adapter dir is from a non-eval run.
        return _error(
            adapter_path,
            "No eval data found. Either training has not completed or eval was "
            "disabled. Expected eval_loss in all_results.json.",
        )

    return RunEvalResponse(
        ok=True,
        adapter_path=adapter_path,
        perplexity=perplexity,
        final_eval_loss=final_eval_loss,
        final_train_loss=final_train_loss,
        num_eval_items=num_eval_items,
        total_flos=total_flos,
        train_loss_curve=train_curve,
        eval_loss_curve=eval_curve,
        artifacts=artifacts,
    )


# ---------- helpers -----------------------------------------------------------------------------


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _read_curves(jsonl_path: Path) -> tuple[list[dict], list[dict]]:
    """Parse trainer_log.jsonl into (train_curve, eval_curve).

    Each entry in the returned curves is {step: int, loss: float, epoch: float}.
    """
    train: list[dict] = []
    evalc: list[dict] = []
    if not jsonl_path.exists():
        return train, evalc
    try:
        for line in jsonl_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            step = _to_int(entry.get("current_steps"))
            epoch = _to_float(entry.get("epoch"))
            if "eval_loss" in entry:
                loss = _to_float(entry["eval_loss"])
                if loss is not None and step is not None:
                    evalc.append({"step": step, "loss": loss, "epoch": epoch})
            elif "loss" in entry:
                loss = _to_float(entry["loss"])
                if loss is not None and step is not None:
                    train.append({"step": step, "loss": loss, "epoch": epoch})
    except OSError:
        pass
    return train, evalc


def _to_float(x) -> Optional[float]:
    if x is None:
        return None
    try:
        return float(x)
    except (ValueError, TypeError):
        return None


def _to_int(x) -> Optional[int]:
    if x is None:
        return None
    try:
        return int(x)
    except (ValueError, TypeError):
        return None


def _error(adapter_path: str, message: str) -> RunEvalResponse:
    return RunEvalResponse(
        ok=False,
        adapter_path=adapter_path,
        error=message,
    )


def _stub_response(adapter_path: str) -> RunEvalResponse:
    """Synthetic response used by EVAL_MODE=stub. Numbers are arbitrary but plausible."""
    return RunEvalResponse(
        ok=True,
        adapter_path=adapter_path,
        perplexity=3.5,
        final_eval_loss=1.2528,
        final_train_loss=1.1,
        num_eval_items=200,
        total_flos=1.64e12,
        train_loss_curve=[
            {"step": 10, "loss": 1.40, "epoch": 0.04},
            {"step": 20, "loss": 1.25, "epoch": 0.08},
            {"step": 30, "loss": 1.15, "epoch": 0.12},
            {"step": 40, "loss": 1.10, "epoch": 0.16},
            {"step": 50, "loss": 1.07, "epoch": 0.20},
        ],
        eval_loss_curve=[
            {"step": 10, "loss": 1.45, "epoch": 0.04},
            {"step": 20, "loss": 1.34, "epoch": 0.08},
            {"step": 30, "loss": 1.28, "epoch": 0.12},
            {"step": 40, "loss": 1.26, "epoch": 0.16},
            {"step": 50, "loss": 1.25, "epoch": 0.20},
        ],
        artifacts={},
    )
