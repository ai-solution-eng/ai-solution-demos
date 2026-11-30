"""Custom evaluation — task-specific probe-set scoring for trained adapters.

Contrast with `eval.py`:
- eval.py reads LlamaFactory's in-training eval (perplexity on training data's
  held-out split). No new Job. No inference.
- custom_eval.py spawns a NEW K8s Job that loads the adapter, generates one
  response per probe in a probe set, scores each response, writes results
  to the workspace. Runs post-training as a separate step.

Bundled probe sets (0.2.3):
  instruction_following_basic   — 20 format-compliance probes
  tool_calling_basic            — 20 JSON tool-call formatting probes
  math_word_problems_basic      — 20 numeric-answer probes

Scorers:
  substring     — case-optional substring match
  regex         — Python re.fullmatch against `expected` pattern, optional flags="i"
  json_schema   — jsonschema.validate(parsed_response, expected_schema)
  numeric       — extract first numeric literal from response, compare with tolerance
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
from typing import Any, Optional

import yaml
from kubernetes import client
from kubernetes.client.rest import ApiException

from .jobs import _ensure_loaded as _ensure_k8s_loaded
from .models import RunCustomEvalResponse, ProbeResult
from .settings import Settings

log = logging.getLogger("orchestrator.custom_eval")

# ---- Constants ---------------------------------------------------------------------------------

# The three bundled sets. Any other probe_set argument returns a validation
# error. User-uploaded probe sets are deferred to 0.3.x.
BUNDLED_PROBE_SETS = frozenset({
    "instruction_following_basic",
    "tool_calling_basic",
    "math_word_problems_basic",
})


# ---- Probe loading -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    id: str
    prompt: str
    scorer: str
    expected: Any
    # Scorer-specific optional fields, kept as a dict so we can extend
    # without a schema change.
    extras: dict


def load_probe_set(workspace_dir: Path, probe_set: str) -> Optional[list[Probe]]:
    """Load a bundled probe set from /workspace/probes/<name>.jsonl.

    Returns None if the file is missing (i.e. probe set not seeded yet).
    Raises ValueError if any line is malformed.
    """
    path = workspace_dir / "probes" / f"{probe_set}.jsonl"
    if not path.exists():
        return None
    probes: list[Probe] = []
    for line_num, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}:{line_num}: not valid JSON: {e}") from e
        for req in ("id", "prompt", "scorer", "expected"):
            if req not in d:
                raise ValueError(
                    f"{path}:{line_num}: probe missing required field {req!r}"
                )
        extras = {k: v for k, v in d.items() if k not in ("id", "prompt", "scorer", "expected")}
        probes.append(Probe(
            id=d["id"], prompt=d["prompt"], scorer=d["scorer"],
            expected=d["expected"], extras=extras,
        ))
    return probes


# ---- Scorers -----------------------------------------------------------------------------------

# All scorers have the same shape: (response_text, expected, extras) -> (passed, reason).
# Kept pure and dependency-light so they can be tested against synthetic responses
# without a real model in the loop.


def score_substring(response: str, expected: str, extras: dict) -> tuple[bool, str]:
    case_sensitive = bool(extras.get("case_sensitive", False))
    if case_sensitive:
        passed = expected in response
    else:
        passed = expected.lower() in response.lower()
    reason = f"substring {'found' if passed else 'not found'}: {expected!r}"
    return passed, reason


def score_regex(response: str, expected: str, extras: dict) -> tuple[bool, str]:
    flags = 0
    flag_str = extras.get("flags", "")
    if "i" in flag_str:
        flags |= re.IGNORECASE
    if "m" in flag_str:
        flags |= re.MULTILINE
    if "s" in flag_str:
        flags |= re.DOTALL
    try:
        # We use fullmatch semantics anchored by the pattern's own ^...$
        # since our probes are written that way. If a probe omits anchors,
        # fullmatch still requires the whole string to match — that's the
        # convention we document.
        match = re.fullmatch(expected, response.strip(), flags)
    except re.error as e:
        return False, f"invalid regex pattern: {e}"
    passed = match is not None
    reason = f"regex {'matched' if passed else 'did not match'}: {expected!r}"
    return passed, reason


def score_json_schema(response: str, expected: dict, extras: dict) -> tuple[bool, str]:
    # Late import so orchestrator start-up doesn't hard-require jsonschema
    # if custom eval is never used. (Present in the LF image, but this
    # module also runs in the orchestrator container which is leaner.)
    try:
        from jsonschema import validate, ValidationError
    except ImportError:
        return False, "jsonschema library not available in this environment"

    # Extract the first JSON object from the response. Models often wrap
    # JSON in prose ("Sure! Here's the JSON: { ... }"), and being lenient
    # here is honest — the schema still gates correctness.
    parsed, extract_err = _extract_json_object(response)
    if parsed is None:
        return False, f"no valid JSON object in response ({extract_err})"

    try:
        validate(parsed, expected)
    except ValidationError as e:
        # Truncate the schema-error message for readability
        msg = str(e).split("\n")[0][:200]
        return False, f"schema violation: {msg}"
    return True, "schema validated"


def score_numeric(response: str, expected: float, extras: dict) -> tuple[bool, str]:
    tolerance = float(extras.get("tolerance", 0))
    # Extract the first numeric literal (int or float, optional sign).
    # Model responses like "The answer is 1081." should extract 1081.
    match = re.search(r"-?\d+(?:\.\d+)?", response)
    if match is None:
        return False, "no numeric value in response"
    try:
        got = float(match.group())
    except ValueError:
        return False, f"could not parse {match.group()!r} as number"
    if tolerance == 0:
        passed = got == float(expected)
    else:
        passed = abs(got - float(expected)) <= tolerance
    reason = (f"got {got}, expected {expected}"
              + (f" (tolerance ±{tolerance})" if tolerance else "")
              + (" — pass" if passed else " — fail"))
    return passed, reason


def _extract_json_object(text: str) -> tuple[Optional[dict], str]:
    """Try to extract the first JSON object from arbitrary text.

    Strategy: find the first '{', walk forward tracking brace depth,
    parse the balanced substring. Lenient by design — models often add
    prose around the JSON.
    """
    start = text.find("{")
    if start == -1:
        return None, "no '{' character found"
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start:i + 1]
                try:
                    return json.loads(candidate), ""
                except json.JSONDecodeError as e:
                    return None, f"JSON parse error: {e}"
    return None, "unbalanced braces"


SCORERS = {
    "substring": score_substring,
    "regex": score_regex,
    "json_schema": score_json_schema,
    "numeric": score_numeric,
}


def score_response(probe: Probe, response: str) -> tuple[bool, str]:
    """Route to the right scorer for a probe."""
    scorer_fn = SCORERS.get(probe.scorer)
    if scorer_fn is None:
        return False, f"unknown scorer {probe.scorer!r}"
    return scorer_fn(response, probe.expected, probe.extras)


# ---- Job launcher ------------------------------------------------------------------------------


def _new_eval_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{suffix}"


def _eval_job_name(eval_id: str) -> str:
    return f"ceval-{eval_id}"


def _derive_training_id(adapter: Path, workspace_dir: Path) -> str:
    """Derive a stable, filesystem-safe identifier for the training run.

    Convention: adapters produced by launch_training live at
    /workspace/jobs/<training_id>/output/. In that case the training_id is
    the parent's basename. For adapters at other paths (imported by hand,
    say) we fall back to the adapter's own basename, still deterministic
    per adapter.
    """
    jobs_dir = workspace_dir / "jobs"
    try:
        # If adapter is /workspace/jobs/<training_id>/output/, its parent is
        # /workspace/jobs/<training_id>/ — that name is our training_id.
        adapter_resolved = adapter.resolve()
        if adapter_resolved.parent.parent == jobs_dir.resolve():
            return adapter_resolved.parent.name
    except (OSError, ValueError):
        pass
    return adapter.name or "unknown"


def launch_custom_eval(
    settings: Settings,
    adapter_path: str,
    probe_set: str,
    max_new_tokens: int = 128,
) -> tuple[str, str, Path]:
    """Create the custom-eval K8s Job. Returns (eval_id, job_name, output_dir).

    Validates that (a) probe_set is one of the bundled sets, (b) the probe
    file exists on the workspace, and (c) the adapter path exists.
    """
    if probe_set not in BUNDLED_PROBE_SETS:
        raise ValueError(
            f"Unknown probe set {probe_set!r}. Bundled sets: "
            f"{sorted(BUNDLED_PROBE_SETS)}"
        )
    probes = load_probe_set(settings.workspace_dir, probe_set)
    if probes is None:
        raise ValueError(
            f"Probe set {probe_set!r} not seeded on workspace. Expected file: "
            f"/workspace/probes/{probe_set}.jsonl"
        )
    adapter = Path(adapter_path)
    if not adapter.exists():
        raise ValueError(f"adapter_path does not exist: {adapter_path}")

    eval_id = _new_eval_id()
    name = _eval_job_name(eval_id)

    # Output lives at /workspace/custom_eval/<training_id>/<probe_set>/, NOT
    # inside the adapter's own output dir. Reason: the adapter directory is
    # created by the training Job pod (LlamaFactory image, runs as root), so
    # it's owned by root:root and the orchestrator (UID 1000) can't create
    # subdirectories in it. Placing eval results as a sibling of jobs/ keeps
    # the orchestrator as sole owner of everything it needs to write.
    #
    # training_id is derived from the adapter path convention:
    #   /workspace/jobs/<training_id>/output/  →  <training_id>
    # If the adapter isn't under /workspace/jobs/, we fall back to using the
    # adapter's own basename — still deterministic per adapter, still writable.
    training_id = _derive_training_id(adapter, settings.workspace_dir)
    output_dir = settings.workspace_dir / "custom_eval" / training_id / probe_set
    output_dir.mkdir(parents=True, exist_ok=True)

    # Rendered eval config: probe file path, adapter path, results path, config.
    # The eval Job container reads this instead of taking many args.
    config = {
        "adapter_path": str(adapter),
        "probe_set": probe_set,
        "probe_file": f"/workspace/probes/{probe_set}.jsonl",
        "results_file": str(output_dir / "results.jsonl"),
        "summary_file": str(output_dir / "summary.json"),
        "max_new_tokens": max_new_tokens,
        "eval_id": eval_id,
    }
    config_path = output_dir / "config.json"
    config_path.write_text(json.dumps(config, indent=2))

    # Render the K8s Job manifest from the ConfigMap-mounted template.
    # Same substitution pattern as jobs.py — keeps orchestrator code short
    # and puts the K8s specifics (image, GPU, mounts, proxy env) in one place.
    template_text = settings.custom_eval_job_template_path.read_text()
    subs = {
        "EVAL_ID": eval_id,
        "JOB_NAME": name,
        "PROBE_SET": probe_set,
        "CONFIG_PATH": str(config_path),
    }
    rendered_yaml = _substitute(template_text, subs)
    manifest = yaml.safe_load(rendered_yaml)

    # Ensure the kubernetes client is configured. Training endpoints do this
    # lazily via jobs._ensure_loaded(); custom eval endpoints must do the same,
    # or BatchV1Api() returns a client with no host set and the first API call
    # raises urllib3.LocationValueError instead of ApiException.
    _ensure_k8s_loaded()
    batch = client.BatchV1Api()
    try:
        batch.create_namespaced_job(
            namespace=settings.job_template.namespace,
            body=manifest,
        )
    except ApiException as e:
        raise RuntimeError(f"Failed to create custom eval Job {name}: {e}") from e

    log.info("Launched custom eval Job %s (probes=%s, adapter=%s)",
             name, probe_set, adapter_path)
    return eval_id, name, output_dir


def _substitute(text: str, subs: dict[str, Any]) -> str:
    """Replace $((TOKEN)) in text with subs[TOKEN]. Same as jobs.py."""
    def repl(match: re.Match) -> str:
        key = match.group(1)
        if key not in subs:
            raise KeyError(f"Template token $(({key})) has no substitution value")
        return str(subs[key])
    result = re.sub(r"\$\(\(([A-Z_]+)\)\)", repl, text)
    # Detect unfilled tokens (safety net — the repl above should have caught them)
    leftover = re.findall(r"\$\(\(([A-Z_]+)\)\)", result)
    if leftover:
        raise KeyError(f"Unfilled template tokens: {leftover}")
    return result


# ---- Result reader -----------------------------------------------------------------------------


def read_custom_eval_results(
    output_dir: Path,
    adapter_path: str,
    probe_set: str,
) -> RunCustomEvalResponse:
    """Read results.jsonl + summary.json from a completed eval Job."""
    results_file = output_dir / "results.jsonl"
    summary_file = output_dir / "summary.json"

    if not results_file.exists():
        return RunCustomEvalResponse(
            ok=False,
            adapter_path=adapter_path,
            probe_set=probe_set,
            error=f"Results file not found: {results_file}",
        )

    per_probe: list[ProbeResult] = []
    try:
        for line in results_file.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            per_probe.append(ProbeResult(
                id=d.get("id", "?"),
                prompt=d.get("prompt", ""),
                expected=d.get("expected"),
                actual=d.get("actual", ""),
                passed=bool(d.get("passed", False)),
                score_reason=d.get("score_reason", ""),
            ))
    except (OSError, json.JSONDecodeError) as e:
        return RunCustomEvalResponse(
            ok=False,
            adapter_path=adapter_path,
            probe_set=probe_set,
            error=f"Failed to read results: {e}",
        )

    n_probes = len(per_probe)
    n_passed = sum(1 for r in per_probe if r.passed)
    pass_rate = (n_passed / n_probes) if n_probes > 0 else 0.0

    artifacts = {}
    if results_file.exists():
        artifacts["results_jsonl"] = str(results_file)
    if summary_file.exists():
        artifacts["summary_json"] = str(summary_file)

    return RunCustomEvalResponse(
        ok=True,
        adapter_path=adapter_path,
        probe_set=probe_set,
        n_probes=n_probes,
        n_passed=n_passed,
        pass_rate=pass_rate,
        per_probe=per_probe,
        artifacts=artifacts,
    )


# ---- Job status --------------------------------------------------------------------------------


def get_custom_eval_job_state(settings: Settings, job_name: str) -> tuple[str, Optional[str]]:
    """Poll K8s for eval Job status. Returns (state, error_message)."""
    _ensure_k8s_loaded()
    batch = client.BatchV1Api()
    try:
        job = batch.read_namespaced_job(
            name=job_name, namespace=settings.job_template.namespace,
        )
    except ApiException as e:
        if e.status == 404:
            return ("unknown", f"Job {job_name} not found")
        return ("unknown", str(e))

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
