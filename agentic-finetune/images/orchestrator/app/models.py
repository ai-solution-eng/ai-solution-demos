"""Request and response models. These define the orchestrator's public API."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


# ---------- list_datasets ------------------------------------------------------------------------


class DatasetEntry(BaseModel):
    name: str
    n_rows: Optional[int] = None
    format: Optional[str] = None  # "alpaca", "sharegpt", "classification"
    source: Optional[str] = None  # 0.4.0: "built-in" | "custom"
    training_type: Optional[str] = None  # 0.5.0: "sft" | "classification"


class ListDatasetsResponse(BaseModel):
    datasets: list[DatasetEntry]


# ---------- dataset_prep -------------------------------------------------------------------------


class DatasetPrepRequest(BaseModel):
    """Request to prepare train/eval splits for a registered dataset.

    New in 0.4.2:
      - n_samples: subset to first N records (deterministic) before splitting.
                   Useful for experimenting with training-set size — the customer
                   can prep the same registered dataset with N=1000, N=5000, etc.
      - eval_pct: fraction held out for eval (default 0.10 = 10%). Was hardcoded
                  before; now configurable.
      - overwrite: force regeneration even if the sidecar meta says splits are
                   up-to-date. Complements 0.4.2's mtime-based auto-regen: if the
                   source file changed since the last prep, the framework
                   regenerates automatically; overwrite lets the caller force
                   regeneration even when the source hasn't changed (e.g. to
                   change n_samples or eval_pct on the same source).
    """
    name: str
    n_samples: Optional[int] = Field(default=None, ge=1)
    eval_pct: Optional[float] = Field(default=None, gt=0.0, lt=1.0)
    overwrite: Optional[bool] = None


class DatasetPrepResponse(BaseModel):
    ok: bool
    name: str
    n_rows: Optional[int] = None
    format: Optional[str] = None
    # Names of the train/eval datasets that LlamaFactory will see in its
    # dataset_info.json after prepare_split runs. The agent can reference
    # these in subsequent tool calls if needed, though normally launch_training
    # accepts the original dataset name and resolves the split internally.
    train_dataset: Optional[str] = None
    eval_dataset: Optional[str] = None
    train_size: Optional[int] = None
    eval_size: Optional[int] = None
    already_prepared: Optional[bool] = None
    # 0.4.2: reason splits were regenerated (or absent if already_prepared=True).
    # One of: "not_prepared", "source_newer", "overwrite_requested",
    # "params_changed" (eval_pct or n_samples different from sidecar).
    regenerated_reason: Optional[str] = None
    # 0.4.2: echo of the actual subset and split params used (helps the agent
    # confirm to the customer what was done).
    n_samples_used: Optional[int] = None
    eval_pct_used: Optional[float] = None
    error: Optional[str] = None


# ---------- launch_training ----------------------------------------------------------------------


class LaunchTrainingRequest(BaseModel):
    dataset: str
    base_model: Optional[str] = None
    lora_rank: Optional[int] = Field(default=None, ge=1, le=256)
    max_steps: Optional[int] = Field(default=None, ge=1, le=10_000)
    learning_rate: Optional[float] = Field(default=None, gt=0)
    template: Optional[str] = None  # LF template name; inferred from dataset format if omitted
    per_device_train_batch_size: Optional[int] = Field(default=None, ge=1)
    gradient_accumulation_steps: Optional[int] = Field(default=None, ge=1)


class LaunchTrainingResponse(BaseModel):
    job_id: str
    job_name: str
    state: str  # "pending"


# ---------- get_job_status -----------------------------------------------------------------------


class JobStatusResponse(BaseModel):
    job_id: str
    state: str           # pending / running / succeeded / failed / unknown
    progress_pct: Optional[float] = None
    last_loss: Optional[float] = None
    last_step: Optional[int] = None
    message: Optional[str] = None  # surface scheduling problems, etc.


# ---------- run_eval -----------------------------------------------------------------------------


class RunEvalRequest(BaseModel):
    adapter_path: str


class LossPoint(BaseModel):
    """One point on a loss curve. Used by RunEvalResponse for both train and eval."""
    step: int
    loss: float
    epoch: Optional[float] = None


class RunEvalResponse(BaseModel):
    ok: bool
    adapter_path: str
    # Primary metric: perplexity = exp(eval_loss). Lower means the model fits
    # the held-out split better. Does NOT measure instruction-following quality.
    perplexity: Optional[float] = None
    # Raw eval/train loss summary. eval_loss is the final value at the last
    # eval step; train_loss is the average over the training run.
    final_eval_loss: Optional[float] = None
    final_train_loss: Optional[float] = None
    num_eval_items: Optional[int] = None
    total_flos: Optional[float] = None
    # Per-step curves for plotting. Read from trainer_log.jsonl. Eval entries
    # appear at every eval_steps boundary; train entries at every logging_steps.
    train_loss_curve: list[LossPoint] = []
    eval_loss_curve: list[LossPoint] = []
    # Paths to LF-generated artifacts on the shared workspace volume. The K8s
    # MCP (or any other tool with workspace read access) can fetch these.
    # Keys: "training_loss.png", "training_eval_loss.png", "all_results.json",
    # "trainer_log.jsonl", "adapter_model.safetensors", "adapter_config.json".
    artifacts: dict = {}
    error: Optional[str] = None


# ---------- register_model -----------------------------------------------------------------------


class RegisterModelRequest(BaseModel):
    adapter_path: str
    alias: str


class RegisterModelResponse(BaseModel):
    alias: str
    path: str


# ---------- resolve_model_alias + list_registered_models (0.3.1) ---------------------------------


class ResolveModelAliasRequest(BaseModel):
    alias: str


class ResolveModelAliasResponse(BaseModel):
    """Returned by resolve_model_alias — the tool that gives the agent
    a way to go from a friendly alias to a filesystem path.

    Without this, every tool that needs an adapter_path has to prompt the
    user for the full /workspace/jobs/<id>/output/ string. With this, the
    agent takes a user-supplied alias and calls this first, then feeds
    the result into other tools.
    """
    ok: bool
    alias: str
    adapter_path: Optional[str] = None
    registered_at: Optional[str] = None
    error: Optional[str] = None


class ModelEntry(BaseModel):
    """One row of list_registered_models."""
    alias: str
    adapter_path: str
    registered_at: str


class ListRegisteredModelsResponse(BaseModel):
    """Returned by list_registered_models. Currently returns all entries —
    if the registry ever grows beyond a few dozen, we add pagination."""
    ok: bool
    n_models: int
    models: list[ModelEntry] = []
    error: Optional[str] = None


# ---------- export_merged_model_to_s3 (0.3.1) ----------------------------------------------------


class MergeExportRequest(BaseModel):
    """Launch a merged-model export Job."""
    adapter_path: str
    s3_key_prefix: str
    # Optional override for the base model. If omitted, we read
    # adapter_config.json's base_model_name_or_path.
    base_model: Optional[str] = None


class MergeExportLaunchResponse(BaseModel):
    """Returned from POST /merged/export/launch — async operation.

    Merge + upload takes 2-5 minutes for a 3B model, so this returns
    immediately with a merge_id. Poll GET /merged/export/status/{merge_id}
    for progress; when state=succeeded, the response includes the final
    s3_uri and file counts.
    """
    ok: bool
    merge_id: str
    job_name: str
    adapter_path: str
    base_model: str
    s3_key_prefix: str
    output_dir: str
    error: Optional[str] = None


class MergeExportStatusResponse(BaseModel):
    """Returned from GET /merged/export/status/{merge_id}.

    State transitions: pending → running → succeeded | failed.
    When state=succeeded, s3_uri and the final counts populate.
    """
    ok: bool
    merge_id: str
    state: str  # pending | running | succeeded | failed | unknown
    message: Optional[str] = None
    # Populated only on success:
    s3_uri: Optional[str] = None
    bucket: Optional[str] = None
    key_prefix: Optional[str] = None
    n_files: Optional[int] = None
    total_bytes: Optional[int] = None
    merge_seconds: Optional[float] = None
    upload_seconds: Optional[float] = None


# ---------- run_batch_inference (0.3.2) ----------------------------------------------------------


class BatchInferenceRequest(BaseModel):
    """Launch a batch inference Job.

    source is a discriminated union — see batch_inference._parse_source.
    Exactly one of:
      {"adapter_path": "/workspace/jobs/.../output"}
      {"endpoint_url": "https://...", "model": "...", "verify_tls": false}
    """
    prompts: list[str]
    source: dict
    max_new_tokens: Optional[int] = 512
    temperature: Optional[float] = 0.0
    concurrency: Optional[int] = 4


class BatchInferenceLaunchResponse(BaseModel):
    """Returned from POST /batch/launch — async operation."""
    ok: bool
    run_id: str
    job_name: str
    source_type: str  # "adapter" | "endpoint"
    n_prompts: int
    output_dir: str
    error: Optional[str] = None


class BatchInferenceStatusResponse(BaseModel):
    """Returned from GET /batch/status/{run_id}."""
    ok: bool
    run_id: str
    state: str  # pending | running | succeeded | failed | unknown
    message: Optional[str] = None
    n_completed: Optional[int] = None
    n_total: Optional[int] = None


class BatchInferenceOutput(BaseModel):
    """One line of outputs.jsonl — one prompt's result."""
    id: str
    prompt: str
    response: str
    reasoning: Optional[str] = None
    finish_reason: str
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


