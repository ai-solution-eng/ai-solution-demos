"""0.6.0: Latency benchmark for the guardrail-vs-LLM demo.

Fires the same probe set at two /v1/chat/completions endpoints (typically
a classifier served by caovd/agentic-finetune-classifier-server, and an
LLM served via MLIS), measures p50/p99 latency + accuracy on each, and
emits the comparison table. In-orchestrator async — no K8s Job spawn,
no mcpo timeout concerns, returns within ~60-90s on a 20-probe set.

Design decisions:
  * Both endpoints are hit via /v1/chat/completions so the wire format
    is identical and the latency comparison is apples-to-apples.
  * Concurrency defaults to 1 (sequential) because what we're measuring
    is single-request latency, not throughput. Stress-test mode is a
    separate consideration (not in 0.6.0 scope).
  * Warmup discards the first N requests from the timing stats —
    excludes first-call JIT compile for the classifier and first-token
    warm-up for the LLM.
  * Verdict extraction from LLM responses uses case-insensitive substring
    matching against the probe set's class names. If the LLM returns
    verbose chain-of-thought, we scan for the first class mentioned,
    otherwise mark the sample "unknown" (counts as wrong for accuracy).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import statistics
import time
from pathlib import Path
from typing import Any, Optional

import httpx

log = logging.getLogger("orchestrator.bench")


# Cost model — H200 wall-clock conversion.
# ~$2/hr street rate; 1M calls → GPU-hours ∝ p50 latency.
# Not pricing, but a defensible utilization-based cost proxy.
_H200_HOURLY_USD = 2.00


async def _hit_one(
    client: httpx.AsyncClient,
    url: str,
    state: str,
    model_name: str,
    headers: dict[str, str],
    timeout_s: float,
) -> dict[str, Any]:
    """One OpenAI-compat classification call. Returns timing + extracted content."""
    body = {
        "model": model_name,
        "messages": [{"role": "user", "content": state}],
        "temperature": 0.0,
        "max_tokens": 32,  # short answer; LLM-as-judge shouldn't be chatty
    }
    t0 = time.perf_counter()
    try:
        r = await client.post(url, json=body, headers=headers, timeout=timeout_s)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if r.status_code >= 400:
            return {"ok": False, "latency_ms": latency_ms,
                    "error": f"HTTP {r.status_code}: {r.text[:200]}"}
        data = r.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        # Also check for classifier-specific headers (ignored for LLM responses).
        confidence = r.headers.get("x-classifier-confidence")
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "content": content,
            "confidence": float(confidence) if confidence else None,
        }
    except (httpx.HTTPError, asyncio.TimeoutError) as e:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return {"ok": False, "latency_ms": latency_ms,
                "error": f"{type(e).__name__}: {e}"}


def _extract_verdict(content: str, class_names: list[str]) -> str:
    """Case-insensitive first-match verdict extraction from an LLM response.

    Prefers the earliest mention. For `['grounded', 'partially_grounded',
    'hallucinated']` and a response like "I think this is partially_grounded
    because...", returns "partially_grounded" (not "grounded", which appears
    earlier alphabetically — we match by position in the content string).
    """
    if not content:
        return "unknown"
    lower = content.lower()
    # Find each class's first position (or -1); pick the earliest-seen class.
    best = (float("inf"), "unknown")
    for cls in class_names:
        pos = lower.find(cls.lower())
        if pos >= 0 and pos < best[0]:
            best = (pos, cls)
    return best[1]


async def _bench_one_endpoint(
    url: str,
    model_name: str,
    probes: list[dict[str, Any]],
    class_names: list[str],
    headers: dict[str, str],
    warmup: int,
    concurrency: int,
    timeout_s: float,
) -> dict[str, Any]:
    """Bench one endpoint against the probe list. Returns stats + per-probe records."""
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(verify=False) as client:
        # Warmup — fire the first probe N times, discard timing.
        if warmup > 0 and probes:
            warm_state = probes[0]["state"]
            for _ in range(warmup):
                await _hit_one(client, url, warm_state, model_name, headers, timeout_s)

        # Measured phase
        async def _run(probe: dict) -> dict:
            async with sem:
                res = await _hit_one(client, url, probe["state"],
                                     model_name, headers, timeout_s)
                res["gold"] = probe.get("gold", {}).get("verdict", "unknown")
                res["predicted"] = _extract_verdict(
                    res.get("content", ""), class_names
                ) if res.get("ok") else "unknown"
                return res

        tasks = [_run(p) for p in probes]
        records = await asyncio.gather(*tasks)

    ok_records = [r for r in records if r["ok"]]
    latencies = [r["latency_ms"] for r in ok_records]
    n_ok = len(ok_records)
    n_total = len(records)
    n_correct = sum(1 for r in ok_records if r["predicted"] == r["gold"])

    def _pct(xs, q):
        if not xs:
            return None
        s = sorted(xs)
        k = (len(s) - 1) * q
        f = math.floor(k); c = math.ceil(k)
        if f == c:
            return s[int(k)]
        return s[f] + (s[c] - s[f]) * (k - f)

    p50 = _pct(latencies, 0.50)
    p99 = _pct(latencies, 0.99)
    mean = statistics.mean(latencies) if latencies else None
    accuracy = (n_correct / n_ok) if n_ok else 0.0
    # Cost proxy: p50 ms × 1M / 3,600,000 ms/hr × $/hr
    cost_per_1m = (p50 / 3_600_000.0) * _H200_HOURLY_USD * 1_000_000 if p50 else None

    return {
        "url": url,
        "model": model_name,
        "n_probes": n_total,
        "n_ok": n_ok,
        "n_errors": n_total - n_ok,
        "n_correct": n_correct,
        "accuracy": accuracy,
        "p50_latency_ms": p50,
        "p99_latency_ms": p99,
        "mean_latency_ms": mean,
        "cost_per_1m_est_usd": cost_per_1m,
        "records": records,  # per-probe detail; agent may trim before returning
    }


def _load_probe_set(workspace_dir: Path, probe_set: str) -> tuple[list[dict], list[str]]:
    """Load the probe set + its class names.

    Probe sets ship in the agentic-finetune-classification-probes ConfigMap,
    mounted at /etc/classification-probes/<name>.json on the orchestrator
    Pod (via the chart). Each probe file is a JSON list of the same
    {state, questions, gold} rows the classifier training uses.
    """
    paths = [
        Path(f"/etc/classification-probes/{probe_set}.json"),
        workspace_dir / "classification_probes" / f"{probe_set}.json",
    ]
    probes = None
    for p in paths:
        if p.exists():
            probes = json.loads(p.read_text())
            break
    if probes is None:
        raise ValueError(
            f"probe_set {probe_set!r} not found. Looked in: {[str(p) for p in paths]}"
        )
    if not isinstance(probes, list) or not probes:
        raise ValueError(f"probe_set {probe_set!r} is empty or not a list")

    # Derive class names from the first probe's questions.criteria. All
    # probes in a set share the same question schema by construction.
    first = probes[0]
    questions = first.get("questions") or {}
    if not questions:
        raise ValueError(f"probe_set {probe_set!r} first record has no questions")
    q0 = next(iter(questions.values()))
    class_names = list((q0.get("criteria") or {}).keys())
    if not class_names:
        raise ValueError(f"probe_set {probe_set!r} question has no criteria")
    return probes, class_names


def _read_token_from_secret(secret_name: str, namespace: str) -> Optional[str]:
    """Pull a bearer token out of a K8s Secret in the orchestrator's namespace.

    Secret shape: a single key `token` whose value is the raw Bearer token.
    Returns None if the Secret or key is missing — caller treats that as
    "no auth" (compatible with endpoints that don't require auth).
    """
    try:
        from kubernetes import client, config as kconfig
    except ImportError:
        log.warning("kubernetes client not installed; skipping token lookup")
        return None
    try:
        kconfig.load_incluster_config()
    except Exception:
        try:
            kconfig.load_kube_config()
        except Exception:
            log.warning("no k8s config available; skipping token lookup")
            return None

    v1 = client.CoreV1Api()
    try:
        secret = v1.read_namespaced_secret(name=secret_name, namespace=namespace)
    except Exception as e:
        log.warning(f"could not read Secret {secret_name!r}: {e}")
        return None
    data = secret.data or {}
    for key in ("token", "api-key", "bearer"):
        if key in data:
            import base64
            return base64.b64decode(data[key]).decode("utf-8").strip()
    log.warning(f"Secret {secret_name!r} has no token/api-key/bearer key")
    return None


def _trim_records(records: list[dict], max_detail: int = 20) -> list[dict]:
    """Strip verbose fields and cap list length for the API response."""
    out = []
    for r in records[:max_detail]:
        out.append({
            "ok": r.get("ok"),
            "latency_ms": round(r.get("latency_ms", 0), 2),
            "predicted": r.get("predicted"),
            "gold": r.get("gold"),
            "error": r.get("error"),
        })
    return out


async def run_latency_bench(
    workspace_dir: Path,
    namespace: str,
    *,
    probe_set: str,
    classifier_url: str,
    classifier_model: str,
    judge_llm_url: str,
    judge_llm_model: str,
    judge_token_secret_name: Optional[str] = None,
    classifier_token_secret_name: Optional[str] = None,
    concurrency: int = 1,
    warmup: int = 3,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Run the comparison bench end-to-end.

    Returns a dict with `classifier`, `judge_llm`, and `delta` keys plus
    metadata. See the MCP tool docstring for the exact shape.

    0.6.0-fix3: Added classifier_token_secret_name. MLIS enforces JWT
    on Packaged Model routes by default (both external and in-cluster),
    so the classifier endpoint needs the same bearer-token plumbing the
    judge endpoint has. Both params read from K8s Secrets in the
    orchestrator's namespace; either or both may be omitted.
    """
    probes, class_names = _load_probe_set(workspace_dir, probe_set)

    base_headers = {"Content-Type": "application/json"}
    judge_headers = dict(base_headers)
    if judge_token_secret_name:
        token = _read_token_from_secret(judge_token_secret_name, namespace)
        if token:
            judge_headers["Authorization"] = f"Bearer {token}"

    classifier_headers = dict(base_headers)
    if classifier_token_secret_name:
        token = _read_token_from_secret(classifier_token_secret_name, namespace)
        if token:
            classifier_headers["Authorization"] = f"Bearer {token}"

    log.info(
        f"bench: probe_set={probe_set!r} n_probes={len(probes)} "
        f"classes={class_names} concurrency={concurrency} warmup={warmup}"
    )

    t0 = time.time()
    classifier_result, judge_result = await asyncio.gather(
        _bench_one_endpoint(
            url=classifier_url, model_name=classifier_model,
            probes=probes, class_names=class_names,
            headers=classifier_headers,
            warmup=warmup, concurrency=concurrency, timeout_s=timeout_s,
        ),
        _bench_one_endpoint(
            url=judge_llm_url, model_name=judge_llm_model,
            probes=probes, class_names=class_names,
            headers=judge_headers,
            warmup=warmup, concurrency=concurrency, timeout_s=timeout_s,
        ),
    )
    total_elapsed = time.time() - t0

    # Deltas (safe-divide)
    def _ratio(a, b):
        if a is None or b is None or b == 0:
            return None
        return b / a  # judge / classifier — "how many × faster is classifier"
    def _pp(a, b):
        if a is None or b is None:
            return None
        return (a - b) * 100

    delta = {
        "p50_classifier_x_faster_than_judge": _ratio(classifier_result["p50_latency_ms"],
                                                    judge_result["p50_latency_ms"]),
        "p99_classifier_x_faster_than_judge": _ratio(classifier_result["p99_latency_ms"],
                                                    judge_result["p99_latency_ms"]),
        "accuracy_pp_classifier_minus_judge": _pp(classifier_result["accuracy"],
                                                  judge_result["accuracy"]),
        "cost_judge_x_more_than_classifier": _ratio(classifier_result["cost_per_1m_est_usd"],
                                                    judge_result["cost_per_1m_est_usd"]),
    }

    # Trim records for the response
    classifier_result["records"] = _trim_records(classifier_result["records"])
    judge_result["records"] = _trim_records(judge_result["records"])

    return {
        "ok": True,
        "probe_set": probe_set,
        "n_probes": len(probes),
        "class_names": class_names,
        "concurrency": concurrency,
        "warmup": warmup,
        "total_elapsed_seconds": total_elapsed,
        "classifier": classifier_result,
        "judge_llm": judge_result,
        "delta": delta,
    }
