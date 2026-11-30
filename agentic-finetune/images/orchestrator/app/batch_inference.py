"""Batch inference — offline generation of responses against user-supplied prompts.

Two modes, one API:

  source={"adapter_path": "/workspace/jobs/.../output"}
      → K8s Job loads base + LoRA locally, batched decoding on GPU.

  source={"endpoint_url": "https://...", "model": "..."}
      → K8s Job runs an HTTP client that hits the OpenAI-compatible endpoint.

Both modes spawn a Job (not in-process HTTP) so that:
  - The orchestrator doesn't block on long batches (100 prompts at 500ms
    each = 50s, too long for a chat conversation)
  - The workspace-side output layout is consistent regardless of mode
  - The mcp-server's http timeout to the orchestrator stays small

Output format is identical across modes:
    {"id": "prompt_N", "prompt": "...", "response": "...",
     "reasoning": "..." | null, "finish_reason": "stop" | "length",
     "prompt_tokens": int | null, "completion_tokens": int | null}
"""

from __future__ import annotations

import json
import logging
import random
import re
import string
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException

from .jobs import _ensure_loaded as _ensure_k8s_loaded
from .models import (
    BatchInferenceLaunchResponse,
    BatchInferenceOutput,
    BatchInferenceResultsResponse,
    BatchInferenceStatusResponse,
)
from .settings import Settings

log = logging.getLogger("orchestrator.batch_inference")


def _new_run_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{suffix}"


def _job_name(run_id: str) -> str:
    return f"batch-{run_id}"


@dataclass(frozen=True)
class AdapterSource:
    adapter_path: str


@dataclass(frozen=True)
class EndpointSource:
    endpoint_url: str
    model: str
    verify_tls: bool = False
    # Optional: Secret name in the release namespace that holds the MLIS
    # token for THIS deployment. If unset, orchestrator falls back to the
    # default Secret named in .Values.mlis.credentialsSecret. Per-deployment
    # Secrets let a single install work against many MLIS deployments
    # without clobbering a shared Secret between calls.
    token_secret_name: str = ""


def _parse_source(source: dict) -> AdapterSource | EndpointSource:
    """Discriminated union. Exactly one of adapter_path or endpoint_url must be set."""
    if not isinstance(source, dict):
        raise ValueError(f"source must be a JSON object, got {type(source).__name__}")

    has_adapter = "adapter_path" in source
    has_endpoint = "endpoint_url" in source

    if has_adapter and has_endpoint:
        raise ValueError(
            "source cannot have both 'adapter_path' and 'endpoint_url'. "
            "Pick one — adapter_path for local inference, endpoint_url for HTTP."
        )
    if not (has_adapter or has_endpoint):
        raise ValueError(
            "source must have either 'adapter_path' (local mode) or "
            "'endpoint_url' + 'model' (HTTP mode)."
        )

    if has_adapter:
        adapter_path = source["adapter_path"]
        if not isinstance(adapter_path, str) or not adapter_path.strip():
            raise ValueError("source.adapter_path must be a non-empty string")
        return AdapterSource(adapter_path=adapter_path.strip())

    endpoint_url = source["endpoint_url"]
    if not isinstance(endpoint_url, str) or not endpoint_url.strip():
        raise ValueError("source.endpoint_url must be a non-empty string")
    if not (endpoint_url.startswith("http://") or endpoint_url.startswith("https://")):
        raise ValueError(
            f"source.endpoint_url must start with http:// or https:// "
            f"(got {endpoint_url!r})"
        )
    model = source.get("model", "").strip()
    if not model:
        raise ValueError(
            "source.model is required for endpoint mode. "
            "This is the value that goes in the OpenAI request's 'model' field."
        )
    verify_tls = bool(source.get("verify_tls", False))
    token_secret_name = str(source.get("token_secret_name", "")).strip()
    # Basic validation: K8s resource names are lowercase alphanumeric with -
    # and must be <= 253 chars. We enforce non-empty-if-set only; K8s will
    # reject invalid names when we try to read them.
    if token_secret_name and len(token_secret_name) > 253:
        raise ValueError(
            f"source.token_secret_name too long ({len(token_secret_name)} > 253)"
        )
    return EndpointSource(
        endpoint_url=endpoint_url.strip(),
        model=model,
        verify_tls=verify_tls,
        token_secret_name=token_secret_name,
    )


