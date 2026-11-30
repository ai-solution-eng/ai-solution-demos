"""Minimal JSON-file registries on the workspace PVC.

D0 uses flat files instead of Postgres:
  /workspace/registry/jobs.json    — { job_id: { name, state, dataset, ... } }
  /workspace/registry/models.json  — { alias: { path, registered_at } }

Writes are best-effort atomic (tempfile + rename). Reads are tolerant of missing
or empty files. No locking — D0 is single-writer (one orchestrator pod), so the
worst case is a slight stale read between get() and put(). Production wants
Postgres + proper transactions; D0 doesn't need it.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _registry_dir(workspace_dir: Path) -> Path:
    d = workspace_dir / "registry"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write(path: Path, data: Any) -> None:
    """Write JSON atomically: tempfile in the same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        finally:
            raise


def _safe_read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text()
        if not text.strip():
            return {}
        return json.loads(text)
    except (OSError, json.JSONDecodeError):
        return {}


# ---------- jobs registry ------------------------------------------------------------------------


def _jobs_path(workspace_dir: Path) -> Path:
    return _registry_dir(workspace_dir) / "jobs.json"


def jobs_get_all(workspace_dir: Path) -> dict[str, dict]:
    return _safe_read(_jobs_path(workspace_dir))


def jobs_get(workspace_dir: Path, job_id: str) -> dict | None:
    return jobs_get_all(workspace_dir).get(job_id)


def jobs_put(workspace_dir: Path, job_id: str, entry: dict) -> None:
    jobs = jobs_get_all(workspace_dir)
    existing = jobs.get(job_id, {})
    existing.update(entry)
    existing["updated_at"] = datetime.now(timezone.utc).isoformat()
    if "created_at" not in existing:
        existing["created_at"] = existing["updated_at"]
    jobs[job_id] = existing
    _atomic_write(_jobs_path(workspace_dir), jobs)


# ---------- models registry ----------------------------------------------------------------------


def _models_path(workspace_dir: Path) -> Path:
    return _registry_dir(workspace_dir) / "models.json"


def models_get_all(workspace_dir: Path) -> dict[str, dict]:
    return _safe_read(_models_path(workspace_dir))


def models_register(workspace_dir: Path, alias: str, path: str) -> dict:
    models = models_get_all(workspace_dir)
    entry = {
        "alias": alias,
        "path": path,
        "registered_at": datetime.now(timezone.utc).isoformat(),
    }
    models[alias] = entry
    _atomic_write(_models_path(workspace_dir), models)
    return entry