class BatchInferenceResultsResponse(BaseModel):
    """Returned from GET /batch/results/{run_id}."""
    ok: bool
    run_id: str
    source_type: Optional[str] = None
    n_prompts: Optional[int] = None
    n_ok: Optional[int] = None
    n_truncated: Optional[int] = None
    outputs: list[BatchInferenceOutput] = []
    elapsed_seconds: Optional[float] = None
    artifacts: dict = {}
    error: Optional[str] = None


# ---------- export_adapter_to_s3 (0.3.0) ---------------------------------------------------------


class ExportAdapterRequest(BaseModel):
    """Request to sync a trained adapter directory to an S3-compatible bucket."""
    adapter_path: str
    s3_key_prefix: str
    timeout_seconds: Optional[int] = 90


class ExportAdapterResponse(BaseModel):
    """Result of a completed sync.

    s3_uri is the canonical location a downstream serving stack should
    reference (e.g. MLIS's 'URL' field when configuring a packaged model).
    """
    ok: bool
    s3_uri: str
    bucket: str
    key_prefix: str
    n_files: int
    total_bytes: int
    endpoint: str
    error: Optional[str] = None


# ---------- run_custom_eval (0.2.3) --------------------------------------------------------------


class RunCustomEvalRequest(BaseModel):
    adapter_path: str
    probe_set: str
    max_new_tokens: Optional[int] = 128


