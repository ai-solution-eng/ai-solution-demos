"""LlamaFactory dataset discovery — reads data/dataset_info.json from the workspace.

LF's bundled datasets like alpaca_demo are registered there. We don't try to count
rows by reading the actual data files; the metadata in dataset_info.json is enough
for the agent to make a sensible choice.

This module also implements prepare_split: deterministic train/eval partitioning
that registers the two halves as new LF datasets so LlamaFactory's in-training
eval can use them via eval_dataset.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Optional

from .models import DatasetEntry


log = logging.getLogger("orchestrator.datasets")

_SPLIT_VERSION = 2   # bump if the split file format changes; 2 adds n_samples + eval_pct tracking

_HASH_BUCKETS = 10000   # 0.01% resolution; fine for any reasonable eval_fraction


def _candidate_paths(workspace_dir: Path) -> list[Path]:
    """All the places LF might have stashed dataset_info.json.

    In the LF image, it's at /app/data/dataset_info.json. We also accept it being
    copied or symlinked into the workspace at /workspace/data/dataset_info.json,
    which is what we'll do in the smoke test setup.
    """
    return [
        workspace_dir / "data" / "dataset_info.json",
        Path("/app/data/dataset_info.json"),
        Path("/workspace/dataset_info.json"),
    ]


def load_dataset_info(workspace_dir: Path) -> Optional[dict]:
    for p in _candidate_paths(workspace_dir):
        if p.exists():
            try:
                return json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                continue
    return None


def list_datasets(workspace_dir: Path) -> list[DatasetEntry]:
    info = load_dataset_info(workspace_dir)
    # 0.4.0: annotate each entry with source="custom" | "built-in" so the
    # agent can distinguish customer-registered datasets from LF's bundled
    # ones. 0.5.0: also annotate training_type so agent knows whether to
    # use launch_training (SFT) or launch_classification_training.
    # Import here to avoid circular import at module load time.
    from .dataset_registry import _load_custom_registry
    custom_registry = _load_custom_registry(workspace_dir)

    out: list[DatasetEntry] = []
    seen_names: set[str] = set()

    # LlamaFactory-known datasets (built-ins + SFT customs)
    for name, meta in (info or {}).items():
        if not isinstance(meta, dict):
            continue
        fmt = meta.get("formatting") or _infer_format_from_meta(meta)
        source = "custom" if name in custom_registry else "built-in"
        # Everything in dataset_info.json is SFT (classification datasets
        # don't get an entry there).
        out.append(DatasetEntry(
            name=name, n_rows=None, format=fmt, source=source,
            training_type="sft",
        ))
        seen_names.add(name)

    # 0.5.0: classification datasets live only in the custom registry
    # (never in dataset_info.json). Add them here.
    for name, entry in custom_registry.items():
        if name in seen_names:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("training_type") == "classification":
            out.append(DatasetEntry(
                name=name,
                n_rows=entry.get("n_examples"),
                format="classification",
                source="custom",
                training_type="classification",
            ))

    return out


def _infer_format_from_meta(meta: dict) -> Optional[str]:
    """Best-effort format inference if `formatting` isn't explicit."""
    if "columns" in meta:
        cols = meta["columns"]
        if isinstance(cols, dict):
            if "messages" in cols:
                return "sharegpt"
            if "prompt" in cols or "instruction" in cols:
                return "alpaca"
    return None


def dataset_exists(workspace_dir: Path, name: str) -> Optional[DatasetEntry]:
    for d in list_datasets(workspace_dir):
        if d.name == name:
            return d
    return None


# ---------- prepare_split -----------------------------------------------------------------------


def _writable_data_dir(workspace_dir: Path) -> Path:
    """Where on disk do we write the split files and the updated dataset_info.json.

    Always /workspace/data/. The LF image's /app/data is read-only and we never
    write there — we read it once at install time via the seed initContainer.
    """
    return workspace_dir / "data"


def _hash_partition(idx: int, name: str, seed: int) -> int:
    """Stable bucket assignment in [0, _HASH_BUCKETS).

    Hashing (name, idx, seed) means the partition is:
      - reproducible: same inputs always give the same partition
      - independent of dataset row ordering (unlike i % 10)
      - decoupled across datasets (alpaca_en_demo's split won't accidentally
        match alpaca_zh_demo's split just because both have the same indices)
    """
    key = f"{name}:{idx}:{seed}".encode()
    digest = hashlib.sha256(key).hexdigest()
    return int(digest[:8], 16) % _HASH_BUCKETS


def _is_eval(idx: int, name: str, seed: int, eval_fraction: float) -> bool:
    return _hash_partition(idx, name, seed) < int(eval_fraction * _HASH_BUCKETS)