def _read_token_from_secret(namespace: str, secret_name: str) -> str:
    """Read the 'token' key from a K8s Secret in the release namespace.

    Used to resolve per-deployment MLIS tokens when the caller passes
    source.token_secret_name. Fails loudly with a helpful message if the
    Secret is missing or lacks the expected key — the customer will see
    that message and know exactly which kubectl command to run.
    """
    _ensure_k8s_loaded()
    v1 = client.CoreV1Api()
    try:
        secret = v1.read_namespaced_secret(name=secret_name, namespace=namespace)
    except ApiException as e:
        if e.status == 404:
            raise ValueError(
                f"Secret {secret_name!r} not found in namespace {namespace!r}. "
                f"Create it with: kubectl create secret generic {secret_name} "
                f"-n {namespace} --from-literal=token='<token-from-mlis-ui>'"
            ) from e
        raise RuntimeError(f"Failed to read Secret {secret_name}: {e}") from e

    data = secret.data or {}
    if "token" not in data:
        raise ValueError(
            f"Secret {secret_name!r} in namespace {namespace!r} does not have "
            f"a 'token' key. Recreate it with: "
            f"kubectl create secret generic {secret_name} -n {namespace} "
            f"--from-literal=token='<token-from-mlis-ui>' --dry-run=client -o yaml "
            f"| kubectl apply -f -"
        )
    import base64
    try:
        token = base64.b64decode(data["token"]).decode("utf-8").strip()
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError(
            f"Secret {secret_name!r} 'token' key is not valid base64-encoded UTF-8: {e}"
        ) from e
    if not token:
        raise ValueError(
            f"Secret {secret_name!r} 'token' key is empty"
        )
    return token


def _substitute(text: str, subs: dict[str, Any]) -> str:
    """Same $((TOKEN)) substitution pattern as jobs.py, custom_eval.py, merge_export.py."""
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


