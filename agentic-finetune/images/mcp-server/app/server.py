"""MCP server: 6 tools, each a thin HTTP wrapper around the orchestrator's REST API.

Transport: SSE (Server-Sent Events) — Open-WebUI's MCP client expects this.

Each tool is decorated with @mcp.tool and has:
  - A clear docstring (the agent uses it to decide when to call the tool).
  - Typed arguments (Pydantic-validated by the MCP SDK).
  - A small JSON-returning body that proxies to the orchestrator.

We also expose a tiny FastAPI /healthz endpoint on the same port for K8s probes,
mounted alongside the MCP SSE handler. This is unusual but practical: it lets
the chart use a normal HTTP readinessProbe instead of a TCP probe.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("mcp-server")


ORCHESTRATOR_URL = os.environ.get("ORCHESTRATOR_URL", "http://localhost:8080").rstrip("/")
MCP_PORT = int(os.environ.get("MCP_PORT", "8765"))

log.info("orchestrator_url=%s mcp_port=%s", ORCHESTRATOR_URL, MCP_PORT)


# A long-lived async HTTP client; the orchestrator is on localhost so no TLS or retries needed.
_http = httpx.AsyncClient(base_url=ORCHESTRATOR_URL, timeout=httpx.Timeout(60.0))


# ---------- the MCP app -------------------------------------------------------------------------


mcp = FastMCP(
    name="agentic-finetune",
    instructions=(
        "This server lets an agent drive a complete fine-tuning loop on PCAI: "
        "discover a dataset, train a LoRA adapter, evaluate it, and register the result. "
        "Typical sequence: list_datasets -> dataset_prep -> launch_training -> "
        "get_job_status (poll until state=succeeded) -> run_eval -> register_model. "
        "\n\n"
        "TWO EVAL TOOLS, TWO QUESTIONS:\n"
        "  run_eval           : perplexity on the training dataset's held-out split. "
        "                       Fast, free, in-training. Answers 'did training converge?'\n"
        "  launch_custom_eval : pass-rate on a task-specific probe set the adapter never "
        "                       saw during training. Spawns a new Job (minutes, not seconds). "
        "                       Answers 'is the model good for the task?' Poll with "
        "                       get_custom_eval_status, read final results with "
        "                       read_custom_eval_results.\n\n"
        "When comparing multiple adapters, use both evals. If the two disagree "
        "(lower perplexity but lower pass-rate, or vice versa), NAME the disagreement "
        "explicitly to the user rather than picking a winner. That contradiction is "
        "informative: perplexity and task-quality measure different things.\n\n"
        "Never claim a model is generally 'better' based on perplexity alone. Say "
        "'fits the held-out distribution better' when reporting perplexity, and "
        "'produces well-formed X more often' when reporting custom eval pass-rate."
    ),
    port=MCP_PORT,
    host="0.0.0.0",
)


async def _proxy_get(path: str) -> dict[str, Any]:
    r = await _http.get(path)
    r.raise_for_status()
    return r.json()


async def _proxy_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    r = await _http.post(path, json=payload)
    r.raise_for_status()
    return r.json()


# ---------- 1. list_datasets --------------------------------------------------------------------


@mcp.tool()
async def list_datasets() -> dict[str, Any]:
    """List training datasets available in the workspace.

    Returns:
      A dict like {"datasets": [{"name": "alpaca_demo", "format": "alpaca", ...}]}.
      Call this before any other tool to see what you can train on.
    """
    return await _proxy_get("/datasets")


# ---------- 2. dataset_prep ---------------------------------------------------------------------


@mcp.tool()
async def dataset_prep(
    name: str,
    n_samples: Optional[int] = None,
    eval_pct: Optional[float] = None,
    overwrite: Optional[bool] = None,
) -> dict[str, Any]:
    """Partition a registered dataset into train/eval splits (idempotent).

    Splits are written to /workspace/data/<name>_train.json and
    /workspace/data/<name>_eval.json, and registered in LlamaFactory's
    dataset_info.json so launch_training and eval tools pick them up
    automatically. If the dataset has already been prepared with the same
    parameters AND the source file hasn't been modified since, this no-ops.

    Args:
      name: The dataset name from list_datasets (e.g. "alpaca_en_demo",
            "xlam-toolcall-full").

      n_samples (optional, 0.4.2): Subset to the first N records before
            splitting. Deterministic — same source + same N always yields
            the same subset. Use this to experiment with training-set size
            on large registered datasets. Example: register xlam-60k once,
            then prep with n_samples=1000 for a quick demo or n_samples=10000
            for a longer training run. Omit to use all registered records.

      eval_pct (optional, 0.4.2): Fraction held out for eval, in (0, 1).
            Defaults to 0.10 (10%). Larger eval sets give tighter loss
            estimates but use more of the data. Common values: 0.1 (small
            datasets, prioritize training), 0.2 (mid-sized, more confidence
            in eval numbers). If the customer says something like "use 20%
            for eval" or "hold out a quarter for validation", pass 0.20 or
            0.25 respectively.

      overwrite (optional, 0.4.2): Force regeneration even if splits appear
            up-to-date. Use only when you know the customer wants to force a
            rebuild — normally the framework auto-detects source changes via
            mtime and regenerates as needed.

    Returns:
      {
        "ok": true,
        "name": "...",
        "train_dataset": "<name>_train",
        "eval_dataset": "<name>_eval",
        "train_size": 900,
        "eval_size": 100,
        "already_prepared": false,           # true if this was a no-op
        "regenerated_reason": "source_newer"|"params_changed"|"overwrite_requested"|"not_prepared"|null,
        "n_samples_used": 1000,              # actual N used (echoed for confirmation)
        "eval_pct_used": 0.1,
      }

    WHEN TO USE THIS TOOL:
      - Before launch_training, always run dataset_prep so the eval split
        exists (LlamaFactory's in-training eval needs it).
      - When the customer asks to train on a specific N samples, pass
        n_samples=N to this tool (NOT to launch_training — launch_training
        doesn't accept n_samples).
      - When re-prepping with different N or eval_pct, no need to pass
        overwrite=true — the framework detects the param change and
        regenerates automatically.

    ERROR HANDLING:
      Returns {ok: false, error: "..."} if the dataset isn't registered or
      if partition parameters are invalid (e.g. eval_pct outside (0,1),
      n_samples < 1, or too-small dataset produces zero rows in one split).
      Surface the error message verbatim to the customer.
    """
    payload: dict[str, Any] = {"name": name}
    if n_samples is not None:
        payload["n_samples"] = n_samples
    if eval_pct is not None:
        payload["eval_pct"] = eval_pct
    if overwrite is not None:
        payload["overwrite"] = overwrite
    return await _proxy_post("/datasets/prep", payload)


# ---------- 3. launch_training ------------------------------------------------------------------


@mcp.tool()
async def launch_training(
    dataset: str,
    base_model: Optional[str] = None,
    lora_rank: Optional[int] = None,
    max_steps: Optional[int] = None,
    learning_rate: Optional[float] = None,
) -> dict[str, Any]:
    """Launch a LoRA fine-tuning Job using LlamaFactory.

    Args:
      dataset: Name from list_datasets.
      base_model: e.g. "Qwen/Qwen2.5-3B-Instruct". Defaults to the orchestrator's configured default.
      lora_rank: LoRA rank (1..256). Defaults to 8.
      max_steps: Training steps. Defaults to 50.
      learning_rate: Defaults to 1e-4.

    Returns:
      {"job_id": "...", "job_name": "ft-...", "state": "pending"}.
      Poll get_job_status with the job_id until state is "succeeded".
    """
    payload: dict[str, Any] = {"dataset": dataset}
    if base_model is not None:
        payload["base_model"] = base_model
    if lora_rank is not None:
        payload["lora_rank"] = lora_rank
    if max_steps is not None:
        payload["max_steps"] = max_steps
    if learning_rate is not None:
        payload["learning_rate"] = learning_rate
    return await _proxy_post("/jobs", payload)


# ---------- 4. get_job_status -------------------------------------------------------------------


@mcp.tool()
async def get_job_status(job_id: str) -> dict[str, Any]:
    """Get the status of a training Job.

    Args:
      job_id: The id returned by launch_training.

    Returns:
      {"state": "pending"|"running"|"succeeded"|"failed",
       "progress_pct": float|null, "last_loss": float|null, "last_step": int|null, ...}.
      Poll roughly every 30 seconds. When state is "succeeded", the adapter is at
      /workspace/jobs/{job_id}/output/.
    """
    return await _proxy_get(f"/jobs/{job_id}")


# ---------- 5. run_eval -------------------------------------------------------------------------


@mcp.tool()
async def run_eval(adapter_path: str) -> dict[str, Any]:
    """Read the in-training evaluation results for a completed adapter.

    During training, LlamaFactory evaluates the LoRA adapter against a held-out
    10% split of the same dataset every few steps. This tool reads those results
    from disk — it does NOT run any new inference. Call only after the training
    Job has reached state="succeeded".

    Args:
      adapter_path: Filesystem path to the adapter directory on the workspace,
                    typically /workspace/jobs/{job_id}/output/.

    Returns:
      A dict with:
        perplexity            : exp(eval_loss). Lower is better.
        final_eval_loss       : the eval loss at the last eval step
        final_train_loss      : the final training loss
        num_eval_items        : size of the held-out split
        total_flos            : total floating-point operations during training
        train_loss_curve      : list of {step, loss, epoch} for train logging steps
        eval_loss_curve       : list of {step, loss, epoch} for eval steps
        artifacts             : dict mapping filename → workspace path for the
                                LF-generated artifacts (loss PNGs, registry files,
                                adapter weights). Useful for follow-up tools that
                                fetch or display files from the workspace.

    IMPORTANT framing for users: perplexity measures how well the model fits the
    held-out portion of the training dataset. It does NOT measure whether the
    model is a better instruction-follower, more factual, or more useful for a
    real task. When reporting results, say so honestly — e.g.,
    "Adapter X had lower perplexity (3.2) than Adapter Y (3.8), meaning X fits
    the held-out split better. This is a signal but not a guarantee of overall
    quality."

    For task-specific quality comparison, see run_custom_eval (available in
    chart 0.2.2 and later). That tool spawns a separate Job that runs the
    adapter on a held-out probe set and scores responses against expected
    patterns — a closer proxy for "is this model good for what I need."
    """
    return await _proxy_post("/eval", {"adapter_path": adapter_path})


# ---------- 6. register_model -------------------------------------------------------------------


@mcp.tool()
async def register_model(adapter_path: str, alias: str) -> dict[str, Any]:
    """Register a trained adapter under a friendly alias.

    Args:
      adapter_path: Filesystem path on the workspace.
      alias: A short readable name like "alpaca-demo-v1".

    Returns:
      {"alias": ..., "path": ...}. After this, the model is addressable by alias.
    """
    return await _proxy_post("/models", {"adapter_path": adapter_path, "alias": alias})


# ---------- 7. launch_custom_eval (0.2.3) ---------------------------------------------------------


@mcp.tool()
async def launch_custom_eval(
    adapter_path: str,
    probe_set: str,
    max_new_tokens: int = 128,
) -> dict[str, Any]:
    """Launch a task-specific evaluation of a trained adapter against a probe set.

    Unlike run_eval (which reads in-training perplexity — a distribution-fit
    metric computed for free during training), custom eval spawns a NEW
    Kubernetes Job that loads the adapter, generates a response for each probe
    in a probe set the adapter never saw during training, and scores each
    response against an expected pattern (substring, regex, JSON schema, or
    numeric tolerance).

    This is asynchronous: the Job takes a few minutes for a 20-probe set.
    Poll status with get_custom_eval_status, then read final results with
    read_custom_eval_results.

    Args:
      adapter_path: Filesystem path to a trained adapter directory on the
                    workspace, typically /workspace/jobs/{job_id}/output/.
      probe_set: One of the bundled sets:
                    "instruction_following_basic"  — format-compliance probes
                    "tool_calling_basic"           — JSON tool-call formatting
                    "math_word_problems_basic"     — arithmetic word problems
                 User-uploaded probe sets are planned for chart 0.3.x.
      max_new_tokens: Maximum tokens to generate per probe. Default 128,
                      enough for short-response tasks. Longer responses do
                      not benefit auto-scored probes.

    Returns:
      {
        "ok": true,
        "eval_id": "...",              # use this to poll status
        "job_name": "ceval-...",       # K8s Job name
        "output_dir": "...",           # where results.jsonl will be written
        "probe_set": "...",
        "n_probes": 20,
      }

    Use in tandem with run_eval — they answer different questions:
      run_eval           : "Did training converge?"          (distribution fit)
      run_custom_eval    : "Is the model good for the task?"  (functional)

    When comparing adapters, if the two evals disagree (lower perplexity but
    lower pass-rate, or vice versa), name the disagreement explicitly to the
    user rather than picking one metric. That contradiction is informative.
    """
    return await _proxy_post("/eval/custom/launch", {
        "adapter_path": adapter_path,
        "probe_set": probe_set,
        "max_new_tokens": max_new_tokens,
    })


# ---------- 8. get_custom_eval_status (0.2.3) -----------------------------------------------------


@mcp.tool()
async def get_custom_eval_status(eval_id: str) -> dict[str, Any]:
    """Poll the status of a custom eval Job launched with launch_custom_eval.

    Args:
      eval_id: The eval_id returned from launch_custom_eval.

    Returns:
      {
        "ok": true,
        "eval_id": "...",
        "state": "pending" | "running" | "succeeded" | "failed" | "unknown",
        "message": null | "error text if failed",
      }

    Once state == "succeeded", call read_custom_eval_results to get the
    pass-rate and per-probe detail. Do not poll more than 6 times in a row
    without checking in with the user — long polling loops make the chat
    unresponsive and burn context.
    """
    return await _proxy_get(f"/eval/custom/status/{eval_id}")


# ---------- 9. read_custom_eval_results (0.2.3) ---------------------------------------------------


@mcp.tool()
async def read_custom_eval_results(
    adapter_path: str,
    probe_set: str,
) -> dict[str, Any]:
    """Read final results of a completed custom eval Job.

    Call this after get_custom_eval_status has returned state="succeeded".

    Args:
      adapter_path: The same adapter_path passed to launch_custom_eval.
      probe_set: The same probe_set passed to launch_custom_eval.

    Returns:
      {
        "ok": true,
        "adapter_path": "...",
        "probe_set": "...",
        "n_probes": 20,
        "n_passed": 17,
        "pass_rate": 0.85,
        "per_probe": [
          {"id": "if_001", "prompt": "...", "expected": "...",
           "actual": "...", "passed": true, "score_reason": "..."},
          ...
        ],
        "artifacts": {"results_jsonl": "/workspace/...", "summary_json": "..."},
      }

    IMPORTANT framing for users: pass-rate is a HARD signal — it measures
    whether the adapter's actual generations satisfy structural expectations.
    Higher is unambiguously better for the specific behavior being probed.
    But: the probe set matters. A high pass-rate on tool_calling_basic does
    not imply high quality on math_word_problems, and vice versa. Report the
    probe_set name alongside the pass-rate so users can interpret correctly.

    When multiple adapters have been evaluated on the same probe set, comparing
    their pass-rates is a fair task-specific comparison. When comparing across
    different probe sets, the pass-rate numbers are not directly comparable.
    """
    return await _proxy_post("/eval/custom/read", {
        "adapter_path": adapter_path,
        "probe_set": probe_set,
    })


# ---------- /healthz route ----------------------------------------------------------------------
#
# K8s readiness/liveness probes need a deterministic HTTP endpoint. FastMCP's
# custom_route decorator is the documented way to expose extra HTTP endpoints
# alongside the MCP protocol routes.

from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "agentic-finetune-mcp-server"})


# Entrypoint
#
# FastMCP's Streamable HTTP transport binds to MCP_PORT/0.0.0.0 and exposes the
# MCP endpoint at /mcp. Open-WebUI v0.6.31+ requires Streamable HTTP (SSE was
# deprecated for its native client). We've added /healthz above via
# custom_route so K8s probes succeed.

# ---------- 10. export_adapter_to_s3 (0.3.0) ------------------------------------------------------


@mcp.tool()
async def export_adapter_to_s3(
    adapter_path: str,
    s3_key_prefix: str,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    """Upload a trained adapter directory to the configured S3 bucket.

    Use this to hand off a trained adapter to an external serving stack.
    For MLIS-based vLLM serving: after this returns, the reported s3_uri
    can be pasted into MLIS UI's 'Packaged Model' → 'URL' field to deploy
    the adapter with --enable-lora.

    Args:
      adapter_path: Filesystem path on the workspace, typically
                    /workspace/jobs/<job_id>/output/.
      s3_key_prefix: Path prefix inside the configured bucket. Example:
                     "adapters/qwen2.5-3b-alpaca". The final object keys
                     become <bucket>/<prefix>/<filename>. Do not include
                     leading or trailing slashes.
      timeout_seconds: Upper bound on the total upload time. Default 90s.
                       Typical LoRA adapters (60MB) complete in a few
                       seconds over in-cluster S3.

    Returns:
      {
        "ok": true,
        "s3_uri": "s3://<bucket>/<prefix>",   # paste into MLIS
        "bucket": "...",
        "key_prefix": "...",
        "n_files": 15,
        "total_bytes": 60123456,
        "endpoint": "http://minio.minio.svc.cluster.local:9000",
      }

    Report the s3_uri to the user verbatim — that's the value they'll
    copy into MLIS. Also mention the file count and total size as a
    confirmation the export was complete.

    IMPORTANT: this DOES NOT deploy the adapter. It only stages the
    artifacts to S3. Deployment happens separately in MLIS UI (or
    equivalent). After this returns, tell the user something like:
    "Adapter staged at s3://.../ — to serve it, go to MLIS UI,
    create a Packaged Model with this URL, and deploy with --enable-lora."
    """
    return await _proxy_post("/adapters/export", {
        "adapter_path": adapter_path,
        "s3_key_prefix": s3_key_prefix,
        "timeout_seconds": timeout_seconds,
    })


# ---------- 11. resolve_model_alias (0.3.1) -------------------------------------------------------


@mcp.tool()
async def resolve_model_alias(alias: str) -> dict[str, Any]:
    """Look up a registered model alias and return its adapter filesystem path.

    Use this FIRST whenever the user references a model by name — e.g.
    "run eval on qwen2.5-3b-alpaca" or "export phi-3.5-mini-alpaca to S3".
    Take the alias, call this tool, then feed the returned adapter_path
    into whichever downstream tool needs it (run_eval, launch_custom_eval,
    export_adapter_to_s3, run_batch_inference, etc.).

    Do NOT ask the user for the filesystem path — that's what this tool
    prevents. The user should only need to know aliases.

    Args:
      alias: The friendly name the user typed, e.g. "qwen2.5-3b-alpaca".

    Returns:
      {
        "ok": true,
        "alias": "...",
        "adapter_path": "/workspace/jobs/.../output",
        "registered_at": "2026-06-03T04:30:23+00:00",
      }

      Or if not found:
      {
        "ok": false,
        "alias": "...",
        "error": "No model registered under alias '...'. Call list_registered_models
                  to see available aliases."
      }

    On a not-found result, call list_registered_models to show the user
    what's available and ask them to pick one — do NOT guess a similar
    alias or fabricate a path.
    """
    return await _proxy_post("/models/resolve", {"alias": alias})


# ---------- 12. list_registered_models (0.3.1) ----------------------------------------------------


@mcp.tool()
async def list_registered_models() -> dict[str, Any]:
    """List every model alias that's been registered on this cluster.

    Use this when:
      - The user asks "what models do I have" or similar
      - resolve_model_alias returned ok=false and you need to help the
        user pick from what's actually available
      - The user hasn't named a specific model but the task requires one
        (e.g. "run batch inference" with no model specified)

    Returns:
      {
        "ok": true,
        "n_models": 3,
        "models": [
          {"alias": "phi-3.5-mini-alpaca", "adapter_path": "/workspace/...",
           "registered_at": "2026-06-01T14:22:00+00:00"},
          {"alias": "qwen2.5-3b-alpaca",   "adapter_path": "/workspace/...",
           "registered_at": "2026-06-03T04:30:23+00:00"},
          ...
        ]
      }

    When presenting to the user, group by alias name and mention the
    registration date if it's helpful for the choice. Sort alphabetically
    (the API already returns them sorted).
    """
    return await _proxy_get("/models")


# ---------- 13. export_merged_model_to_s3 (0.3.1) -------------------------------------------------


@mcp.tool()
async def export_merged_model_to_s3(
    adapter_path: str,
    s3_key_prefix: str,
    base_model: str = "",
) -> dict[str, Any]:
    """Merge a LoRA adapter into its base model and upload the full model to S3.

    Use this when the user wants to deploy their fine-tuned model through
    MLIS with the simplest possible config — MLIS's default deployment flow
    expects a full HuggingFace-format model directory (with config.json and
    weights), which is what a merged model is.

    Compare with export_adapter_to_s3:
      - export_adapter_to_s3    → LoRA adapter only (~260 MB). For serving
                                  stacks that natively support LoRA (vLLM
                                  with --enable-lora + --lora-modules).
      - export_merged_model_to_s3 → Full-parameter merged model (~6 GB for
                                    3B model). For point-and-click MLIS
                                    deployment.

    This is asynchronous — merge takes ~2 min, upload takes 3-5 min for
    a 6 GB model. Poll get_merge_export_status, then read the final result.

    Args:
      adapter_path: Filesystem path on the workspace, typically
                    /workspace/jobs/<job_id>/output/. Use resolve_model_alias
                    first if the user gave you an alias.
      s3_key_prefix: Path prefix inside the configured bucket. Example:
                     "merged/qwen2.5-3b-alpaca". Convention is to use
                     "merged/<alias>" so merged models are distinct from
                     adapter-only exports (which use "adapters/<alias>").
                     Do not include leading or trailing slashes.
      base_model: Optional. If omitted, the base is read from the adapter's
                  own adapter_config.json (usually the right answer). Provide
                  a value to override — e.g. if the customer wants to merge
                  against a different base than what was trained against.

    Returns:
      {
        "ok": true,
        "merge_id": "20260724-hhmmss-xxxxxx",   # for polling
        "job_name": "merge-...",
        "adapter_path": "...",
        "base_model": "Qwen/Qwen2.5-3B-Instruct",
        "s3_key_prefix": "merged/qwen2.5-3b-alpaca",
        "output_dir": "/workspace/merged/<training_id>",
      }

    Report the merge_id back to the user so they can ask about progress.
    Explicitly warn the user this operation takes 2-5 minutes and involves
    downloading the base model if it's not cached, plus a ~6 GB upload.
    """
    payload: dict[str, Any] = {
        "adapter_path": adapter_path,
        "s3_key_prefix": s3_key_prefix,
    }
    if base_model:
        payload["base_model"] = base_model
    return await _proxy_post("/merged/export/launch", payload)


# ---------- 14. get_merge_export_status (0.3.1) ---------------------------------------------------


@mcp.tool()
async def get_merge_export_status(merge_id: str) -> dict[str, Any]:
    """Poll the status of a merge export Job launched with export_merged_model_to_s3.

    Args:
      merge_id: The merge_id returned from export_merged_model_to_s3.

    Returns:
      {
        "ok": true,
        "merge_id": "...",
        "state": "pending" | "running" | "succeeded" | "failed" | "unknown",
        "message": null | "error text if failed",

        # These populate only when state="succeeded":
        "s3_uri": "s3://agentic-adapters/merged/qwen2.5-3b-alpaca",
        "bucket": "agentic-adapters",
        "key_prefix": "merged/qwen2.5-3b-alpaca",
        "n_files": 8,
        "total_bytes": 6234567890,
        "merge_seconds": 92.3,
        "upload_seconds": 187.5,
      }

    Polling guidance: merge + upload is 2-5 minutes. Poll roughly every
    30 seconds. Do not poll more than 6 times in a row — after that,
    write a brief status update and stop, wait for the user to ask.

    When state=succeeded, tell the user:
      1. The s3_uri VERBATIM — that's what they paste into MLIS
      2. That merged models deploy in MLIS via the standard flow:
         create Packaged Model with the S3 URI, no --enable-lora flag
         needed, vLLM loads it as a normal model
    """
    return await _proxy_get(f"/merged/export/status/{merge_id}")


# ---------- 15. run_batch_inference (0.3.2) -------------------------------------------------------


@mcp.tool()
async def run_batch_inference(
    prompts: list[str],
    source: dict,
    max_new_tokens: int = 512,
    temperature: float = 0.0,
    concurrency: int = 4,
) -> dict[str, Any]:
    """Run batch inference against a list of prompts.

    Two source modes:

    ADAPTER MODE (local batched decoding on GPU):
      source = {"adapter_path": "/workspace/jobs/<id>/output"}
      Loads the base model + LoRA adapter and generates responses locally.
      Use for exploratory testing before deploying to a serving stack.
      Requires the adapter to be on the workspace PVC.
      Use resolve_model_alias first if the user gave you an alias.

    ENDPOINT MODE (HTTP requests to a deployed model):
      source = {"endpoint_url": "https://...", "model": "...",
                "verify_tls": false, "token_secret_name": "..."}
      Sends /v1/chat/completions requests to an OpenAI-compatible endpoint.
      Use for testing MLIS-served vLLM deployments with real traffic
      patterns. verify_tls should be false for HPE internal CA situations.

      TOKEN HANDLING:
        Each MLIS deployment has its own bearer token (visible in the
        MLIS UI's deployment detail page). If you're only calling one
        deployment, the default `mlis-token` Secret works fine and you
        can omit `token_secret_name`. If you're calling multiple
        deployments, create a per-deployment Secret and reference it:

          kubectl create secret generic mlis-token-<alias> \\
            -n agentic-finetune \\
            --from-literal=token='<token-from-mlis-ui>'

        Then in the source: "token_secret_name": "mlis-token-<alias>".

        Convention: name the Secret "mlis-token-<alias>" where <alias>
        matches the registered model alias. If token_secret_name is
        omitted, the framework uses the default `mlis-token` Secret.

    Args:
      prompts: List of prompt strings, non-empty, up to 100 items. If the
               user has more, offer to batch and mention the 100-cap.
      source: One of the two shapes above. Do not include both
              adapter_path and endpoint_url in the same call.
      max_new_tokens: Response length cap. Default 512. For reasoning
                      models (DeepSeek-V4-Flash etc), use 1024+.
      temperature: 0.0 for deterministic, up to 2.0 for sampling. Default 0.
      concurrency: 1-16. For adapter mode: batch size per forward pass.
                   For endpoint mode: max simultaneous HTTP requests.

    Returns:
      {
        "ok": true,
        "run_id": "20260724-hhmmss-xxxxxx",
        "job_name": "batch-...",
        "source_type": "adapter" | "endpoint",
        "n_prompts": 3,
        "output_dir": "/workspace/batch_inference/<run_id>",
      }

    ASYNC — this returns immediately with run_id. Poll
    get_batch_inference_status for progress; use read_batch_inference_results
    to get the actual outputs once complete.

    Typical timings:
      - Adapter mode, 3B model, 10 prompts, 512 tokens each: 30-60s
      - Endpoint mode, MLIS Qwen-merged, 10 prompts: 5-15s
      - Endpoint mode, MLIS DeepSeek reasoning, 10 prompts: 30-60s (reasoning adds latency)
    """
    return await _proxy_post("/batch/launch", {
        "prompts": prompts,
        "source": source,
        "max_new_tokens": max_new_tokens,
        "temperature": temperature,
        "concurrency": concurrency,
    })


# ---------- 16. get_batch_inference_status (0.3.2) ------------------------------------------------


@mcp.tool()
async def get_batch_inference_status(run_id: str) -> dict[str, Any]:
    """Poll a running or completed batch inference Job.

    Args:
      run_id: The run_id returned from run_batch_inference.

    Returns:
      {
        "ok": true,
        "run_id": "...",
        "state": "pending" | "running" | "succeeded" | "failed" | "unknown",
        "message": null | "error text if failed",
        "n_completed": 7,    # populated as prompts finish
        "n_total": 10,
      }

    Progress polling: batch inference is usually 30-60s total. Poll every
    10-20 seconds. When state=succeeded or state=failed, stop polling and
    read the results with read_batch_inference_results.
    """
    return await _proxy_get(f"/batch/status/{run_id}")


# ---------- 17. read_batch_inference_results (0.3.2) ----------------------------------------------


@mcp.tool()
async def read_batch_inference_results(run_id: str) -> dict[str, Any]:
    """Read the completed batch inference outputs.

    Args:
      run_id: The run_id returned from run_batch_inference.

    Returns:
      {
        "ok": true,
        "run_id": "...",
        "source_type": "adapter" | "endpoint",
        "n_prompts": 3,
        "n_ok": 3,              # completions that finished naturally
        "n_truncated": 0,       # completions that hit max_new_tokens
        "outputs": [
          {"id": "prompt_000", "prompt": "...", "response": "...",
           "reasoning": null | "...",  # non-null for DeepSeek-like models
           "finish_reason": "stop",
           "prompt_tokens": 12, "completion_tokens": 87},
          ...
        ],
        "elapsed_seconds": 45.2,
        "artifacts": {"outputs_jsonl": "/workspace/...", "summary_json": "/workspace/..."},
      }

    When presenting to the user:
      - Show n_prompts / n_ok / n_truncated as the top-line summary
      - For small batches (≤5 prompts), show each prompt+response pair
      - For larger batches, show only the first 3 and mention there are more
      - Point out any completions where finish_reason="length" — those
        got cut off and may need a larger max_new_tokens next time
      - Point out any completions with finish_reason="error" — those hit
        an HTTP error or model failure and returned empty responses
    """
    return await _proxy_get(f"/batch/results/{run_id}")


# ---------- 18. register_dataset (0.4.0) ----------------------------------------------------------


@mcp.tool()
async def register_dataset(
    name: str,
    content: str | None = None,
    source_uri: str | None = None,
) -> dict[str, Any]:
    """Register a customer-supplied dataset for training.

    Use when the customer wants to bring their own training data. After
    registration, the dataset appears in list_datasets with source: "custom"
    and is immediately usable in dataset_prep, launch_training, and every
    other downstream tool — no special handling needed.

    Two upload paths — provide EXACTLY ONE of `content` or `source_uri`:

    (A) INLINE (`content`, up to 10MB):
        Read the customer's JSON file into memory and pass the full text.
        Best for small demo datasets (up to ~3000 xLAM-shaped records).
        Requires Open-WebUI to support file uploads for the current model.

    (B) S3 URI (`source_uri`, up to 100MB):
        Reference a file already uploaded to MinIO. Accepts either
        s3://<bucket>/<key> or a bare <key> (bucket defaults to the
        framework's configured bucket, agentic-adapters).
        Use this when the customer has pre-uploaded via MinIO console, or
        when the file is too large for inline (>10MB), or when Open-WebUI
        doesn't accept JSON file attachments.

    Args:
      name: Dataset alias — becomes the identifier used in later calls.
            Must match /^[a-zA-Z0-9_-]{1,64}$/. Suggest names based on
            the domain the data covers, e.g. "acme-support-tickets" or
            "xlam-toolcall-1k". The framework rejects names that collide
            with built-in LlamaFactory datasets or existing custom names.
      content: The dataset itself as a JSON string. Mutually exclusive
               with source_uri. See ACCEPTED FORMATS below.
      source_uri: MinIO reference. Mutually exclusive with content.
                  Examples:
                    "s3://agentic-adapters/uploads/xlam-1k.json"
                    "uploads/xlam-1k.json"    (bucket defaults)

    ACCEPTED FORMATS (both paths):

      ALPACA:   [{"instruction": "...", "input": "..." (optional),
                  "output": "..."}, ...]

      SHAREGPT: [{"conversations": [
                     {"from": "human", "value": "..."},
                     {"from": "gpt", "value": "..."}
                 ]}, ...]
      ShareGPT also accepts optional "system" and "tools" fields on each
      record — the framework auto-detects these and includes them in the
      LlamaFactory column mapping. This is critical for tool-calling
      datasets (Salesforce/xLAM-style) where the tools schema is what
      the model must condition on.

    Returns:
      {"ok": true, "name": "...", "format": "alpaca" | "sharegpt",
       "n_examples": 1000, "source": "custom", "source_type": "inline"|"s3",
       "path": "...", "bytes": 943521, "registered_at": "2026-08-31T...",
       "transform_applied": null | "xlam_function_call_to_gpt: ..."}

    AUTO-TRANSFORMATION (0.4.2):
      Some sharegpt datasets (notably Salesforce/xLAM function-calling) use
      `function_call` as the assistant role. LlamaFactory rejects this shape
      silently, dropping every training example. The framework auto-detects
      this pattern and rewrites `function_call → gpt` before writing to disk.
      When this happens, the response's `transform_applied` field is set to
      a short note describing what was done. Tell the customer transparently:
      e.g. "Registered 1000 records; auto-rewrote function_call turns to gpt
      for LlamaFactory compatibility." No action needed from the customer.

    ERROR HANDLING:
      Framework returns 400 with specific detail messages for:
        - both/neither content and source_uri
        - name collision or invalid name
        - unparseable JSON
        - format not alpaca/sharegpt
        - MinIO object not found or access denied (Pattern B)
        - size cap exceeded (500MB via source_uri, 10MB inline)
      Surface those messages VERBATIM — they tell the customer what to fix.

    IMMEDIATELY AFTER REGISTRATION:
      Tell the customer the dataset is now visible in list_datasets and
      can be used in launch_training(dataset="<name>", ...) directly.
      If they want to train on only a subset (e.g. "train on 5000 samples"),
      pass n_samples=N to dataset_prep — the dataset stays fully registered
      and they can experiment with different N without re-registering.
      Offer to start training if they want.
    """
    payload: dict[str, Any] = {"name": name}
    if content is not None:
        payload["content"] = content
    if source_uri is not None:
        payload["source_uri"] = source_uri
    return await _proxy_post("/datasets/register", payload)


# ---------- 19. deregister_dataset (0.4.0) --------------------------------------------------------


@mcp.tool()
async def deregister_dataset(name: str) -> dict[str, Any]:
    """Remove a previously-registered custom dataset.

    Removes both the registry entry (so list_datasets no longer shows it)
    AND the underlying data file from the workspace. This is destructive
    and non-recoverable — if the customer wants the same data back later
    they'd need to re-register from source.

    Args:
      name: The custom dataset name to remove.

    Returns:
      {"ok": true, "name": "...", "file_removed": true, "path": "..."}

    ERROR HANDLING:
      - 404 if the name isn't a registered custom dataset — offer
        list_datasets to help them find the right name
      - 400 if the name IS registered but as a LlamaFactory built-in —
        built-ins cannot be deregistered; explain that to the customer

    WHEN TO CONFIRM BEFORE CALLING:
      If the customer says "remove X" but you're not 100% sure X was a
      custom dataset (versus a built-in they meant to hide), call
      list_datasets first to check the source field. If source is
      "built-in", explain that built-ins can't be removed and offer to
      list what CAN be removed instead. If source is "custom", proceed
      with deregister without a confirmation prompt — the customer's
      instruction was clear.
    """
    return await _proxy_post("/datasets/deregister", {"name": name})


# ---------- 20. launch_classification_training (0.5.0) --------------------------------------------


@mcp.tool()
async def launch_classification_training(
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
) -> dict[str, Any]:
    """Launch a Jev-style classification training Job (new in 0.5.0).

    Unlike launch_training (which runs LlamaFactory SFT), this trains a
    LoRA adapter plus a Clef classification head using Unsloth's
    FastDecisionModel + DecisionTrainer. The result is a single-pass
    classifier: given an input, it outputs typed-choice probabilities over
    a fixed option set in one forward pass (no decode loop).

    Use for: hallucination detectors, content safety classifiers, query
    routers, LLM-as-judge models — anywhere the output is a fixed-vocabulary
    decision with calibrated probabilities.

    DATASET FORMAT:
      The dataset must be registered with format="classification" (Unsloth
      {state, questions, gold} row shape). register_dataset auto-detects
      this format — see its docstring for the row shape.

    DEFAULTS:
      base_model: unsloth/Qwen3.5-4B (prequantized 4-bit for fast load)
      lora_rank: 16    (higher than SFT default — decision heads need capacity)
      learning_rate: 2e-4
      head_learning_rate: 1e-4
      max_steps: 500   (longer than SFT — classification needs convergence)
      per_device_train_batch_size: 8
      gradient_accumulation_steps: 2
      holdout_fraction: 0.1  (needed for calibration — not optional)
      max_seq_length: 1024

    WHAT HAPPENS IN THE JOB:
      1. Loads base model + attaches LoRA adapter
      2. Builds dataset via FastDecisionModel.build_dataset (tokenization +
         option encoding)
      3. Splits holdout for calibration + eval
      4. Trains for max_steps
      5. Automatically calibrates temperature on the holdout set
      6. Runs final eval on the holdout set
      7. Saves adapter + Clef head + calibration.json + eval_metrics.json +
         summary.json to /workspace/jobs/{job_id}/output/

    Returns:
      {"ok": true, "job_id": "...", "job_name": "cls-...",
       "state": "pending", "training_type": "classification",
       "config": {<echo of all chosen params>}}

    POLL get_job_status WITH THE job_id until state is "succeeded", same
    as SFT training. Then call evaluate_classification_model with
    adapter_path="/workspace/jobs/{job_id}/output/" to get the quality
    numbers to report to the customer.
    """
    payload: dict[str, Any] = {"dataset": dataset}
    for k, v in {
        "base_model": base_model,
        "lora_rank": lora_rank,
        "learning_rate": learning_rate,
        "head_learning_rate": head_learning_rate,
        "max_steps": max_steps,
        "per_device_train_batch_size": per_device_train_batch_size,
        "gradient_accumulation_steps": gradient_accumulation_steps,
        "holdout_fraction": holdout_fraction,
        "holdout_max_items": holdout_max_items,
        "max_seq_length": max_seq_length,
        "seed": seed,
    }.items():
        if v is not None:
            payload[k] = v
    return await _proxy_post("/classification/launch", payload)


# ---------- 21. evaluate_classification_model (0.5.0) ---------------------------------------------


@mcp.tool()
async def evaluate_classification_model(
    adapter_path: str,
    probe_set: Optional[str] = None,
    base_model: Optional[str] = None,
) -> dict[str, Any]:
    """Evaluate a trained classification adapter against a probe set.

    Runs FastDecisionModel.predict on each probe, computes accuracy,
    per-class precision/recall, latency (mean, p50, p99), and ECE
    (expected calibration error).

    Args:
      adapter_path: Filesystem path to the trained adapter directory,
                    typically /workspace/jobs/{job_id}/output/.
      probe_set:    Name of a built-in probe set. Defaults to
                    "hallucination_detection_basic" (20 held-out RAGTruth
                    examples, 3 classes).
      base_model:   Base model to attach the adapter to. Defaults to the
                    one recorded in the adapter's summary.json.

    Returns (when completed within 50s — rare, typically only when the
    base model is already cached and probes are few):
      {"ok": true, "eval_id": "...", "probe_set": "...",
       "accuracy": 0.87, "n_probes": 20,
       "per_class": {"grounded": {"precision": ..., "recall": ..., "n": ...}, ...},
       "mean_latency_ms": 12.4, "p50_latency_ms": 11, "p99_latency_ms": 18,
       "ece": 0.04, "completed": true}

    Returns (still running after 50s — THE COMMON CASE):
      {"ok": true, "eval_id": "...", "completed": false}

    WHEN `completed` IS FALSE:
      Do NOT retry evaluate_classification_model — that would spawn a
      SECOND eval Job and waste a GPU slot. Instead poll
      get_classification_eval_status(eval_id) every ~30s until
      `completed: true`, then report results.

    LATENCY NUMBERS ARE PART OF THE PITCH:
      Report p50_latency_ms alongside accuracy. mean_latency_ms is
      dominated by the first-call JIT compile (~15-30s) and
      misrepresents steady-state cost; p50 is the per-request number
      customers care about. A sub-20ms single-pass classifier is
      materially faster than any generation-based judge (~200-300ms
      minimum) — this gap is the technical reason customers care about
      Jev-style models.

    COMPARE AGAINST BASELINE:
      Run this against the base model (no adapter) on the same probe set
      to establish the zero-shot baseline. Quote the delta
      (e.g. "62% → 87% accuracy, +25 percentage points"), not just the
      fine-tuned number alone.
    """
    payload: dict[str, Any] = {"adapter_path": adapter_path}
    if probe_set is not None:
        payload["probe_set"] = probe_set
    if base_model is not None:
        payload["base_model"] = base_model
    return await _proxy_post("/classification/evaluate/launch", payload)


# ---------- 22. get_classification_eval_status (0.5.1) --------------------------------------------


@mcp.tool()
async def get_classification_eval_status(eval_id: str) -> dict[str, Any]:
    """Poll a classification eval launched by evaluate_classification_model.

    Use when evaluate_classification_model returned `completed: false`.
    Each call to this represents ~30 seconds of wall-clock time; call at
    most 5 times in a single response. If still running after 5 checks,
    write a brief status update and stop, then wait for the user before
    polling again.

    Args:
      eval_id: The eval_id returned by evaluate_classification_model.

    Returns the same shape as evaluate_classification_model, with
    `completed: true` and all metrics populated when the eval is done.
    """
    return await _proxy_get(f"/classification/evaluate/status/{eval_id}")


# ---------- 22. export_classification_adapter_to_s3 (0.6.0) ---------------------------------------


@mcp.tool()
async def export_classification_adapter_to_s3(
    adapter_path: str,
    s3_key_prefix: str,
) -> dict[str, Any]:
    """Export a Jev-style classification adapter to S3 as a single tar.gz.

    Fast (~10-30s). Produces a ~200-300 MB archive containing:
      - LoRA adapter weights (adapter_model.safetensors)
      - Clef decision-head checkpoint files
      - Tokenizer files
      - classification_schema.json (if present — needed to serve)
      - calibration.json (temperature scaler)
      - summary.json (training metadata)

    Use this when you want a quick portable artifact. For MLIS deployment
    with a classifier-server container that'll load via FastDecisionModel
    directly, this adapter-only format works but requires the serving Pod
    to reach the base model (via HF cache or network).

    For a fully self-contained deployable artifact that needs no base-model
    fetch at serve time, use export_classification_merged_to_s3 instead.

    Args:
      adapter_path:  Filesystem path to the adapter dir (usually
                     /workspace/jobs/<id>/output/, or resolved from an alias
                     via resolve_model_alias).
      s3_key_prefix: S3 prefix for the upload, e.g. "classifier-adapters/halluc-v2".
                     Archive lands at s3://<bucket>/<prefix>/<adapter-basename>.tar.gz.

    Returns:
      {"ok": true, "s3_uri": "s3://bucket/prefix/foo.tar.gz",
       "size_bytes": 262000000, "n_files": 14}

    Returns 400 if S3 isn't configured or the adapter dir is missing;
    500 on upload failure. The archive size is capped at 500 MB — use
    the merged-export path for anything bigger.
    """
    return await _proxy_post(
        "/classification/export/adapter",
        {"adapter_path": adapter_path, "s3_key_prefix": s3_key_prefix},
    )


# ---------- 23. export_classification_merged_to_s3 (0.6.0) ----------------------------------------


@mcp.tool()
async def export_classification_merged_to_s3(
    adapter_path: str,
    s3_key_prefix: str,
    base_model: Optional[str] = None,
) -> dict[str, Any]:
    """Export a Jev-style classifier as a fully-merged, self-contained model to S3.

    Spawns a K8s Job that:
      1. Loads the adapter via FastDecisionModel
      2. Merges LoRA weights into the base model
      3. Preserves the Clef decision head alongside the merged weights
      4. Copies classification_schema.json + calibration.json
      5. Uploads the entire tree to S3 under <s3_key_prefix>/

    The result (~6 GB) is deployable via MLIS by pointing a Packaged Model
    at the S3 URI — no base-model fetch needed at serve time.

    Timing: 3-8 minutes (merge + save + upload). Returns immediately with
    a merge_id; poll get_classification_merge_export_status(merge_id) until
    state="succeeded". Do NOT re-call this tool while a merge is in flight —
    each call spawns a new Job and wastes a GPU slot.

    Args:
      adapter_path:  Path to the adapter dir (or resolved alias).
      s3_key_prefix: S3 prefix for the merged artifact, e.g. "classifier-merged/halluc-v2".
      base_model:    Optional base-model identifier. If omitted, resolved
                     from the adapter's summary.json or adapter_config.json.

    Returns:
      {"ok": true, "merge_id": "20261123-abc123", "job_name": "cmerge-...",
       "s3_key_prefix": "...", "base_model": "unsloth/Qwen3.5-4B",
       "output_dir": "/workspace/merged-classification/..."}
    """
    payload: dict[str, Any] = {
        "adapter_path": adapter_path,
        "s3_key_prefix": s3_key_prefix,
    }
    if base_model is not None:
        payload["base_model"] = base_model
    return await _proxy_post("/classification/export/merged/launch", payload)


# ---------- 24. get_classification_merge_export_status (0.6.0) ------------------------------------


@mcp.tool()
async def get_classification_merge_export_status(merge_id: str) -> dict[str, Any]:
    """Poll a classification merge-export Job launched by tool 23.

    Each call represents ~30 seconds of wall-clock time. Call at most 5
    times in a single response; if still "running" after 5 checks, write
    a brief status update and stop. Typical merged exports take 3-8 min.

    Args:
      merge_id: The merge_id returned by export_classification_merged_to_s3.

    Returns:
      {"ok": true, "merge_id": "...", "state": "succeeded",
       "s3_uri": "s3://bucket/prefix/", "summary": {
         "n_files_uploaded": 14, "total_bytes_uploaded": 6200000000,
         "merge_time_seconds": 124, "upload_time_seconds": 180, ...
       }}

    When state="succeeded", pass the s3_uri to the user VERBATIM — that's
    what they paste into MLIS UI to create a Packaged Model.
    """
    return await _proxy_get(f"/classification/export/merged/status/{merge_id}")


# ---------- 25: latency bench (0.6.0) -----------------------------------------------------------


@mcp.tool()
async def run_latency_bench(
    probe_set: str,
    classifier_url: str,
    judge_llm_url: str,
    judge_llm_model: str,
    classifier_model: str = "classifier",
    judge_token_secret_name: Optional[str] = None,
    classifier_token_secret_name: Optional[str] = None,
    concurrency: int = 1,
    warmup: int = 3,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Bench a Jev-style classifier against an LLM-as-judge on identical probes.

    This is THE demo tool — the one that produces the number that wins
    the pitch. It fires the same probe set at BOTH endpoints via
    /v1/chat/completions (wire-format fair) and reports p50/p99/mean
    latency + accuracy for each, plus the delta.

    When reporting results, lead with the headline delta — e.g.
      "classifier ran 42× faster at p50 (118 ms vs 4,920 ms)
       at 100% accuracy vs 85% for the judge, at ~1/40th the GPU cost."
    Then break out the per-endpoint stats. The `delta.p50_classifier_x_faster_than_judge`
    field is the headline multiplier.

    Typical run completes in 60-90 seconds for a 20-probe set at
    concurrency=1. Higher concurrency measures saturation throughput,
    not single-request latency — stick with 1 unless comparing at scale.

    Args:
      probe_set: Name of a probe set — same format as the eval probe set
                 (e.g. "hallucination_detection_basic").
      classifier_url: OpenAI-compat URL of the classifier endpoint,
                      including /v1/chat/completions.
      judge_llm_url: OpenAI-compat URL of the baseline LLM-as-judge,
                     typically an MLIS-served Qwen/Llama endpoint.
      judge_llm_model: model= value for the judge request body (must
                       match the MLIS deployment's model name — ask the
                       user what name they set in MLIS).
      classifier_model: cosmetic, defaults to "classifier".
      judge_token_secret_name: Name of a K8s Secret in the orchestrator's
                               namespace holding a bearer token for the
                               judge endpoint (keys: token | api-key | bearer).
                               Omit if the judge endpoint has no auth.
      classifier_token_secret_name: Same as above, for the classifier endpoint.
                               Required for MLIS-served classifiers (MLIS
                               enforces JWT on Packaged Models by default,
                               even for in-cluster SVC calls). Omit only if
                               the classifier endpoint has auth disabled.
      concurrency: Parallel in-flight requests per endpoint. Default 1 (true
                   single-request latency). Raise for throughput comparison.
      warmup: Number of discarded requests before measurement. Default 3.
      timeout_s: Per-request HTTP timeout. Default 60s.

    Returns:
      {"ok": true, "probe_set": "...", "n_probes": 20, "class_names": [...],
       "total_elapsed_seconds": 78.3,
       "classifier": {"url": "...", "model": "...",
                      "p50_latency_ms": 118, "p99_latency_ms": 221, "mean_latency_ms": 132,
                      "n_correct": 20, "accuracy": 1.0,
                      "cost_per_1m_est_usd": 0.066,
                      "records": [...]},
       "judge_llm":  {same shape, usually p50 ~5000 ms, accuracy ~0.85},
       "delta": {"p50_classifier_x_faster_than_judge": 42.3,
                 "accuracy_pp_classifier_minus_judge": 15.0,
                 "cost_judge_x_more_than_classifier": 42.3}}
    """
    body = {
        "probe_set": probe_set,
        "classifier_url": classifier_url,
        "classifier_model": classifier_model,
        "judge_llm_url": judge_llm_url,
        "judge_llm_model": judge_llm_model,
        "concurrency": concurrency,
        "warmup": warmup,
        "timeout_s": timeout_s,
    }
    if judge_token_secret_name:
        body["judge_token_secret_name"] = judge_token_secret_name
    if classifier_token_secret_name:
        body["classifier_token_secret_name"] = classifier_token_secret_name
    # Bench can take 60-90s per run; override the shared 60s timeout with
    # (timeout_s per request × n_probes / concurrency × 2 endpoints) + generous slack.
    bench_wall = max(300.0, timeout_s * 20 * 2 / max(concurrency, 1) + 60)
    r = await _http.post("/bench/latency", json=body, timeout=bench_wall)
    r.raise_for_status()
    return r.json()


# ---------- server bootstrap ----------------------------------------------------------------------

def main() -> None:
    log.info("starting MCP Streamable HTTP server on :%d", MCP_PORT)
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