class RunCustomEvalLaunchResponse(BaseModel):
    """Returned from POST /eval/custom/launch — an async operation.

    The Job runs in the background. Poll GET /eval/custom/status/{eval_id}
    for progress; when state=succeeded, call GET /eval/custom/{eval_id} to
    retrieve full results.
    """
    ok: bool
    eval_id: str
    job_name: str
    output_dir: str
    probe_set: str
    n_probes: int
    error: Optional[str] = None


class CustomEvalStatusResponse(BaseModel):
    """Returned from GET /eval/custom/status/{eval_id}."""
    ok: bool
    eval_id: str
    state: str  # "pending" | "running" | "succeeded" | "failed" | "unknown"
    message: Optional[str] = None


class ProbeResult(BaseModel):
    """One line of results.jsonl — one probe's outcome."""
    id: str
    prompt: str
    expected: Any = None
    actual: str
    passed: bool
    score_reason: str


class RunCustomEvalResponse(BaseModel):
    ok: bool
    adapter_path: str
    probe_set: str
    n_probes: Optional[int] = None
    n_passed: Optional[int] = None
    pass_rate: Optional[float] = None
    per_probe: list[ProbeResult] = []
    artifacts: dict = {}
    error: Optional[str] = None


# ---------- generic ------------------------------------------------------------------------------


# ---------- register_dataset / deregister_dataset (0.4.0) ---------------------------------------


class RegisterDatasetRequest(BaseModel):
    """Register a customer-supplied dataset.

    Sources — exactly one required:
      content:    inline JSON string, ≤10MB (Pattern A, 0.4.0)
      source_uri: MinIO reference, ≤100MB (Pattern B, 0.4.1)
                  Accepts s3://<bucket>/<key> or bare <key>
                  (bucket defaults to the framework's configured bucket)
    """
    name: str
    content: Optional[str] = None
    source_uri: Optional[str] = None