def _split_meta_path(data_dir: Path, name: str) -> Path:
    """Sidecar file recording which (eval_fraction, seed) produced the current splits.

    Used for idempotency: if we're asked to prepare with the same parameters and
    this file already reflects those parameters, we no-op.
    """
    return data_dir / f"{name}_split.meta.json"


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON atomically: write to a uniquely-named tempfile, then rename.

    On NFS, atomic rename is reliable (POSIX guarantee). Concurrent callers may
    both end up writing — last writer wins — but since our writes are idempotent
    (same input → same output), the resulting file is correct either way.
    """
    tmp = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def _load_dataset_file(data_dir: Path, file_name: str) -> list:
    """Load an LF dataset file. Always a JSON array on disk."""
    p = data_dir / file_name
    if not p.exists():
        raise FileNotFoundError(f"dataset file {p} does not exist")
    rows = json.loads(p.read_text())
    if not isinstance(rows, list):
        raise ValueError(f"dataset file {p} is not a JSON array (got {type(rows).__name__})")
    return rows


def prepare_split(
    workspace_dir: Path,
    name: str,
    eval_fraction: float = 0.1,
    seed: int = 42,
    n_samples: Optional[int] = None,
    overwrite: bool = False,
) -> dict:
    """Idempotently partition a dataset into train/eval splits and register both
    halves as new LF datasets so LlamaFactory's in-training eval can use them.

    Args:
        workspace_dir: e.g. Path("/workspace")
        name: dataset name as registered in dataset_info.json (e.g. "alpaca_en_demo")
        eval_fraction: fraction held out for eval (default 0.1 → 10%)
        seed: stable seed for the hash-based partition (default 42)
        n_samples (0.4.2): if set, take the first N records of the source before
            splitting. Deterministic (same source + N → same subset). None means
            use all records. Useful for experimenting with training-set size on
            large registered datasets like the full xLAM-60k.
        overwrite (0.4.2): force regeneration even if the sidecar meta shows the
            splits are up-to-date. Complements the mtime-based auto-regen below.

    0.4.2 idempotency behavior (in order of precedence):
      1. If overwrite=True → always regenerate
      2. If sidecar meta records DIFFERENT (eval_fraction, seed, n_samples,
         source, version) than what we'd produce now → regenerate
      3. If train_file, eval_file, or dataset_info entries are MISSING → regenerate
      4. If the source file's mtime is NEWER than the split files' mtime →
         regenerate (this was 0.4.1's blind spot — surgery on the source went
         undetected, and every training run reused the stale prep artifact)
      5. Otherwise → no-op, return already_prepared=True

    Effects on disk (all under /workspace/data/):
        - Reads the source dataset file referenced by dataset_info.json[name]
        - Writes <name>_train.json and <name>_eval.json with the partitioned rows
        - Writes <name>_split.meta.json recording (eval_fraction, seed, n_samples)
          for idempotency
        - Updates dataset_info.json to register <name>_train and <name>_eval as
          new datasets (atomically, via rename)

    Returns a dict shaped like DatasetPrepResponse (see models.py).
    """
    out = {
        "ok": False,
        "train_dataset_name": f"{name}_train",
        "eval_dataset_name": f"{name}_eval",
        "train_size": 0,
        "eval_size": 0,
        "already_prepared": False,
        "regenerated_reason": None,
        "n_samples_used": None,
        "eval_pct_used": eval_fraction,
        "error": None,
    }

    if not (0.0 < eval_fraction < 1.0):
        out["error"] = f"eval_fraction must be in (0, 1); got {eval_fraction}"
        return out
    if n_samples is not None and n_samples < 1:
        out["error"] = f"n_samples must be >= 1 if provided; got {n_samples}"
        return out

    data_dir = _writable_data_dir(workspace_dir)
    info_path = data_dir / "dataset_info.json"
    if not info_path.exists():
        out["error"] = f"dataset_info.json not found at {info_path}"
        return out

    info = json.loads(info_path.read_text())
    if name not in info or not isinstance(info[name], dict):
        out["error"] = f"dataset {name!r} is not registered in dataset_info.json"
        return out

    source_meta = info[name]
    source_file = source_meta.get("file_name")
    if not source_file:
        out["error"] = f"dataset {name!r} has no file_name in dataset_info.json"
        return out

    source_path = data_dir / source_file
    train_name = out["train_dataset_name"]
    eval_name = out["eval_dataset_name"]
    meta_path = _split_meta_path(data_dir, name)
    train_file = data_dir / f"{name}_train.json"
    eval_file = data_dir / f"{name}_eval.json"

    # 0.4.2: decide whether we need to regenerate, and if so, why.
    # Precedence: overwrite > sidecar mismatch > missing artifacts > source_newer.
    regen_reason: Optional[str] = None

    if overwrite:
        regen_reason = "overwrite_requested"
    elif not (meta_path.exists() and train_file.exists() and eval_file.exists()
              and train_name in info and eval_name in info):
        regen_reason = "not_prepared"
    else:
        # All artifacts present — check sidecar params + source mtime
        try:
            existing = json.loads(meta_path.read_text())
            params_match = (
                existing.get("version") == _SPLIT_VERSION
                and existing.get("eval_fraction") == eval_fraction
                and existing.get("seed") == seed
                and existing.get("n_samples") == n_samples
                and existing.get("source") == name
            )
            if not params_match:
                regen_reason = "params_changed"
        except (OSError, json.JSONDecodeError):
            regen_reason = "not_prepared"  # stale/corrupt meta, treat as absent

    # Check source mtime — trumps a matching sidecar if source has been edited.
    # This is the 0.4.1 → 0.4.2 fix for the xLAM debugging trap where in-place
    # edits to the source went unnoticed by dataset_prep.
    if regen_reason is None and source_path.exists():
        source_mtime = source_path.stat().st_mtime
        train_mtime = train_file.stat().st_mtime
        eval_mtime = eval_file.stat().st_mtime
        if source_mtime > min(train_mtime, eval_mtime):
            regen_reason = "source_newer"

    if regen_reason is None:
        # Sidecar matches, artifacts present, source unchanged → no-op
        try:
            existing = json.loads(meta_path.read_text())
            out.update(
                ok=True,
                already_prepared=True,
                train_size=existing.get("train_size", 0),
                eval_size=existing.get("eval_size", 0),
                n_samples_used=existing.get("n_samples"),
                eval_pct_used=existing.get("eval_fraction", eval_fraction),
            )
            return out
        except (OSError, json.JSONDecodeError):
            regen_reason = "not_prepared"  # very defensive; treat as needing regen

    out["regenerated_reason"] = regen_reason

    # Refuse to clobber a registry entry we didn't create. Only enforced when
    # the entry exists AND our sidecar is absent (i.e. someone else made it).
    for derived in (train_name, eval_name):
        if derived in info and not meta_path.exists():
            out["error"] = (
                f"dataset_info.json already has an entry for {derived!r} that was "
                f"not produced by prepare_split. Refusing to overwrite."
            )
            return out

    # Load source rows and partition deterministically.
    try:
        rows = _load_dataset_file(data_dir, source_file)
    except (FileNotFoundError, ValueError) as e:
        out["error"] = str(e)
        return out

    # 0.4.2: subset to first N records if requested. Deterministic (same source
    # order + N always yields the same subset).
    n_samples_effective = n_samples if n_samples is not None else len(rows)
    if n_samples is not None:
        if n_samples > len(rows):
            log.warning("n_samples=%d exceeds source size %d; using all %d",
                        n_samples, len(rows), len(rows))
            n_samples_effective = len(rows)
        rows = rows[:n_samples_effective]

    out["n_samples_used"] = n_samples_effective
    out["eval_pct_used"] = eval_fraction

    train_rows: list = []
    eval_rows: list = []
    for idx, row in enumerate(rows):
        if _is_eval(idx, name, seed, eval_fraction):
            eval_rows.append(row)
        else:
            train_rows.append(row)

    if not train_rows:
        out["error"] = (
            f"partition produced zero training rows (eval_fraction={eval_fraction}, "
            f"n_samples={n_samples_effective}). Lower eval_fraction or use more samples."
        )
        return out
    if not eval_rows:
        out["error"] = (
            f"partition produced zero eval rows (eval_fraction={eval_fraction}, "
            f"n_samples={n_samples_effective}). Use more samples or higher eval_fraction."
        )
        return out

    # Write the split files (these are bulk overwrites; atomic-write the JSON array).
    train_file.write_text(json.dumps(train_rows, ensure_ascii=False))
    eval_file.write_text(json.dumps(eval_rows, ensure_ascii=False))

    # Update dataset_info.json with the two new entries. We copy the source entry's
    # metadata wholesale, then override file_name; this preserves columns, formatting,
    # any extra fields LF may use.
    train_entry = copy.deepcopy(source_meta)
    train_entry["file_name"] = f"{name}_train.json"
    eval_entry = copy.deepcopy(source_meta)
    eval_entry["file_name"] = f"{name}_eval.json"

    # Re-read dataset_info.json to minimize the race window (someone else may have
    # added entries since our first read). Same-key writes are idempotent so this
    # is acceptable even if our re-read misses a concurrent unrelated update.
    info_now = json.loads(info_path.read_text())
    info_now[train_name] = train_entry
    info_now[eval_name] = eval_entry
    _atomic_write_json(info_path, info_now)

    # Record the meta sidecar last so partial-failure runs don't claim idempotency.
    _atomic_write_json(meta_path, {
        "version": _SPLIT_VERSION,
        "source": name,
        "eval_fraction": eval_fraction,
        "seed": seed,
        "n_samples": n_samples,  # 0.4.2: None means "use all"; N means "first N"
        "train_size": len(train_rows),
        "eval_size": len(eval_rows),
        "original_size": len(rows),
    })

    out.update(
        ok=True,
        train_size=len(train_rows),
        eval_size=len(eval_rows),
        already_prepared=False,
    )
    return out
