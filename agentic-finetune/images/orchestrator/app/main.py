"""FastAPI entrypoint for the orchestrator.

Exposes 6 REST endpoints (the agent's MCP tools wrap these 1:1) plus /healthz.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException

from . import __version__
from .custom_eval import (
    BUNDLED_PROBE_SETS,
    get_custom_eval_job_state,
    launch_custom_eval,
    read_custom_eval_results,
)
from .dataset_registry import (
    deregister_dataset as _deregister_dataset_impl,
    register_dataset as _register_dataset_impl,
)
from .datasets import dataset_exists, list_datasets, prepare_split
from .eval import run_eval
from .jobs import get_job_status, launch_training
from .batch_inference import (
    get_batch_inference_state,
    launch_batch_inference,
    read_batch_inference_results,
)
from .merge_export import get_merge_export_state, launch_merge_export
from .models import (
    BatchInferenceLaunchResponse,
    BatchInferenceRequest,
    BatchInferenceResultsResponse,
    BatchInferenceStatusResponse,
    CustomEvalStatusResponse,
    DatasetPrepRequest,
    DatasetPrepResponse,
    DeregisterDatasetRequest,
    DeregisterDatasetResponse,
    EvaluateClassificationModelRequest,
    EvaluateClassificationModelResponse,
    ExportAdapterRequest,
    ExportAdapterResponse,
    HealthResponse,
    JobStatusResponse,
    LaunchClassificationTrainingRequest,
    LaunchClassificationTrainingResponse,
    LaunchTrainingRequest,
    LaunchTrainingResponse,
    ListDatasetsResponse,
    ListRegisteredModelsResponse,
    MergeExportLaunchResponse,
    MergeExportRequest,
    MergeExportStatusResponse,
    ModelEntry,
    RegisterDatasetRequest,
    RegisterDatasetResponse,
    RegisterModelRequest,
    RegisterModelResponse,
    ResolveModelAliasRequest,
    ResolveModelAliasResponse,
    RunCustomEvalLaunchResponse,
    RunCustomEvalRequest,
    RunCustomEvalResponse,
    RunEvalRequest,
    RunEvalResponse,
)
from .classification import (
    get_classification_eval_status,
    launch_classification_eval,
    launch_classification_training as _launch_classification_training_impl,
    read_classification_eval_summary,
)
from .registry import models_get_all, models_register
from .s3_export import export_adapter_to_s3
from .settings import Settings, load_settings


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("orchestrator")

app = FastAPI(
    title="agentic-finetune orchestrator",
    version=__version__,
    description="REST surface for the agentic-finetune PCAI framework.",
)

_settings: Settings = load_settings()
log.info("settings loaded: workspace=%s namespace=%s", _settings.workspace_dir, _settings.namespace)


# Root and health
#
# AIE platform probes the framework's external URL (root path) to determine
# tile status. If the root returns 200, the tile shows Ready; otherwise it
# stays Unknown. Return a small landing payload here, separate from /healthz
# which serves K8s probes.


@app.get("/")
def root() -> dict:
    return {
        "service": "agentic-finetune",
        "version": __version__,
        "status": "ok",
        "endpoints": {
            "openapi": "/openapi.json (via mcpo on port 8000)",
            "mcp":     "/mcp (POST, via mcp-server on port 8765)",
            "rest":    "/datasets, /jobs, /eval, /models (this service)",
            "health":  "/healthz",
        },
    }


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


# ---------- 1. list_datasets ---------------------------------------------------------------------


@app.get("/datasets", response_model=ListDatasetsResponse)
def list_datasets_endpoint() -> ListDatasetsResponse:
    datasets = list_datasets(_settings.workspace_dir)
    return ListDatasetsResponse(datasets=datasets)


# ---------- 2. dataset_prep ----------------------------------------------------------------------


@app.post("/datasets/prep", response_model=DatasetPrepResponse)
def dataset_prep_endpoint(req: DatasetPrepRequest) -> DatasetPrepResponse:
    entry = dataset_exists(_settings.workspace_dir, req.name)
    if entry is None:
        return DatasetPrepResponse(
            ok=False,
            name=req.name,
            error=f"Dataset {req.name!r} is not registered in dataset_info.json.",
        )
    # 0.4.2: forward n_samples, eval_pct, overwrite. Defaults preserve
    # 0.4.1 behavior when none provided.
    kwargs = {}
    if req.eval_pct is not None:
        kwargs["eval_fraction"] = req.eval_pct
    if req.n_samples is not None:
        kwargs["n_samples"] = req.n_samples
    if req.overwrite is not None:
        kwargs["overwrite"] = req.overwrite

    # Partition into train/eval splits so LlamaFactory's in-training eval can
    # use a held-out portion. Idempotent — no-ops if already prepared with the
    # same params AND source file hasn't been modified since (0.4.2 mtime check).
    split = prepare_split(_settings.workspace_dir, req.name, **kwargs)
    if not split["ok"]:
        return DatasetPrepResponse(
            ok=False,
            name=req.name,
            n_rows=entry.n_rows,
            format=entry.format,
            error=f"Train/eval split preparation failed: {split['error']}",
        )
    return DatasetPrepResponse(
        ok=True,
        name=entry.name,
        n_rows=entry.n_rows,
        format=entry.format,
        train_dataset=split["train_dataset_name"],
        eval_dataset=split["eval_dataset_name"],
        train_size=split["train_size"],
        eval_size=split["eval_size"],
        already_prepared=split["already_prepared"],
        regenerated_reason=split.get("regenerated_reason"),
        n_samples_used=split.get("n_samples_used"),
        eval_pct_used=split.get("eval_pct_used"),
    )


# ---------- 3. launch_training -------------------------------------------------------------------


@app.post("/jobs", response_model=LaunchTrainingResponse)
def launch_training_endpoint(req: LaunchTrainingRequest) -> LaunchTrainingResponse:
    # Surface a clean 4xx if the dataset isn't registered, instead of an opaque 500.
    entry = dataset_exists(_settings.workspace_dir, req.dataset)
    if entry is None:
        raise HTTPException(
            status_code=400,
            detail=f"Dataset {req.dataset!r} is not registered. "
                   "Call /datasets first to see what's available.",
        )

    try:
        job_id, name = launch_training(
            settings=_settings,
            dataset=req.dataset,
            base_model=req.base_model,
            lora_rank=req.lora_rank,
            max_steps=req.max_steps,
            learning_rate=req.learning_rate,
            template=req.template,
            per_device_train_batch_size=req.per_device_train_batch_size,
            gradient_accumulation_steps=req.gradient_accumulation_steps,
            dataset_format=entry.format,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("launch_training failed")
        raise HTTPException(status_code=500, detail=f"launch_training: {e!r}") from e

    return LaunchTrainingResponse(job_id=job_id, job_name=name, state="pending")


# ---------- 4. get_job_status --------------------------------------------------------------------


@app.get("/jobs/{job_id}", response_model=JobStatusResponse)
def get_job_status_endpoint(job_id: str) -> JobStatusResponse:
    try:
        return get_job_status(_settings, job_id)
    except Exception as e:  # noqa: BLE001
        log.exception("get_job_status failed for %s", job_id)
        raise HTTPException(status_code=500, detail=f"get_job_status: {e!r}") from e


# ---------- 5. run_eval --------------------------------------------------------------------------


@app.post("/eval", response_model=RunEvalResponse)
def run_eval_endpoint(req: RunEvalRequest) -> RunEvalResponse:
    # Reads LlamaFactory's in-training eval artifacts from the workspace volume.
    # No K8s Job is spawned — eval ran alongside training. Path validation and
    # structured error responses are handled inside run_eval itself.
    try:
        return run_eval(_settings, req.adapter_path)
    except Exception as e:  # noqa: BLE001
        log.exception("run_eval failed")
        raise HTTPException(status_code=500, detail=f"run_eval: {e!r}") from e


# ---------- 6. register_model --------------------------------------------------------------------


@app.post("/models", response_model=RegisterModelResponse)
def register_model_endpoint(req: RegisterModelRequest) -> RegisterModelResponse:
    p = Path(req.adapter_path)
    if not p.exists():
        raise HTTPException(
            status_code=400,
            detail=f"adapter_path {req.adapter_path!r} does not exist on the workspace.",
        )
    entry = models_register(_settings.workspace_dir, req.alias, req.adapter_path)
    return RegisterModelResponse(alias=entry["alias"], path=entry["path"])


# ---------- 7. launch_custom_eval (0.2.3) ---------------------------------------------------------


@app.post("/eval/custom/launch", response_model=RunCustomEvalLaunchResponse)
def launch_custom_eval_endpoint(req: RunCustomEvalRequest) -> RunCustomEvalLaunchResponse:
    """Spawn a K8s Job that evaluates the adapter against a bundled probe set.

    Validation:
      - probe_set must be one of the bundled sets (400)
      - probe file must be seeded on the workspace (400)
      - adapter_path must exist (400)
    Any K8s API failure surfaces as 500.
    """
    try:
        eval_id, job_name, output_dir = launch_custom_eval(
            _settings,
            adapter_path=req.adapter_path,
            probe_set=req.probe_set,
            max_new_tokens=req.max_new_tokens or 128,
        )
    except ValueError as e:
        # ValueError from custom_eval.launch_custom_eval is our
        # validation error (unknown set, missing file, missing adapter).
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        # RuntimeError is K8s create failure.
        log.exception("launch_custom_eval failed")
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        # Anything else — permission errors, template rendering, YAML parse,
        # unexpected K8s client errors — becomes a 500 with the full trace
        # in orchestrator logs and the exception message in the response.
        # Without this catch, unexpected exceptions became opaque bare 500s.
        log.exception("launch_custom_eval unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error in launch_custom_eval: {type(e).__name__}: {e}",
        ) from e

    # We know the probe count matches the file we validated above.
    from .custom_eval import load_probe_set
    probes = load_probe_set(_settings.workspace_dir, req.probe_set) or []

    return RunCustomEvalLaunchResponse(
        ok=True,
        eval_id=eval_id,
        job_name=job_name,
        output_dir=str(output_dir),
        probe_set=req.probe_set,
        n_probes=len(probes),
    )


# ---------- 8. get_custom_eval_status (0.2.3) -----------------------------------------------------


@app.get("/eval/custom/status/{eval_id}", response_model=CustomEvalStatusResponse)
def get_custom_eval_status_endpoint(eval_id: str) -> CustomEvalStatusResponse:
    """Poll K8s for a custom eval Job's current state.

    States: pending | running | succeeded | failed | unknown
    """
    # Reconstruct the Job name from convention. See custom_eval._eval_job_name.
    job_name = f"ceval-{eval_id}"
    try:
        state, message = get_custom_eval_job_state(_settings, job_name)
    except Exception as e:  # noqa: BLE001
        log.exception("get_custom_eval_status failed")
        raise HTTPException(status_code=500, detail=f"status poll failed: {e!r}") from e

    return CustomEvalStatusResponse(
        ok=state != "unknown",
        eval_id=eval_id,
        state=state,
        message=message,
    )


# ---------- 9. read_custom_eval_results (0.2.3) ---------------------------------------------------


@app.post("/eval/custom/read", response_model=RunCustomEvalResponse)
def read_custom_eval_results_endpoint(req: RunCustomEvalRequest) -> RunCustomEvalResponse:
    """Read results.jsonl + summary.json for a completed eval.

    The output directory is deterministic from (adapter_path, probe_set), so
    the agent doesn't need to track eval_id past the polling stage.
    Returns ok=false with an error message if results haven't been written
    yet (which usually means the Job hasn't succeeded — check status first).
    """
    if req.probe_set not in BUNDLED_PROBE_SETS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown probe_set {req.probe_set!r}. Bundled sets: "
                f"{sorted(BUNDLED_PROBE_SETS)}"
            ),
        )
    adapter = Path(req.adapter_path)
    if not adapter.exists():
        raise HTTPException(
            status_code=400,
            detail=f"adapter_path {req.adapter_path!r} does not exist on the workspace.",
        )

    # Same path derivation as launch_custom_eval so read and launch stay
    # in sync. See _derive_training_id docstring for the rationale.
    from .custom_eval import _derive_training_id
    training_id = _derive_training_id(adapter, _settings.workspace_dir)
    output_dir = _settings.workspace_dir / "custom_eval" / training_id / req.probe_set
    return read_custom_eval_results(
        output_dir, req.adapter_path, req.probe_set,
    )


# ---------- 10. export_adapter_to_s3 (0.3.0) ------------------------------------------------------


@app.post("/adapters/export", response_model=ExportAdapterResponse)
def export_adapter_endpoint(req: ExportAdapterRequest) -> ExportAdapterResponse:
    """Sync all files under adapter_path to s3://<bucket>/<s3_key_prefix>/.

    Reads S3 credentials from container env vars injected via the
    `s3.credentialsSecret` Secret referenced in values.yaml.

    Validation:
      - adapter_path must exist and be a directory (400)
      - s3_key_prefix must be non-empty and path-safe (400)
      - S3 credentials env vars must be set (500 with hint)
    Any S3 client failure surfaces as 500 with the specific error text.
    """
    try:
        return export_adapter_to_s3(
            _settings,
            adapter_path=req.adapter_path,
            s3_key_prefix=req.s3_key_prefix,
            timeout_seconds=req.timeout_seconds or 90,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        log.exception("export_adapter_to_s3 failed")
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("export_adapter_to_s3 unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error in export_adapter_to_s3: {type(e).__name__}: {e}",
        ) from e


# ---------- 11. resolve_model_alias (0.3.1) -------------------------------------------------------


@app.post("/models/resolve", response_model=ResolveModelAliasResponse)
def resolve_model_alias_endpoint(req: ResolveModelAliasRequest) -> ResolveModelAliasResponse:
    """Given an alias, return the adapter filesystem path.

    Returns ok=false with an error message if the alias isn't registered —
    NOT a 404. Reason: this tool is often called by an agent that's about
    to try multiple aliases in sequence; an HTTP error would abort the
    conversation. A structured "not found" gives the agent a chance to
    apologize and ask the user for a different name.
    """
    entries = models_get_all(_settings.workspace_dir)
    entry = entries.get(req.alias)
    if entry is None:
        return ResolveModelAliasResponse(
            ok=False,
            alias=req.alias,
            error=(
                f"No model registered under alias {req.alias!r}. "
                f"Call list_registered_models to see available aliases."
            ),
        )
    return ResolveModelAliasResponse(
        ok=True,
        alias=req.alias,
        adapter_path=entry.get("path"),
        registered_at=entry.get("registered_at"),
    )


# ---------- 12. list_registered_models (0.3.1) ----------------------------------------------------


@app.get("/models", response_model=ListRegisteredModelsResponse)
def list_registered_models_endpoint() -> ListRegisteredModelsResponse:
    """Enumerate every alias currently in the models registry.

    Return shape favors the agent's downstream use — an array of {alias,
    adapter_path, registered_at} rather than the raw dict keyed by alias.
    """
    entries = models_get_all(_settings.workspace_dir)
    rows: list[ModelEntry] = []
    for alias, entry in sorted(entries.items()):
        rows.append(ModelEntry(
            alias=alias,
            adapter_path=entry.get("path", ""),
            registered_at=entry.get("registered_at", ""),
        ))
    return ListRegisteredModelsResponse(
        ok=True,
        n_models=len(rows),
        models=rows,
    )


# ---------- 13. export_merged_model_to_s3 launch (0.3.1) ------------------------------------------


@app.post("/merged/export/launch", response_model=MergeExportLaunchResponse)
def merge_export_launch_endpoint(req: MergeExportRequest) -> MergeExportLaunchResponse:
    """Spawn a K8s Job that merges an adapter and uploads the merged model to S3.

    Async — returns merge_id immediately. Poll /merged/export/status/{merge_id}
    for progress. Total operation is 2-5 minutes for a 3B model.
    """
    try:
        return launch_merge_export(
            _settings,
            adapter_path=req.adapter_path,
            s3_key_prefix=req.s3_key_prefix,
            base_model=req.base_model,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        log.exception("launch_merge_export failed")
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("launch_merge_export unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error: {type(e).__name__}: {e}",
        ) from e


# ---------- 14. export_merged_model_to_s3 status (0.3.1) ------------------------------------------


@app.get("/merged/export/status/{merge_id}", response_model=MergeExportStatusResponse)
def merge_export_status_endpoint(merge_id: str) -> MergeExportStatusResponse:
    """Poll for merge Job status. When state=succeeded, response includes
    s3_uri and file counts read from summary.json."""
    try:
        return get_merge_export_state(_settings, merge_id)
    except Exception as e:  # noqa: BLE001
        log.exception("get_merge_export_state failed")
        raise HTTPException(status_code=500, detail=f"status poll failed: {e!r}") from e


# ---------- 15. run_batch_inference launch (0.3.2) ------------------------------------------------


@app.post("/batch/launch", response_model=BatchInferenceLaunchResponse)
def batch_inference_launch_endpoint(req: BatchInferenceRequest) -> BatchInferenceLaunchResponse:
    """Spawn a K8s Job that runs batch inference against a list of prompts.

    Sourced from either an adapter on the workspace (local batched decoding)
    or an OpenAI-compatible HTTP endpoint. Discriminated by the shape of
    req.source — see batch_inference._parse_source docstring for details.
    """
    try:
        return launch_batch_inference(
            _settings,
            prompts=req.prompts,
            source=req.source,
            max_new_tokens=req.max_new_tokens or 512,
            temperature=req.temperature if req.temperature is not None else 0.0,
            concurrency=req.concurrency or 4,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        log.exception("launch_batch_inference failed")
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("launch_batch_inference unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error: {type(e).__name__}: {e}",
        ) from e


# ---------- 16. get_batch_inference_status (0.3.2) ------------------------------------------------


@app.get("/batch/status/{run_id}", response_model=BatchInferenceStatusResponse)
def batch_inference_status_endpoint(run_id: str) -> BatchInferenceStatusResponse:
    """Poll batch inference Job status. Reads summary.json for progress."""
    try:
        return get_batch_inference_state(_settings, run_id)
    except Exception as e:  # noqa: BLE001
        log.exception("get_batch_inference_state failed")
        raise HTTPException(status_code=500, detail=f"status poll failed: {e!r}") from e


# ---------- 17. read_batch_inference_results (0.3.2) ----------------------------------------------


@app.get("/batch/results/{run_id}", response_model=BatchInferenceResultsResponse)
def batch_inference_results_endpoint(run_id: str) -> BatchInferenceResultsResponse:
    """Read outputs.jsonl and summary.json for a completed batch inference run."""
    try:
        return read_batch_inference_results(_settings, run_id)
    except Exception as e:  # noqa: BLE001
        log.exception("read_batch_inference_results failed")
        raise HTTPException(status_code=500, detail=f"results read failed: {e!r}") from e


# ---------- 18. register_dataset (0.4.0) ----------------------------------------------------------


@app.post("/datasets/register", response_model=RegisterDatasetResponse)
def register_dataset_endpoint(req: RegisterDatasetRequest) -> RegisterDatasetResponse:
    """Register a customer-supplied dataset for training.

    Accepts either inline JSON content (Pattern A, up to 10MB) or an S3
    URI pointing at a file in MinIO (Pattern B, up to 100MB). Exactly
    one of `content` and `source_uri` is required. Parses, validates
    the format is Alpaca or ShareGPT, writes to
    /workspace/data/custom/<name>.json, and appends to LlamaFactory's
    dataset_info.json so subsequent training calls can reference it by name.
    """
    try:
        result = _register_dataset_impl(
            workspace_dir=_settings.workspace_dir,
            name=req.name,
            content=req.content,
            source_uri=req.source_uri,
        )
        return RegisterDatasetResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OSError as e:
        log.exception("register_dataset write failed")
        raise HTTPException(
            status_code=500, detail=f"Failed to write dataset: {e}",
        ) from e
    except Exception as e:  # noqa: BLE001
        log.exception("register_dataset unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error: {type(e).__name__}: {e}",
        ) from e


# ---------- 19. deregister_dataset (0.4.0) --------------------------------------------------------


@app.post("/datasets/deregister", response_model=DeregisterDatasetResponse)
def deregister_dataset_endpoint(req: DeregisterDatasetRequest) -> DeregisterDatasetResponse:
    """Remove a custom dataset. Refuses to touch built-ins."""
    try:
        result = _deregister_dataset_impl(
            workspace_dir=_settings.workspace_dir,
            name=req.name,
        )
        return DeregisterDatasetResponse(**result)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OSError as e:
        log.exception("deregister_dataset failed")
        raise HTTPException(
            status_code=500, detail=f"Failed to remove dataset: {e}",
        ) from e
    except Exception as e:  # noqa: BLE001
        log.exception("deregister_dataset unexpected error")
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected error: {type(e).__name__}: {e}",
        ) from e


# ---------- 20. launch_classification_training (0.5.0) --------------------------------------------


@app.post("/classification/launch", response_model=LaunchClassificationTrainingResponse)
def launch_classification_training_endpoint(
    req: LaunchClassificationTrainingRequest,
) -> LaunchClassificationTrainingResponse:
    """Launch a Jev-style classification training Job.

    Runs Unsloth FastDecisionModel + DecisionTrainer; outputs a LoRA adapter,
    a Clef decision head, a calibration result, and eval metrics in one Job.
    Poll the returned job_id via GET /jobs/{job_id}.
    """
    try:
        job_id, name, config = _launch_classification_training_impl(
            settings=_settings,
            dataset=req.dataset,
            base_model=req.base_model,
            lora_rank=req.lora_rank,
            learning_rate=req.learning_rate,
            head_learning_rate=req.head_learning_rate,
            max_steps=req.max_steps,
            per_device_train_batch_size=req.per_device_train_batch_size,
            gradient_accumulation_steps=req.gradient_accumulation_steps,
            holdout_fraction=req.holdout_fraction,
            holdout_max_items=req.holdout_max_items,
            max_seq_length=req.max_seq_length,
            seed=req.seed,
        )
        return LaunchClassificationTrainingResponse(
            ok=True, job_id=job_id, job_name=name, state="pending",
            training_type="classification", config=config,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("launch_classification_training failed")
        raise HTTPException(
            status_code=500,
            detail=f"Classification training launch failed: {type(e).__name__}: {e}",
        ) from e


# ---------- 21. evaluate_classification_model (0.5.0) ---------------------------------------------


import time as _time


@app.post("/classification/evaluate/launch", response_model=EvaluateClassificationModelResponse)
def evaluate_classification_model_endpoint(
    req: EvaluateClassificationModelRequest,
) -> EvaluateClassificationModelResponse:
    """Launch a classification eval Job AND short-poll for results.

    For small probe sets (default 20 probes) the eval completes in ~30-45
    seconds on H200 — fast enough to wait for inline. If it takes longer
    than 90 seconds we return the eval_id with completed=false so the agent
    can poll via GET /classification/evaluate/status/{eval_id}.
    """
    try:
        eval_id, name, output_dir = launch_classification_eval(
            settings=_settings,
            adapter_path=req.adapter_path,
            probe_set=req.probe_set,
            base_model=req.base_model,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("launch_classification_eval failed")
        raise HTTPException(
            status_code=500,
            detail=f"Classification eval launch failed: {type(e).__name__}: {e}",
        ) from e

    # Short poll for inline completion.
    #
    # 0.5.1: dropped the deadline from 90s to 50s so we return within
    # mcpo's default 60s tool-call timeout. Eval runs typically take
    # 60-120s (model load + 20 probes); the first call almost always
    # times out this short-poll. The agent then polls
    # get_classification_eval_status(eval_id) to pull results when done.
    SHORT_POLL_SECONDS = 50.0
    deadline = _time.time() + SHORT_POLL_SECONDS
    while _time.time() < deadline:
        summary = read_classification_eval_summary(_settings, eval_id)
        if summary is not None:
            return EvaluateClassificationModelResponse(
                ok=True,
                eval_id=eval_id,
                probe_set=summary.get("probe_set", req.probe_set or "hallucination_detection_basic"),
                accuracy=summary.get("accuracy"),
                n_probes=summary.get("n_probes"),
                per_class=summary.get("per_class"),
                mean_latency_ms=summary.get("mean_latency_ms"),
                p50_latency_ms=summary.get("p50_latency_ms"),
                p99_latency_ms=summary.get("p99_latency_ms"),
                ece=summary.get("ece"),
                completed=True,
            )
        _time.sleep(2.0)

    # Not done in time — return eval_id for later polling.
    log.info("classification eval %s still running after %.0fs; agent should "
             "poll get_classification_eval_status", eval_id, SHORT_POLL_SECONDS)
    return EvaluateClassificationModelResponse(
        ok=True,
        eval_id=eval_id,
        probe_set=req.probe_set or "hallucination_detection_basic",
        completed=False,
    )


@app.get("/classification/evaluate/status/{eval_id}", response_model=EvaluateClassificationModelResponse)
def get_classification_eval_status_endpoint(eval_id: str) -> EvaluateClassificationModelResponse:
    """Poll a classification eval. Returns completed=true + metrics when done."""
    try:
        status = get_classification_eval_status(_settings, eval_id)
    except Exception as e:  # noqa: BLE001
        log.exception("get_classification_eval_status failed")
        raise HTTPException(
            status_code=500,
            detail=f"Status read failed: {type(e).__name__}: {e}",
        ) from e

    summary = status.get("summary") or {}
    return EvaluateClassificationModelResponse(
        ok=status["state"] in ("succeeded", "running", "pending"),
        eval_id=eval_id,
        probe_set=summary.get("probe_set", ""),
        accuracy=summary.get("accuracy"),
        n_probes=summary.get("n_probes"),
        per_class=summary.get("per_class"),
        mean_latency_ms=summary.get("mean_latency_ms"),
        p50_latency_ms=summary.get("p50_latency_ms"),
        p99_latency_ms=summary.get("p99_latency_ms"),
        ece=summary.get("ece"),
        completed=(status["state"] == "succeeded" and summary.get("completed", False)),
        error=status.get("message") if status["state"] == "failed" else None,
    )


# ---------- 22-24: classification export (0.6.0) -----------------------------------------------

from .export_classification import (
    export_classification_adapter_to_s3 as _export_cls_adapter,
    launch_classification_merge_export as _launch_cls_merge,
    get_classification_merge_export_status as _get_cls_merge_status,
)
from .models import (
    ExportClassificationAdapterRequest,
    ExportClassificationAdapterResponse,
    LaunchClassificationMergeExportRequest,
    LaunchClassificationMergeExportResponse,
    ClassificationMergeExportStatusResponse,
)


@app.post(
    "/classification/export/adapter",
    response_model=ExportClassificationAdapterResponse,
)
def export_classification_adapter_endpoint(
    req: ExportClassificationAdapterRequest,
) -> ExportClassificationAdapterResponse:
    """Sync adapter-only export. ~260 MB tarball → single S3 object."""
    try:
        result = _export_cls_adapter(
            settings=_settings,
            adapter_path=req.adapter_path,
            s3_key_prefix=req.s3_key_prefix,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("export_classification_adapter_to_s3 failed")
        raise HTTPException(
            status_code=500,
            detail=f"Adapter export failed: {type(e).__name__}: {e}",
        ) from e
    return ExportClassificationAdapterResponse(**result)


@app.post(
    "/classification/export/merged/launch",
    response_model=LaunchClassificationMergeExportResponse,
)
def launch_classification_merge_export_endpoint(
    req: LaunchClassificationMergeExportRequest,
) -> LaunchClassificationMergeExportResponse:
    """Async merged export: spawns a K8s Job. ~6 GB merged artifact → S3 prefix."""
    try:
        result = _launch_cls_merge(
            settings=_settings,
            adapter_path=req.adapter_path,
            s3_key_prefix=req.s3_key_prefix,
            base_model=req.base_model,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("launch_classification_merge_export failed")
        raise HTTPException(
            status_code=500,
            detail=f"Classification merge-export launch failed: {type(e).__name__}: {e}",
        ) from e
    return LaunchClassificationMergeExportResponse(**result)


@app.get(
    "/classification/export/merged/status/{merge_id}",
    response_model=ClassificationMergeExportStatusResponse,
)
def get_classification_merge_export_status_endpoint(
    merge_id: str,
) -> ClassificationMergeExportStatusResponse:
    """Poll the merge Job. Returns state + summary.json contents when done."""
    try:
        result = _get_cls_merge_status(_settings, merge_id)
    except Exception as e:  # noqa: BLE001
        log.exception("get_classification_merge_export_status failed")
        raise HTTPException(
            status_code=500,
            detail=f"Status read failed: {type(e).__name__}: {e}",
        ) from e
    return ClassificationMergeExportStatusResponse(**result)


# ---------- 25: latency bench (0.6.0) ----------------------------------------------------------

from .bench import run_latency_bench as _run_latency_bench
from .models import (
    RunLatencyBenchRequest,
    RunLatencyBenchResponse,
)


@app.post("/bench/latency", response_model=RunLatencyBenchResponse)
async def run_latency_bench_endpoint(
    req: RunLatencyBenchRequest,
) -> RunLatencyBenchResponse:
    """0.6.0: Bench classifier vs LLM-as-judge on identical probes.

    Fires the same probe set at two /v1/chat/completions endpoints and
    returns the latency + accuracy comparison. Runs in-process async;
    typical run finishes in 60-90s for a 20-probe set at concurrency=1.
    """
    try:
        result = await _run_latency_bench(
            workspace_dir=_settings.workspace_dir,
            namespace=_settings.job_namespace,
            probe_set=req.probe_set,
            classifier_url=req.classifier_url,
            classifier_model=req.classifier_model,
            judge_llm_url=req.judge_llm_url,
            judge_llm_model=req.judge_llm_model,
            judge_token_secret_name=req.judge_token_secret_name,
            classifier_token_secret_name=req.classifier_token_secret_name,
            concurrency=req.concurrency,
            warmup=req.warmup,
            timeout_s=req.timeout_s,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("run_latency_bench failed")
        raise HTTPException(
            status_code=500,
            detail=f"Bench run failed: {type(e).__name__}: {e}",
        ) from e
    return RunLatencyBenchResponse(**result)