class RegisterDatasetResponse(BaseModel):
    """Returned from POST /datasets/register.

    format is one of "alpaca", "sharegpt", "classification" (0.5.0),
    auto-detected from the first record's keys. source is always "custom"
    for registered datasets (versus "built-in" for LlamaFactory's bundled
    datasets). source_type is "inline" | "s3" indicating which upload path
    was used. transform_applied (0.4.2) is set to a short description if
    the framework auto-transformed the data before writing; None otherwise.
    training_type (0.5.0) is "sft" | "classification"; tells the agent
    whether to use launch_training or launch_classification_training.
    classification_metadata (0.5.0) is populated for classification-format
    datasets with question_names, question_types, class_names, num_classes.
    """
    ok: bool
    name: str
    format: str
    n_examples: int
    source: str = "custom"
    path: str
    bytes: int
    registered_at: str
    source_type: Optional[str] = None  # 0.4.1: "inline" | "s3"
    transform_applied: Optional[str] = None  # 0.4.2: short description or None
    training_type: Optional[str] = None  # 0.5.0: "sft" | "classification"
    classification_metadata: Optional[dict] = None  # 0.5.0: question/class info


class DeregisterDatasetRequest(BaseModel):
    """Remove a custom dataset. Refuses to touch built-ins."""
    name: str


class DeregisterDatasetResponse(BaseModel):
    ok: bool
    name: str
    file_removed: bool
    path: str


# ---------- launch_classification_training (0.5.0) -----------------------------------------------


class LaunchClassificationTrainingRequest(BaseModel):
    """Launch a Jev-style classification training Job.

    Runs Unsloth's FastDecisionModel + DecisionTrainer against a registered
    classification-format dataset. Trains a LoRA adapter plus a Clef
    decision head, calibrates the head's temperature on a holdout split,
    and produces an evaluation summary — all in one Job.
    """
    dataset: str
    base_model: Optional[str] = Field(
        default=None,
        description=(
            "HuggingFace model id. Defaults to 'unsloth/Qwen3.5-4B' "
            "(prequantized 4-bit — fastest). Pass 'Qwen/Qwen3.5-4B-Instruct' "
            "for the full-precision variant."
        ),
    )
    lora_rank: Optional[int] = Field(default=None, ge=1, le=256)
    learning_rate: Optional[float] = Field(default=None, gt=0.0)
    head_learning_rate: Optional[float] = Field(default=None, gt=0.0)
    max_steps: Optional[int] = Field(default=None, ge=1, le=10000)
    per_device_train_batch_size: Optional[int] = Field(default=None, ge=1)
    gradient_accumulation_steps: Optional[int] = Field(default=None, ge=1)
    holdout_fraction: Optional[float] = Field(default=None, gt=0.0, lt=1.0)
    holdout_max_items: Optional[int] = Field(default=None, ge=10, le=2000)
    max_seq_length: Optional[int] = Field(default=None, ge=128, le=8192)
    seed: Optional[int] = None


class LaunchClassificationTrainingResponse(BaseModel):
    ok: bool
    job_id: str
    job_name: str
    state: str
    training_type: str = "classification"
    config: Optional[dict] = None


# ---------- evaluate_classification_model (0.5.0) ------------------------------------------------


class EvaluateClassificationModelRequest(BaseModel):
    """Evaluate a trained classification adapter against a probe set.

    Launches a short-lived eval Job on GPU, polls to completion, returns the
    scored results. Probe set is a named bundle of (input, expected_label)
    rows that ships with the chart under `/etc/classification-probes/`.
    """
    adapter_path: str
    probe_set: Optional[str] = Field(
        default=None,
        description=(
            "Name of a built-in probe set. Defaults to "
            "'hallucination_detection_basic' (20 held-out RAGTruth examples)."
        ),
    )
    base_model: Optional[str] = Field(
        default=None,
        description="Base model to evaluate the adapter against. Defaults to the one recorded in the adapter's training config.",
    )


