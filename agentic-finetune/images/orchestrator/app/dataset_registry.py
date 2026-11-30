"""Custom dataset registration (0.4.0).

Lets a customer bring their own training data via chat. The framework:
  1. Accepts the file inline (Pattern A: `content` argument, up to 10MB)
     — Pattern B (S3 fetch) is deferred to 0.4.1
  2. Validates it parses as JSON and matches Alpaca or ShareGPT shape
  3. Writes the file to /workspace/data/custom/<name>.json
  4. Appends an entry to /workspace/data/dataset_info.json — the same
     file LlamaFactory reads to discover datasets, and the same file
     the existing list_datasets tool reads
  5. Tracks a separate custom registry at /workspace/data/custom/registry.json
     so deregister knows which entries are custom (removable) vs built-in

Design rationale for the unified dataset_info.json:
  Because the register/deregister flow writes to the same file LlamaFactory
  reads, launch_training(dataset="<custom-name>") works with no further
  wiring. The existing training Job template passes `dataset_dir: /workspace/data`
  to LlamaFactory, which then finds custom entries alongside built-ins.

Format handling:
  - Alpaca:   record has `instruction` (str) and `output` (str), optional `input`
  - ShareGPT: record has `conversations` (list of dicts with from+value),
              plus optional `system` and `tools` fields (xLAM-sharegpt convention)
  Framework auto-detects from the first record. If both fields are present
  in a record, alpaca wins (since it's more specific to instruction-tuning).

  For sharegpt datasets with optional `system` and `tools` fields, the
  dataset_info.json entry auto-includes column mappings for those fields.
  This is important for tool-calling datasets like Beryex/xlam-function-calling-60k-sharegpt:
  without the `tools` mapping, LlamaFactory would train the model to
  reproduce answers without knowing which tools were available.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("orchestrator.dataset_registry")


# Max bytes accepted via the inline content path. 10MB comfortably holds
# ~3000 xLAM-shaped sharegpt records. Larger datasets go via Pattern B
# (source_uri from MinIO) or via pre-staging on the PVC.
MAX_INLINE_BYTES = 10 * 1024 * 1024

# Max bytes accepted via the source_uri path (0.4.1+). Higher than inline
# because MinIO transfers are efficient and we're not routing bytes
# through the chat context. Bumped from 100MB → 500MB in 0.4.2 to fit
# the full Salesforce/xLAM-function-calling-60k dataset (~180MB), giving
# customers room to register the full corpus once and then subset via
# dataset_prep's n_samples parameter.
MAX_S3_BYTES = 500 * 1024 * 1024

# K8s-style name validation — same alphabet as our other aliases (registered
# models, deployments). Alnum, dash, underscore; 1-64 chars.
_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


# --- xLAM auto-transform (0.4.2) ---
#
# Some sharegpt-format datasets (notably Salesforce/xLAM-function-calling and its
# derivatives) use `function_call` as the assistant role. LlamaFactory's SFT
# converter rejects this shape: `_prompt` and `_response` come out empty, every
# example gets dropped, and training aborts with "Cannot find valid samples".
#
# The proven workaround — validated with real Qwen2.5-3B training runs — is to
# rewrite `function_call → gpt` in every conversation turn before writing to
# disk. The JSON tool-call content stays untouched; the model learns to emit
# JSON as raw text, which matches how tool-calling models are typically
# deployed (the inference-time harness parses tool calls from the model's
# text output).
#
# We apply this at registration time, and record it in the response so the
# agent can tell the customer transparently.


def _needs_xlam_transform(records: list[dict]) -> bool:
    """Detect xLAM-shape sharegpt: has function_call turns, has no gpt turns.

    Samples the first 100 records for speed. If a dataset is a mix of xLAM-shape
    and standard sharegpt records, we currently only transform if the first 100
    show the xLAM pattern — mixed datasets are rare enough that we don't
    complicate the design.
    """
    has_function_call = False
    has_gpt = False
    for record in records[:100]:
        for turn in record.get("conversations", []):
            role = turn.get("from")
            if role == "function_call":
                has_function_call = True
            elif role == "gpt":
                has_gpt = True
    return has_function_call and not has_gpt


def _apply_xlam_transform(records: list[dict]) -> int:
    """Rewrite `function_call → gpt` in every conversation turn. Returns count
    of turns transformed. Mutates the records list in place.
    """
    n = 0
    for record in records:
        for turn in record.get("conversations", []):
            if turn.get("from") == "function_call":
                turn["from"] = "gpt"
                n += 1
    return n


def _parse_source_uri(source_uri: str, default_bucket: str) -> tuple[str, str]:
    """Parse a MinIO reference into (bucket, key).

    Two accepted forms:
      s3://<bucket>/<key>   — bucket is explicit
      <bare-key>            — bucket defaults to the framework's configured
                              bucket (typically agentic-adapters)

    Rejects paths that would escape the bucket root (contain ..).
    """
    source_uri = source_uri.strip()
    if not source_uri:
        raise ValueError("source_uri is empty")

    if source_uri.startswith("s3://"):
        rest = source_uri[len("s3://"):]
        if "/" not in rest:
            raise ValueError(
                f"source_uri {source_uri!r} is malformed. "
                "Expected s3://<bucket>/<key> — no key found after bucket."
            )
        bucket, _, key = rest.partition("/")
        if not bucket:
            raise ValueError(
                f"source_uri {source_uri!r} has an empty bucket segment"
            )
    else:
        bucket = default_bucket
        key = source_uri

    if not key:
        raise ValueError(f"source_uri {source_uri!r} has an empty key")
    if ".." in key.split("/"):
        raise ValueError(
            f"source_uri {source_uri!r} contains '..' path segments (rejected for safety)"
        )
    return bucket, key


def _fetch_from_s3(source_uri: str) -> str:
    """Fetch the JSON body from MinIO. Returns decoded UTF-8 string.

    Uses the same S3Credentials pattern as s3_export.py — reads env vars
    fresh each call so credential rotation doesn't need a pod restart.

    Errors are ValueError (client error, becomes 400) for expected cases
    like missing key or malformed URI, RuntimeError (becomes 500) for
    credential/config problems, and IOError for cap violations.
    """
    # Deferred import — avoids requiring boto3 at module load time if
    # someone only uses Pattern A
    import boto3
    from botocore.exceptions import ClientError
    from .s3_export import S3Credentials

    creds = S3Credentials.from_env()  # raises RuntimeError → 500 with fix-hint
    bucket, key = _parse_source_uri(source_uri, default_bucket=creds.bucket)

    client = boto3.client(
        "s3",
        endpoint_url=creds.endpoint,
        aws_access_key_id=creds.access_key,
        aws_secret_access_key=creds.secret_key,
        config=boto3.session.Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )

    # Check size before downloading — reject over-cap files upfront
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404"):
            raise ValueError(
                f"source_uri {source_uri!r}: object not found at "
                f"bucket={bucket!r} key={key!r}. Check that the file has "
                f"been uploaded to MinIO."
            ) from e
        if code in ("NoSuchBucket",):
            raise ValueError(
                f"source_uri {source_uri!r}: bucket {bucket!r} does not exist"
            ) from e
        if code in ("AccessDenied", "403"):
            raise ValueError(
                f"source_uri {source_uri!r}: access denied. "
                f"Check that the minio-credentials Secret has permission "
                f"to read from bucket {bucket!r}."
            ) from e
        raise RuntimeError(f"S3 head_object failed: {e}") from e

    content_length = int(head.get("ContentLength", 0))
    if content_length > MAX_S3_BYTES:
        raise ValueError(
            f"source_uri {source_uri!r} is {content_length} bytes; "
            f"the S3 upload cap is {MAX_S3_BYTES} bytes (100MB). "
            f"For larger datasets, pre-stage the file on the workspace PVC "
            f"and manually edit dataset_info.json."
        )
    if content_length == 0:
        raise ValueError(f"source_uri {source_uri!r}: object is empty")

    log.info("Fetching s3://%s/%s (%d bytes) for dataset registration",
             bucket, key, content_length)
    try:
        obj = client.get_object(Bucket=bucket, Key=key)
        body_bytes = obj["Body"].read()
    except ClientError as e:
        raise RuntimeError(f"S3 get_object failed: {e}") from e

    try:
        return body_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(
            f"source_uri {source_uri!r}: content is not valid UTF-8 "
            f"(dataset files must be UTF-8 JSON): {e}"
        ) from e


@dataclass(frozen=True)
class ValidatedDataset:
    """Result of parse + format-detect + validate."""
    records: list[dict]
    format: str  # "alpaca" | "sharegpt"
    first_record: dict


def _validate_name(name: str, workspace_dir: Path) -> None:
    """Reject bad names before writing anything to disk.

    Errors are ValueError with human-readable messages so the API layer can
    return them verbatim as 400 responses.
    """
    if not name:
        raise ValueError("name is required")
    if not _NAME_RE.match(name):
        raise ValueError(
            f"name {name!r} is invalid. Must match {_NAME_RE.pattern} — "
            "alphanumeric with dashes/underscores, up to 64 chars."
        )
    # Check for collision with built-in LF datasets. We compare against
    # dataset_info.json entries that AREN'T in our custom registry.
    dataset_info = _load_dataset_info(workspace_dir)
    custom_registry = _load_custom_registry(workspace_dir)
    if name in dataset_info and name not in custom_registry:
        raise ValueError(
            f"name {name!r} is a built-in LlamaFactory dataset. "
            "Pick a different name."
        )
    if name in custom_registry:
        raise ValueError(
            f"name {name!r} is already registered as a custom dataset. "
            f"Call deregister_dataset({name!r}) first if you want to replace it."
        )


def _parse_and_detect(content: str) -> ValidatedDataset:
    """Parse the JSON content and figure out which format it is.

    Does NOT enforce a size cap — size limits are enforced at the source-of-
    input boundary (inline vs S3), because they differ:
      - Inline content: 10MB cap, enforced in register_dataset() before this call
      - S3 content:     500MB cap, enforced in _fetch_from_s3() before this call

    Prior to 0.4.3 this function had an unconditional 10MB check that
    incorrectly rejected S3-sourced content over 10MB — the same content
    that _fetch_from_s3 had just approved under its 500MB cap.

    Errors are ValueError; caller converts to 400.
    """
    try:
        records = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"content is not valid JSON: {e}") from e
    if not isinstance(records, list):
        raise ValueError(
            f"content must be a JSON array of records, got {type(records).__name__}"
        )
    if not records:
        raise ValueError("dataset is empty (zero records)")
    first = records[0]
    if not isinstance(first, dict):
        raise ValueError(
            f"records must be objects; first record is {type(first).__name__}"
        )
    # 0.5.0: classification (Jev-style decision-model) detection. Checked
    # first because its signature is the most specific — requires all three
    # of state/questions/gold and a valid question type. Can't be confused
    # with alpaca or sharegpt.
    if _detect_classification_shape(first):
        return ValidatedDataset(records=records, format="classification", first_record=first)
    # Alpaca detection wins if both signals present — it's the more common
    # instruction-tuning shape.
    if "instruction" in first and "output" in first:
        return ValidatedDataset(records=records, format="alpaca", first_record=first)
    if "conversations" in first and isinstance(first["conversations"], list):
        return ValidatedDataset(records=records, format="sharegpt", first_record=first)
    raise ValueError(
        "records don't match Alpaca, ShareGPT, or Classification format. Expected one of:\n"
        "  Alpaca:         [{\"instruction\": \"...\", \"input\": \"...\" (optional), "
        "\"output\": \"...\"}, ...]\n"
        "  ShareGPT:       [{\"conversations\": [{\"from\": \"human\", \"value\": \"...\"}, "
        "{\"from\": \"gpt\", \"value\": \"...\"}]}, ...]\n"
        "  Classification: [{\"state\": \"...\", \"questions\": {\"<q>\": {\"type\": \"choice\", "
        "\"instructions\": \"...\", \"criteria\": {\"<label>\": \"...\"}}}, "
        "\"gold\": {\"<q>\": \"<label>\"}}, ...]\n"
        f"First record has keys: {list(first.keys())}"
    )


# --- Classification (Jev-style) format detection (0.5.0) -----------------------
#
# Classification datasets use Unsloth's FastDecisionModel row shape:
#   {state, questions, gold}
# where `questions` carries one or more decision points, each with a type
# ("choice", "score", or "noul"), instructions, and (for "choice") a criteria
# dict mapping each option label to its description.
#
# Validated against installed unsloth.models.decision in 2026.10.9 — the
# shape passes Unsloth's own canonical_row() without error.

CLASSIFICATION_REQUIRED_KEYS = {"state", "questions", "gold"}
CLASSIFICATION_QUESTION_TYPES = {"choice", "score", "noul"}


def _detect_classification_shape(first_record: dict) -> bool:
    """Does the first record match Unsloth's decision-model row shape?

    Requires:
      state     — non-empty str (the input to classify)
      questions — non-empty dict (at least one question with a valid type)
      gold      — non-empty dict (the correct answers)
    """
    if not CLASSIFICATION_REQUIRED_KEYS.issubset(first_record):
        return False
    state = first_record.get("state")
    questions = first_record.get("questions")
    gold = first_record.get("gold")
    if not isinstance(state, str) or not state:
        return False
    if not isinstance(questions, dict) or not questions:
        return False
    if not isinstance(gold, dict) or not gold:
        return False
    # At least one question must have a recognized type.
    for q in questions.values():
        if isinstance(q, dict) and q.get("type") in CLASSIFICATION_QUESTION_TYPES:
            return True
    return False


def _classification_metadata(first_record: dict) -> dict:
    """Extract metadata from the first classification record for reporting.

    Returns a dict with:
      question_names: list of question keys
      question_types: dict of question name -> type
      class_names:    for each "choice" question, its criteria keys (in order)
      num_classes:    for single-question "choice" datasets, len(criteria) —
                      the most common case; None for multi-question or
                      non-choice datasets
    """
    questions = first_record.get("questions", {})
    question_names = list(questions.keys())
    question_types = {name: q.get("type") for name, q in questions.items() if isinstance(q, dict)}
    class_names: dict[str, list[str]] = {}
    for name, q in questions.items():
        if isinstance(q, dict) and q.get("type") == "choice":
            criteria = q.get("criteria", {})
            if isinstance(criteria, dict):
                class_names[name] = list(criteria.keys())
    num_classes: Optional[int] = None
    if len(question_names) == 1 and question_names[0] in class_names:
        num_classes = len(class_names[question_names[0]])
    return {
        "question_names": question_names,
        "question_types": question_types,
        "class_names": class_names,
        "num_classes": num_classes,
    }


def _dataset_info_entry(
    name: str, filename: str, format: str, first_record: dict,
) -> dict:
    """Build the LlamaFactory dataset_info.json entry for a registered dataset.

    Auto-includes optional field mappings when present in the source data:
      - alpaca: `input` and `system` are optional
      - sharegpt: `system` and `tools` are optional — critical for tool-calling
        datasets like Beryex/xlam-function-calling-60k-sharegpt, where the
        `tools` field carries the JSON schema of available tools that the
        model must condition on
    """
    entry: dict = {
        "file_name": filename,
        "formatting": format,
    }
    if format == "alpaca":
        columns = {"prompt": "instruction", "response": "output"}
        if "input" in first_record:
            columns["query"] = "input"
        if "system" in first_record:
            columns["system"] = "system"
        entry["columns"] = columns
    elif format == "sharegpt":
        columns = {"messages": "conversations"}
        if "system" in first_record:
            columns["system"] = "system"
        if "tools" in first_record:
            columns["tools"] = "tools"
        entry["columns"] = columns
        # ShareGPT tag conventions — how LF interprets each turn's role field
        entry["tags"] = {
            "role_tag": "from",
            "content_tag": "value",
            "user_tag": "human",
            "assistant_tag": "gpt",
        }
    return entry


def _load_dataset_info(workspace_dir: Path) -> dict:
    """Read the shared dataset_info.json. Returns {} if missing."""
    path = workspace_dir / "data" / "dataset_info.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        log.warning("Failed to parse %s: %s", path, e)
        return {}


def _write_dataset_info(workspace_dir: Path, info: dict) -> None:
    path = workspace_dir / "data" / "dataset_info.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(info, indent=2, sort_keys=True))


def _load_custom_registry(workspace_dir: Path) -> dict:
    """Read the custom-datasets-only registry. Returns {} if missing.

    This tracks which entries in dataset_info.json came from register_dataset
    (and can be safely deregistered) versus which are LF built-ins (must not
    be touched).
    """
    path = workspace_dir / "data" / "custom" / "registry.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        log.warning("Failed to parse %s: %s", path, e)
        return {}


def _write_custom_registry(workspace_dir: Path, registry: dict) -> None:
    path = workspace_dir / "data" / "custom" / "registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, indent=2, sort_keys=True))


def register_dataset(
    workspace_dir: Path,
    name: str,
    content: Optional[str] = None,
    source_uri: Optional[str] = None,
) -> dict:
    """Register a customer-supplied dataset.

    Sources — exactly one required:
      content:    inline JSON string, ≤10MB (Pattern A, 0.4.0)
      source_uri: MinIO reference, ≤100MB (Pattern B, 0.4.1)
                  s3://<bucket>/<key> or bare <key> (bucket defaults to
                  the framework's configured bucket)

    Steps:
      1. Validate exactly one source provided
      2. Validate name (regex, no collision with built-in or existing custom)
      3. Resolve content: use inline OR fetch from MinIO
      4. Parse content and auto-detect format
      5. Write the dataset file to /workspace/data/custom/<name>.json
      6. Append to /workspace/data/dataset_info.json (LF discovery)
      7. Append to /workspace/data/custom/registry.json (our provenance tracking)

    Returns a dict shaped like RegisterDatasetResponse.
    Raises ValueError on validation failure (caller returns 400).
    Raises RuntimeError on infrastructure failure (caller returns 500).
    Raises OSError on file-write failure (caller returns 500).
    """
    # Discriminated union — exactly one source
    if content is None and source_uri is None:
        raise ValueError(
            "must provide exactly one of 'content' (inline JSON) or "
            "'source_uri' (s3://<bucket>/<key> or bare key in the default bucket)"
        )
    if content is not None and source_uri is not None:
        raise ValueError(
            "cannot provide both 'content' and 'source_uri'; pick one"
        )

    _validate_name(name, workspace_dir)

    # Resolve to a content string
    # Resolve to a content string. Enforce the source-appropriate size cap
    # at this boundary (see _parse_and_detect docstring for why size checks
    # live here rather than deep in parse). Prior to 0.4.3, the size check
    # was in _parse_and_detect and unconditionally used MAX_INLINE_BYTES,
    # which incorrectly rejected S3-sourced content over 10MB.
    if source_uri is not None:
        resolved_content = _fetch_from_s3(source_uri)  # own 500MB cap enforced there
        source_type = "s3"
        source_ref = source_uri
    else:
        resolved_content = content  # type: ignore[assignment]
        content_bytes = resolved_content.encode("utf-8")
        if len(content_bytes) > MAX_INLINE_BYTES:
            raise ValueError(
                f"inline content is {len(content_bytes)} bytes; the inline "
                f"cap is {MAX_INLINE_BYTES} bytes (~10MB). For larger "
                "datasets, upload to MinIO and pass source_uri instead — "
                "that path accepts up to 500MB."
            )
        source_type = "inline"
        source_ref = None

    validated = _parse_and_detect(resolved_content)

    # 0.4.2: xLAM auto-transform. Only applies to sharegpt — classification
    # datasets use their own row shape and don't touch LlamaFactory's converter.
    transform_applied: Optional[str] = None
    if validated.format == "sharegpt" and _needs_xlam_transform(validated.records):
        n_transformed = _apply_xlam_transform(validated.records)
        transform_applied = (
            f"xlam_function_call_to_gpt: rewrote {n_transformed} function_call "
            f"turns to gpt for LlamaFactory compatibility"
        )
        log.info("Detected xLAM-shape sharegpt for dataset %r; %s",
                 name, transform_applied)
        # Re-derive first_record in case the transform touched it
        validated = ValidatedDataset(
            records=validated.records,
            format=validated.format,
            first_record=validated.records[0],
        )

    # 0.5.0: classification datasets land in a separate directory and do NOT
    # get a LlamaFactory dataset_info.json entry (LF doesn't know about them).
    # They're consumed by the classification trainer Job directly via the
    # file path stored in the custom registry.
    if validated.format == "classification":
        classification_dir = workspace_dir / "data" / "classification"
        classification_dir.mkdir(parents=True, exist_ok=True)
        data_path = classification_dir / f"{name}.json"
        data_path.write_text(json.dumps(validated.records, indent=2))
        bytes_written = data_path.stat().st_size
        relative_filename = f"classification/{name}.json"

        registered_at = datetime.now(timezone.utc).isoformat()
        custom_registry = _load_custom_registry(workspace_dir)
        classification_metadata = _classification_metadata(validated.first_record)
        custom_registry[name] = {
            "format": validated.format,
            "training_type": "classification",
            "path": str(data_path),
            "relative_filename": relative_filename,
            "n_examples": len(validated.records),
            "bytes": bytes_written,
            "registered_at": registered_at,
            "source_type": source_type,
            "source_ref": source_ref,
            "transform_applied": None,
            "classification_metadata": classification_metadata,
        }
        _write_custom_registry(workspace_dir, custom_registry)

        log.info(
            "Registered classification dataset %r (%d examples, %d bytes, "
            "source=%s, questions=%s, num_classes=%s)",
            name, len(validated.records), bytes_written, source_type,
            classification_metadata["question_names"],
            classification_metadata["num_classes"],
        )

        return {
            "ok": True,
            "name": name,
            "format": "classification",
            "training_type": "classification",
            "n_examples": len(validated.records),
            "source": "custom",
            "path": str(data_path),
            "bytes": bytes_written,
            "registered_at": registered_at,
            "source_type": source_type,
            "transform_applied": None,
            "classification_metadata": classification_metadata,
        }

    # SFT path (alpaca / sharegpt) — unchanged from 0.4.3
    custom_dir = workspace_dir / "data" / "custom"
    custom_dir.mkdir(parents=True, exist_ok=True)
    data_path = custom_dir / f"{name}.json"
    data_path.write_text(json.dumps(validated.records, indent=2))
    bytes_written = data_path.stat().st_size

    relative_filename = f"custom/{name}.json"
    entry = _dataset_info_entry(
        name, relative_filename, validated.format, validated.first_record,
    )

    dataset_info = _load_dataset_info(workspace_dir)
    dataset_info[name] = entry
    _write_dataset_info(workspace_dir, dataset_info)

    registered_at = datetime.now(timezone.utc).isoformat()
    custom_registry = _load_custom_registry(workspace_dir)
    custom_registry[name] = {
        "format": validated.format,
        "training_type": "sft",
        "path": str(data_path),
        "relative_filename": relative_filename,
        "n_examples": len(validated.records),
        "bytes": bytes_written,
        "registered_at": registered_at,
        "source_type": source_type,
        "source_ref": source_ref,
        "transform_applied": transform_applied,
    }
    _write_custom_registry(workspace_dir, custom_registry)

    log.info("Registered custom dataset %r (%s, %d examples, %d bytes, source=%s)",
             name, validated.format, len(validated.records), bytes_written, source_type)

    return {
        "ok": True,
        "name": name,
        "format": validated.format,
        "training_type": "sft",
        "n_examples": len(validated.records),
        "source": "custom",
        "path": str(data_path),
        "bytes": bytes_written,
        "registered_at": registered_at,
        "source_type": source_type,
        "transform_applied": transform_applied,
    }


def deregister_dataset(workspace_dir: Path, name: str) -> dict:
    """Remove a custom dataset.

    Refuses to touch built-in datasets. Removes:
      1. The entry from dataset_info.json
      2. The entry from custom registry
      3. The data file itself

    Returns a dict shaped like DeregisterDatasetResponse.
    Raises ValueError if the name is a built-in.
    Raises FileNotFoundError if the name isn't registered as custom.
    """
    custom_registry = _load_custom_registry(workspace_dir)
    dataset_info = _load_dataset_info(workspace_dir)

    if name not in custom_registry:
        # Distinguish "built-in, can't touch" from "no such dataset"
        if name in dataset_info:
            raise ValueError(
                f"name {name!r} is a built-in LlamaFactory dataset — "
                "cannot deregister. Only custom datasets registered via "
                "register_dataset can be removed."
            )
        raise FileNotFoundError(
            f"name {name!r} is not a registered custom dataset. "
            "Use list_datasets to see what's available."
        )

    entry = custom_registry[name]

    # Remove data file
    data_path = Path(entry["path"])
    file_existed = data_path.exists()
    if file_existed:
        data_path.unlink()

    # Remove from dataset_info.json
    dataset_info.pop(name, None)
    _write_dataset_info(workspace_dir, dataset_info)

    # Remove from custom registry
    custom_registry.pop(name, None)
    _write_custom_registry(workspace_dir, custom_registry)

    log.info("Deregistered custom dataset %r (file %s existed=%s)",
             name, data_path, file_existed)

    return {
        "ok": True,
        "name": name,
        "file_removed": file_existed,
        "path": str(data_path),
    }


def list_custom_names(workspace_dir: Path) -> set[str]:
    """Names of currently-registered custom datasets. Used by list_datasets
    to annotate each entry with source="custom" | "built-in"."""
    return set(_load_custom_registry(workspace_dir).keys())