def launch_batch_inference(
    settings: Settings,
    prompts: list[str],
    source: dict,
    max_new_tokens: int = 512,
    temperature: float = 0.0,
    concurrency: int = 4,
) -> BatchInferenceLaunchResponse:
    """Spawn the K8s Job that runs batch inference."""
    if not isinstance(prompts, list) or len(prompts) == 0:
        raise ValueError("prompts must be a non-empty list of strings")
    if len(prompts) > 100:
        raise ValueError(
            f"prompts list has {len(prompts)} entries; the current limit is 100."
        )
    for i, p in enumerate(prompts):
        if not isinstance(p, str) or not p.strip():
            raise ValueError(f"prompts[{i}] must be a non-empty string")

    parsed_source = _parse_source(source)

    if isinstance(parsed_source, AdapterSource):
        adapter = Path(parsed_source.adapter_path)
        if not adapter.exists() or not adapter.is_dir():
            raise ValueError(
                f"source.adapter_path {parsed_source.adapter_path!r} "
                f"does not exist or is not a directory"
            )

    if max_new_tokens < 1 or max_new_tokens > 4096:
        raise ValueError(f"max_new_tokens must be between 1 and 4096 (got {max_new_tokens})")
    if temperature < 0 or temperature > 2:
        raise ValueError(f"temperature must be between 0 and 2 (got {temperature})")
    if concurrency < 1 or concurrency > 16:
        raise ValueError(f"concurrency must be between 1 and 16 (got {concurrency})")

    run_id = _new_run_id()
    name = _job_name(run_id)

    output_dir = settings.workspace_dir / "batch_inference" / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    config: dict[str, Any] = {
        "run_id": run_id,
        "prompts": [{"id": f"prompt_{i:03d}", "prompt": p}
                    for i, p in enumerate(prompts)],
        "max_new_tokens": max_new_tokens,
        "temperature": temperature,
        "concurrency": concurrency,
        "outputs_file": str(output_dir / "outputs.jsonl"),
        "summary_file": str(output_dir / "summary.json"),
    }

    source_type = "adapter" if isinstance(parsed_source, AdapterSource) else "endpoint"
    config["source_type"] = source_type
    if isinstance(parsed_source, AdapterSource):
        config["adapter_path"] = parsed_source.adapter_path
    else:
        config["endpoint_url"] = parsed_source.endpoint_url
        config["model"] = parsed_source.model
        config["verify_tls"] = parsed_source.verify_tls
        # Resolve the token here so the container script doesn't need K8s
        # API access. Two paths:
        #   1. token_secret_name explicitly set → read that Secret's `token`
        #      key. Fails with ValueError (400) if Secret is missing.
        #   2. Not set → container will fall back to MLIS_TOKEN env from
        #      the default Secret mounted via chart's job template.
        if parsed_source.token_secret_name:
            token = _read_token_from_secret(
                settings.job_template.namespace,
                parsed_source.token_secret_name,
            )
            config["token"] = token
            config["token_source"] = f"secret:{parsed_source.token_secret_name}"
        else:
            config["token_source"] = "env:MLIS_TOKEN"

    config_path = output_dir / "config.json"
    config_path.write_text(json.dumps(config, indent=2))

    if source_type == "adapter":
        template_path = settings.batch_inference_adapter_job_template_path
    else:
        template_path = settings.batch_inference_endpoint_job_template_path
    template_text = template_path.read_text()

    subs = {
        "RUN_ID": run_id,
        "JOB_NAME": name,
        "CONFIG_PATH": str(config_path),
        "SOURCE_TYPE": source_type,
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
        raise RuntimeError(f"Failed to create batch inference Job {name}: {e}") from e

    log.info("Launched batch inference Job %s (source=%s, n_prompts=%d)",
             name, source_type, len(prompts))

    return BatchInferenceLaunchResponse(
        ok=True,
        run_id=run_id,
        job_name=name,
        source_type=source_type,
        n_prompts=len(prompts),
        output_dir=str(output_dir),
    )


def get_batch_inference_state(settings: Settings, run_id: str) -> BatchInferenceStatusResponse:
    """Poll K8s for Job status."""
    _ensure_k8s_loaded()
    batch = client.BatchV1Api()
    job_name = _job_name(run_id)

    try:
        job = batch.read_namespaced_job(
            name=job_name, namespace=settings.job_template.namespace,
        )
    except ApiException as e:
        if e.status == 404:
            return BatchInferenceStatusResponse(
                ok=False, run_id=run_id, state="unknown",
                message=f"Job {job_name} not found",
            )
        return BatchInferenceStatusResponse(
            ok=False, run_id=run_id, state="unknown", message=str(e),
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

    n_completed = None
    n_total = None
    summary_file = settings.workspace_dir / "batch_inference" / run_id / "summary.json"
    if summary_file.exists():
        try:
            summary = json.loads(summary_file.read_text())
            n_completed = summary.get("n_completed")
            n_total = summary.get("n_prompts")
        except (OSError, json.JSONDecodeError):
            pass

    return BatchInferenceStatusResponse(
        ok=state != "unknown",
        run_id=run_id,
        state=state,
        message=message,
        n_completed=n_completed,
        n_total=n_total,
    )


def read_batch_inference_results(
    settings: Settings, run_id: str,
) -> BatchInferenceResultsResponse:
    """Read outputs.jsonl and summary.json from a completed run."""
    output_dir = settings.workspace_dir / "batch_inference" / run_id
    outputs_file = output_dir / "outputs.jsonl"
    summary_file = output_dir / "summary.json"

    if not outputs_file.exists():
        return BatchInferenceResultsResponse(
            ok=False, run_id=run_id,
            error=f"Outputs file not found: {outputs_file}",
        )

    outputs: list[BatchInferenceOutput] = []
    try:
        for line in outputs_file.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            outputs.append(BatchInferenceOutput(
                id=d.get("id", "?"),
                prompt=d.get("prompt", ""),
                response=d.get("response", ""),
                reasoning=d.get("reasoning"),
                finish_reason=d.get("finish_reason", ""),
                prompt_tokens=d.get("prompt_tokens"),
                completion_tokens=d.get("completion_tokens"),
            ))
    except (OSError, json.JSONDecodeError) as e:
        return BatchInferenceResultsResponse(
            ok=False, run_id=run_id,
            error=f"Failed to read outputs: {e}",
        )

    summary: dict = {}
    if summary_file.exists():
        try:
            summary = json.loads(summary_file.read_text())
        except (OSError, json.JSONDecodeError):
            pass

    return BatchInferenceResultsResponse(
        ok=True,
        run_id=run_id,
        source_type=summary.get("source_type", "unknown"),
        n_prompts=len(outputs),
        n_ok=sum(1 for o in outputs if o.finish_reason == "stop"),
        n_truncated=sum(1 for o in outputs if o.finish_reason == "length"),
        outputs=outputs,
        elapsed_seconds=summary.get("elapsed_seconds"),
        artifacts={
            "outputs_jsonl": str(outputs_file),
            "summary_json": str(summary_file),
        },
    )