class EvaluateClassificationModelResponse(BaseModel):
    ok: bool
    eval_id: str
    probe_set: str
    accuracy: Optional[float] = None
    n_probes: Optional[int] = None
    per_class: Optional[dict] = None
    mean_latency_ms: Optional[float] = None
    p50_latency_ms: Optional[float] = None
    p99_latency_ms: Optional[float] = None
    ece: Optional[float] = None
    # If the eval timed out (long-running), the agent gets the eval_id back
    # and polls get_custom_eval_status to retrieve results.
    completed: bool = False
    error: Optional[str] = None


# ---------- 0.6.0: classification export -------------------------------------------------------


class ExportClassificationAdapterRequest(BaseModel):
    adapter_path: str
    s3_key_prefix: str


class ExportClassificationAdapterResponse(BaseModel):
    ok: bool
    adapter_path: str
    s3_bucket: str
    s3_key: str
    s3_uri: str
    size_bytes: int
    n_files: int


class LaunchClassificationMergeExportRequest(BaseModel):
    adapter_path: str
    s3_key_prefix: str
    base_model: Optional[str] = None


class LaunchClassificationMergeExportResponse(BaseModel):
    ok: bool
    merge_id: str
    job_name: str
    adapter_path: str
    base_model: str
    s3_key_prefix: str
    output_dir: str


class ClassificationMergeExportStatusResponse(BaseModel):
    ok: bool
    merge_id: str
    state: str          # pending | running | succeeded | failed | unknown
    s3_uri: Optional[str] = None
    summary: Optional[dict] = None
    message: Optional[str] = None


# ---------- 0.6.0: latency bench ---------------------------------------------------------------


class RunLatencyBenchRequest(BaseModel):
    """Request to bench a classifier vs an LLM-as-judge on identical probes.

    Hits both endpoints via /v1/chat/completions so the comparison is
    wire-format fair. Default concurrency=1 for single-request latency
    measurement; raise it to compare throughput at saturation.
    """
    probe_set: str = Field(
        description=(
            "Name of a probe set — same shape as the eval probe set. "
            "e.g. 'hallucination_detection_basic'."
        ),
    )
    classifier_url: str = Field(
        description=(
            "OpenAI-compat URL of the classifier endpoint. "
            "e.g. 'https://classifier-xyz.mlis.example.com/v1/chat/completions'."
        ),
    )
    classifier_model: str = Field(
        default="classifier",
        description="model= value sent in the request body to the classifier (purely cosmetic for the classifier server).",
    )
    judge_llm_url: str = Field(
        description="OpenAI-compat URL of the LLM-as-judge baseline. Typically a Qwen/Llama endpoint on MLIS.",
    )
    judge_llm_model: str = Field(
        description="model= value sent to the judge (must match the MLIS deployment's model name).",
    )
    judge_token_secret_name: Optional[str] = Field(
        default=None,
        description=(
            "Name of a K8s Secret in the orchestrator's namespace holding a "
            "bearer token for the judge endpoint (key 'token' | 'api-key' | "
            "'bearer'). Omit if the judge endpoint does not require auth."
        ),
    )
    classifier_token_secret_name: Optional[str] = Field(
        default=None,
        description=(
            "Name of a K8s Secret in the orchestrator's namespace holding a "
            "bearer token for the classifier endpoint (key 'token' | 'api-key' "
            "| 'bearer'). Omit if the classifier endpoint does not require "
            "auth. Added 0.6.0-fix3 because MLIS Packaged Models enforce JWT "
            "by default even for in-cluster SVC calls."
        ),
    )
    concurrency: int = Field(default=1, ge=1, le=64)
    warmup: int = Field(default=3, ge=0, le=20)
    timeout_s: float = Field(default=60.0, gt=0.0, le=300.0)


class RunLatencyBenchResponse(BaseModel):
    ok: bool
    probe_set: str
    n_probes: int
    class_names: list[str]
    concurrency: int
    warmup: int
    total_elapsed_seconds: float
    classifier: dict        # {url, model, p50/p99/mean latency, accuracy, n_correct, cost_per_1m, records[]}
    judge_llm: dict         # same shape
    delta: dict             # {p50_classifier_x_faster_than_judge, ...}


# ---------- generic ------------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
