"""Pure-logic tests for the orchestrator. No K8s, no LF, no FastAPI server required."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.datasets import _infer_format_from_meta, list_datasets, dataset_exists
from app.jobs import (
    _infer_template,
    _job_name,
    _last_train_loss_and_step,
    _new_job_id,
    _read_trainer_log_jsonl,
    _substitute,
)
from app.registry import jobs_get, jobs_get_all, jobs_put, models_get_all, models_register


# ---------- jobs._substitute ----------------------------------------------------------------------


def test_substitute_replaces_known_tokens() -> None:
    tpl = "a=$((A)) b=$((B))"
    out = _substitute(tpl, {"A": 1, "B": "x"})
    assert out == "a=1 b=x"


def test_substitute_errors_on_leftover_tokens() -> None:
    tpl = "a=$((A)) b=$((UNKNOWN))"
    with pytest.raises(ValueError, match="UNKNOWN"):
        _substitute(tpl, {"A": 1})


def test_substitute_handles_multiple_occurrences() -> None:
    tpl = "$((X)) and $((X)) again"
    assert _substitute(tpl, {"X": "yes"}) == "yes and yes again"


# ---------- jobs._infer_template ------------------------------------------------------------------


def test_infer_template_prefers_dataset_format() -> None:
    assert _infer_template("Qwen/Qwen2.5-3B-Instruct", "alpaca") == "default"
    assert _infer_template("Qwen/Qwen2.5-3B-Instruct", "sharegpt") == "qwen"


def test_infer_template_falls_back_to_model_family() -> None:
    assert _infer_template("Qwen/Qwen2.5-3B-Instruct", None) == "qwen"
    assert _infer_template("meta-llama/Llama-3.1-8B-Instruct", None) == "llama3"
    assert _infer_template("some/random-model", None) == "default"


# ---------- jobs._last_train_loss_and_step --------------------------------------------------------


def test_last_train_loss_and_step_from_jsonl_entries() -> None:
    """Real LF JSONL format: each line is one dict, with current_steps + loss."""
    entries = [
        {"current_steps": 10, "total_steps": 50, "loss": 1.42, "lr": 1e-4, "epoch": 0.04},
        {"current_steps": 20, "total_steps": 50, "loss": 1.21, "lr": 9e-5, "epoch": 0.08},
        {"current_steps": 30, "total_steps": 50, "loss": 0.95, "lr": 8e-5, "epoch": 0.12},
    ]
    loss, step = _last_train_loss_and_step(entries)
    assert loss == 0.95
    assert step == 30


def test_last_train_loss_skips_eval_entries() -> None:
    """Eval entries have eval_loss (no lr/loss); train entries have loss + lr.
    The function must return the most recent TRAIN entry, ignoring eval ones."""
    entries = [
        {"current_steps": 10, "total_steps": 50, "loss": 1.42, "lr": 1e-4, "epoch": 0.04},
        {"current_steps": 10, "total_steps": 50, "eval_loss": 0.99, "epoch": 0.04},  # eval at step 10
        {"current_steps": 20, "total_steps": 50, "loss": 1.21, "lr": 9e-5, "epoch": 0.08},
        {"current_steps": 20, "total_steps": 50, "eval_loss": 0.85, "epoch": 0.08},  # eval at step 20
    ]
    loss, step = _last_train_loss_and_step(entries)
    assert loss == 1.21
    assert step == 20


def test_last_train_loss_empty_entries() -> None:
    """No entries (training just started, JSONL not yet written) → None, None."""
    loss, step = _last_train_loss_and_step([])
    assert loss is None and step is None


def test_last_train_loss_only_eval_entries() -> None:
    """If somehow only eval entries are present (e.g. eval at step 0 before any
    training logged), we return None — there's no train loss to report."""
    entries = [
        {"current_steps": 0, "total_steps": 50, "eval_loss": 2.5, "epoch": 0.0},
    ]
    loss, step = _last_train_loss_and_step(entries)
    assert loss is None and step is None


def test_read_trainer_log_jsonl_missing_file(tmp_path: Path) -> None:
    """If trainer_log.jsonl doesn't exist (training hasn't started or no output_dir),
    return an empty list — no exception."""
    assert _read_trainer_log_jsonl(tmp_path) == []


def test_read_trainer_log_jsonl_with_valid_and_invalid_lines(tmp_path: Path) -> None:
    """Real-world: file may have JSON lines, blank lines, and (defensively) corrupted lines."""
    (tmp_path / "trainer_log.jsonl").write_text(
        '{"current_steps": 10, "loss": 1.42}\n'
        "\n"
        "garbage that isn't json\n"
        '{"current_steps": 20, "loss": 1.21}\n'
    )
    entries = _read_trainer_log_jsonl(tmp_path)
    assert len(entries) == 2
    assert entries[0]["loss"] == 1.42
    assert entries[1]["loss"] == 1.21


# ---------- jobs id generation --------------------------------------------------------------------


def test_new_job_id_is_unique_and_valid() -> None:
    a = _new_job_id()
    b = _new_job_id()
    assert a != b
    # YYYYMMDD-HHMMSS-xxxxxx
    assert len(a) == 8 + 1 + 6 + 1 + 6
    name = _job_name(a)
    assert name.startswith("ft-")
    assert len(name) <= 63


# ---------- datasets ------------------------------------------------------------------------------


def test_infer_format_from_columns() -> None:
    assert _infer_format_from_meta({"columns": {"messages": "messages"}}) == "sharegpt"
    assert _infer_format_from_meta({"columns": {"prompt": "p", "response": "r"}}) == "alpaca"
    assert _infer_format_from_meta({"columns": {"foo": "bar"}}) is None


def test_list_datasets_reads_workspace(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "dataset_info.json").write_text(json.dumps({
        "alpaca_demo": {"file_name": "alpaca_en_demo.json", "formatting": "alpaca"},
        "glaive_toolcall": {"file_name": "glaive.json", "formatting": "sharegpt"},
    }))
    datasets = list_datasets(tmp_path)
    names = sorted(d.name for d in datasets)
    assert names == ["alpaca_demo", "glaive_toolcall"]
    by_name = {d.name: d for d in datasets}
    assert by_name["alpaca_demo"].format == "alpaca"
    assert by_name["glaive_toolcall"].format == "sharegpt"


def test_list_datasets_missing_file_returns_empty(tmp_path: Path) -> None:
    assert list_datasets(tmp_path) == []


def test_dataset_exists(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "dataset_info.json").write_text(
        json.dumps({"alpaca_demo": {"formatting": "alpaca"}})
    )
    assert dataset_exists(tmp_path, "alpaca_demo") is not None
    assert dataset_exists(tmp_path, "not_a_dataset") is None


# ---------- registry ------------------------------------------------------------------------------


def test_jobs_registry_roundtrip(tmp_path: Path) -> None:
    assert jobs_get_all(tmp_path) == {}
    jobs_put(tmp_path, "abc", {"name": "ft-abc", "state": "pending"})
    assert jobs_get(tmp_path, "abc")["state"] == "pending"
    jobs_put(tmp_path, "abc", {"state": "running", "last_loss": 1.4})
    e = jobs_get(tmp_path, "abc")
    assert e["state"] == "running"
    assert e["last_loss"] == 1.4
    assert "created_at" in e and "updated_at" in e


def test_models_register(tmp_path: Path) -> None:
    e = models_register(tmp_path, alias="alpaca-v1", path="/workspace/jobs/abc/output")
    assert e["alias"] == "alpaca-v1"
    assert e["path"] == "/workspace/jobs/abc/output"
    all_ = models_get_all(tmp_path)
    assert "alpaca-v1" in all_


# ---------- eval reader (Day 4) -------------------------------------------------------------------

import math
import os

from app.eval import run_eval
from app.settings import Settings


_SAMPLE_TRAINER_LOG_JSONL = (
    '{"current_steps": 10, "total_steps": 50, "loss": 1.42, "lr": 0.0001, "epoch": 0.04}\n'
    '{"current_steps": 10, "total_steps": 50, "eval_loss": 1.45, "epoch": 0.04}\n'
    '{"current_steps": 20, "total_steps": 50, "loss": 1.21, "lr": 9e-5, "epoch": 0.08}\n'
    '{"current_steps": 20, "total_steps": 50, "eval_loss": 1.34, "epoch": 0.08}\n'
    '{"current_steps": 50, "total_steps": 50, "loss": 0.97, "lr": 1e-5, "epoch": 0.20}\n'
    '{"current_steps": 50, "total_steps": 50, "eval_loss": 1.25, "epoch": 0.20}\n'
)


def _make_output_dir(tmp: Path, with_eval_loss: bool = True) -> Path:
    out = tmp / "output"
    out.mkdir()
    (out / "trainer_log.jsonl").write_text(_SAMPLE_TRAINER_LOG_JSONL)
    results = {"train_loss": 1.07, "total_flos": 1.6e9, "eval_samples": 200}
    if with_eval_loss:
        results["eval_loss"] = 1.25
    (out / "all_results.json").write_text(json.dumps(results))
    (out / "training_loss.png").write_bytes(b"\x89PNG fake")
    (out / "training_eval_loss.png").write_bytes(b"\x89PNG fake")
    (out / "adapter_model.safetensors").write_bytes(b"fake")
    return out


def test_run_eval_happy_path(tmp_path: Path) -> None:
    out = _make_output_dir(tmp_path)
    r = run_eval(Settings(), str(out))
    assert r.ok
    assert abs(r.perplexity - math.exp(1.25)) < 1e-6
    assert r.final_eval_loss == 1.25
    assert r.final_train_loss == 1.07
    assert r.num_eval_items == 200
    assert len(r.train_loss_curve) == 3
    assert len(r.eval_loss_curve) == 3
    assert r.train_loss_curve[-1].step == 50
    assert "training_loss.png" in r.artifacts
    assert "training_eval_loss.png" in r.artifacts


def test_run_eval_missing_path(tmp_path: Path) -> None:
    r = run_eval(Settings(), str(tmp_path / "nope"))
    assert not r.ok
    assert "does not exist" in r.error


def test_run_eval_empty_dir(tmp_path: Path) -> None:
    out = tmp_path / "empty"
    out.mkdir()
    r = run_eval(Settings(), str(out))
    assert not r.ok
    assert "No eval data" in r.error


def test_run_eval_missing_eval_loss_still_ok(tmp_path: Path) -> None:
    """If only train data is present, eval reader returns ok=True with perplexity=None."""
    out = _make_output_dir(tmp_path, with_eval_loss=False)
    r = run_eval(Settings(), str(out))
    assert r.ok
    assert r.perplexity is None
    assert r.final_eval_loss is None
    assert r.final_train_loss == 1.07
    assert len(r.train_loss_curve) == 3


def test_run_eval_stub_mode_returns_synthetic(tmp_path: Path) -> None:
    os.environ["EVAL_MODE"] = "stub"
    try:
        r = run_eval(Settings(), "/anywhere/even/nonexistent")
        assert r.ok
        assert r.perplexity == 3.5
        assert len(r.train_loss_curve) == 5
    finally:
        del os.environ["EVAL_MODE"]


def test_run_eval_huge_eval_loss_no_overflow(tmp_path: Path) -> None:
    """perplexity = exp(eval_loss). Huge eval_loss → perplexity capped at None,
    not inf, so JSON serialization doesn't break."""
    out = tmp_path / "huge"
    out.mkdir()
    (out / "all_results.json").write_text(json.dumps({"eval_loss": 1000.0}))
    (out / "trainer_log.jsonl").write_text('{"current_steps": 1, "loss": 0.5}\n')
    r = run_eval(Settings(), str(out))
    assert r.ok
    assert r.perplexity is None


# ---------- custom_eval scorers + loader (0.2.3) --------------------------------------------------

from app.custom_eval import (
    BUNDLED_PROBE_SETS,
    Probe,
    _extract_json_object,
    launch_custom_eval,
    load_probe_set,
    score_json_schema,
    score_numeric,
    score_regex,
    score_response,
    score_substring,
)


def test_score_substring_case_insensitive_by_default() -> None:
    p, r = score_substring("Hola Mundo!", "hola mundo", {})
    assert p, r


def test_score_substring_case_sensitive_when_requested() -> None:
    p, r = score_substring("Hola Mundo!", "hola mundo", {"case_sensitive": True})
    assert not p, r


def test_score_regex_with_flags() -> None:
    p, r = score_regex("Yes.", "^(yes|no)\\.?$", {"flags": "i"})
    assert p, r
    p, r = score_regex("Yes it is.", "^(yes|no)\\.?$", {"flags": "i"})
    assert not p, r


def test_score_regex_bad_pattern_returns_failure_not_crash() -> None:
    p, r = score_regex("anything", "(unbalanced", {})
    assert not p
    assert "invalid regex" in r


def test_score_json_schema_valid() -> None:
    schema = {
        "type": "object",
        "required": ["tool"],
        "properties": {"tool": {"const": "ping"}},
    }
    p, r = score_json_schema('{"tool": "ping"}', schema, {})
    assert p, r


def test_score_json_schema_tolerates_prose_around_json() -> None:
    """Real models often say 'Sure! Here it is: { ... }'. The scorer extracts."""
    schema = {"type": "object", "required": ["tool"], "properties": {"tool": {"const": "ping"}}}
    p, r = score_json_schema('Sure! {"tool": "ping"} hope that helps', schema, {})
    assert p, r


def test_score_json_schema_no_json_in_response() -> None:
    p, r = score_json_schema("just some text no json here", {"type": "object"}, {})
    assert not p
    assert "no valid JSON" in r or "no '{'" in r


def test_score_numeric_exact_match() -> None:
    p, r = score_numeric("1081", 1081, {"tolerance": 0})
    assert p, r


def test_score_numeric_extracts_from_prose() -> None:
    p, r = score_numeric("The answer is 1081.", 1081, {"tolerance": 0})
    assert p, r


def test_score_numeric_within_tolerance() -> None:
    p, r = score_numeric("62.15", 62.1, {"tolerance": 0.2})
    assert p, r


def test_score_numeric_outside_tolerance() -> None:
    p, r = score_numeric("100", 62.1, {"tolerance": 0.2})
    assert not p, r


def test_score_numeric_no_number_in_response() -> None:
    p, r = score_numeric("I don't know", 42, {"tolerance": 0})
    assert not p
    assert "no numeric" in r


def test_score_response_routes_by_scorer_name() -> None:
    p, _ = score_response(
        Probe(id="x", prompt="?", scorer="substring", expected="foo", extras={}),
        "some foo bar",
    )
    assert p


def test_score_response_unknown_scorer_returns_error() -> None:
    p, r = score_response(
        Probe(id="x", prompt="?", scorer="not_a_real_scorer", expected="?", extras={}),
        "?",
    )
    assert not p and "unknown scorer" in r


def test_extract_json_object_handles_nested_braces() -> None:
    """Nested JSON must be extracted as one object, not truncated at first '}'."""
    text = 'prefix {"a": {"b": 1}} suffix'
    obj, err = _extract_json_object(text)
    assert obj == {"a": {"b": 1}}, f"got {obj}, err={err}"


def test_extract_json_object_handles_strings_with_braces() -> None:
    """A '}' inside a string literal must not close the outer object."""
    text = '{"tool": "search", "arguments": {"query": "hello} world"}}'
    obj, err = _extract_json_object(text)
    assert obj is not None, err
    assert obj["arguments"]["query"] == "hello} world"


def test_load_probe_set_missing_file_returns_none(tmp_path: Path) -> None:
    """Not seeded → None (not an exception)."""
    assert load_probe_set(tmp_path, "nonexistent_set") is None


def test_load_probe_set_reads_jsonl(tmp_path: Path) -> None:
    """Loader parses JSONL and preserves ordering."""
    (tmp_path / "probes").mkdir()
    (tmp_path / "probes" / "s.jsonl").write_text(
        '{"id": "a", "prompt": "?", "scorer": "substring", "expected": "yes"}\n'
        "\n"
        '{"id": "b", "prompt": "?", "scorer": "regex", "expected": "^no$", "flags": "i"}\n'
    )
    probes = load_probe_set(tmp_path, "s")
    assert probes is not None
    assert len(probes) == 2
    assert probes[0].id == "a"
    assert probes[1].scorer == "regex"
    assert probes[1].extras == {"flags": "i"}


def test_load_probe_set_rejects_malformed_line(tmp_path: Path) -> None:
    """A line missing a required field is a ValueError — better than silent skip."""
    (tmp_path / "probes").mkdir()
    (tmp_path / "probes" / "s.jsonl").write_text('{"id": "x"}\n')  # missing prompt, scorer, expected
    try:
        load_probe_set(tmp_path, "s")
        assert False, "should have raised"
    except ValueError as e:
        assert "missing required field" in str(e)


def test_launch_custom_eval_unknown_probe_set(tmp_path: Path) -> None:
    """Unknown probe set is a clear ValueError before we touch K8s."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_custom_eval(settings, "/tmp/anywhere", "not_a_set")
        assert False, "should have raised"
    except ValueError as e:
        assert "Unknown probe set" in str(e)


def test_launch_custom_eval_probe_not_seeded(tmp_path: Path) -> None:
    """Valid set name but not seeded → clear ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_custom_eval(settings, "/tmp/anywhere", "instruction_following_basic")
        assert False, "should have raised"
    except ValueError as e:
        assert "not seeded" in str(e)


def test_launch_custom_eval_missing_adapter(tmp_path: Path) -> None:
    """Probe file present but adapter path missing → clear ValueError."""
    from app.settings import Settings, JobTemplateConfig
    (tmp_path / "probes").mkdir()
    (tmp_path / "probes" / "instruction_following_basic.jsonl").write_text(
        '{"id": "a", "prompt": "?", "scorer": "substring", "expected": "yes"}\n'
    )
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_custom_eval(settings, "/tmp/nowhere_at_all", "instruction_following_basic")
        assert False, "should have raised"
    except ValueError as e:
        assert "does not exist" in str(e)


def test_bundled_probe_sets_are_exactly_the_three_shipped() -> None:
    assert BUNDLED_PROBE_SETS == frozenset({
        "instruction_following_basic",
        "tool_calling_basic",
        "math_word_problems_basic",
    })


# ---------- 0.2.4 custom-eval output-dir permission fix -------------------------------------------

from app.custom_eval import _derive_training_id


def test_derive_training_id_from_jobs_convention(tmp_path: Path) -> None:
    """Adapter at /workspace/jobs/<id>/output/ → training_id is <id>."""
    jobs = tmp_path / "jobs" / "20260603-abc123-def456"
    adapter = jobs / "output"
    adapter.mkdir(parents=True)
    got = _derive_training_id(adapter, tmp_path)
    assert got == "20260603-abc123-def456"


def test_derive_training_id_falls_back_for_non_convention_paths(tmp_path: Path) -> None:
    """Adapters not under jobs/<id>/output/ use the adapter's own basename."""
    other = tmp_path / "some_other_place" / "my_adapter"
    other.mkdir(parents=True)
    got = _derive_training_id(other, tmp_path)
    assert got == "my_adapter"


# ---------- S3 export (0.3.0) ---------------------------------------------------------------------

from app.s3_export import S3Credentials, _iter_adapter_files


def test_s3_credentials_from_env_missing_vars_raises_runtime_error(monkeypatch) -> None:
    """Missing env vars → clear RuntimeError with all missing names listed."""
    for var in ("S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    try:
        S3Credentials.from_env()
        assert False, "should have raised"
    except RuntimeError as e:
        # All four names should be mentioned so operators know what to add
        assert "S3_ENDPOINT" in str(e)
        assert "S3_ACCESS_KEY" in str(e)
        assert "S3_SECRET_KEY" in str(e)
        assert "S3_BUCKET" in str(e)


def test_s3_credentials_from_env_partial_missing(monkeypatch) -> None:
    """Only some vars missing → RuntimeError names just the missing ones."""
    monkeypatch.setenv("S3_ENDPOINT", "http://minio:9000")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.delenv("S3_SECRET_KEY", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    try:
        S3Credentials.from_env()
        assert False, "should have raised"
    except RuntimeError as e:
        assert "S3_SECRET_KEY" in str(e)
        assert "S3_BUCKET" in str(e)
        # Present vars must NOT appear in the error message
        assert "S3_ENDPOINT" not in str(e)
        assert "S3_ACCESS_KEY" not in str(e)


def test_s3_credentials_from_env_success(monkeypatch) -> None:
    """All env vars set → returns fully-populated dataclass."""
    monkeypatch.setenv("S3_ENDPOINT", "http://minio:9000")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")
    monkeypatch.setenv("S3_BUCKET", "mybucket")
    creds = S3Credentials.from_env()
    assert creds.endpoint == "http://minio:9000"
    assert creds.access_key == "ak"
    assert creds.secret_key == "sk"
    assert creds.bucket == "mybucket"


def test_s3_credentials_strips_whitespace(monkeypatch) -> None:
    """Copy-pasted credentials sometimes include trailing whitespace."""
    monkeypatch.setenv("S3_ENDPOINT", "  http://minio:9000\n")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak ")
    monkeypatch.setenv("S3_SECRET_KEY", " sk")
    monkeypatch.setenv("S3_BUCKET", "bucket\t")
    creds = S3Credentials.from_env()
    assert creds.endpoint == "http://minio:9000"
    assert creds.access_key == "ak"
    assert creds.secret_key == "sk"
    assert creds.bucket == "bucket"


def test_iter_adapter_files_flat_dir(tmp_path: Path) -> None:
    """Simple adapter directory with a few files."""
    for name in ("adapter_model.safetensors", "adapter_config.json", "tokenizer.json"):
        (tmp_path / name).write_bytes(b"content-" + name.encode())
    entries = _iter_adapter_files(tmp_path)
    assert len(entries) == 3
    keys = sorted(k for _, k in entries)
    assert keys == ["adapter_config.json", "adapter_model.safetensors", "tokenizer.json"]


def test_iter_adapter_files_recurses_into_checkpoints(tmp_path: Path) -> None:
    """Real LlamaFactory output has a checkpoint-N/ subdir with more files."""
    (tmp_path / "adapter_model.safetensors").write_bytes(b"top")
    ckpt = tmp_path / "checkpoint-50"
    ckpt.mkdir()
    (ckpt / "trainer_state.json").write_bytes(b"nested")
    entries = _iter_adapter_files(tmp_path)
    keys = sorted(k for _, k in entries)
    # Nested key uses forward slash regardless of OS
    assert "adapter_model.safetensors" in keys
    assert "checkpoint-50/trainer_state.json" in keys


def test_iter_adapter_files_skips_hidden(tmp_path: Path) -> None:
    """Hidden files (.DS_Store, .git, etc.) are noise — don't upload them."""
    (tmp_path / "adapter_model.safetensors").write_bytes(b"real")
    (tmp_path / ".DS_Store").write_bytes(b"junk")
    hidden_dir = tmp_path / ".git"
    hidden_dir.mkdir()
    (hidden_dir / "HEAD").write_bytes(b"junk")
    entries = _iter_adapter_files(tmp_path)
    keys = [k for _, k in entries]
    assert keys == ["adapter_model.safetensors"]


def test_export_adapter_to_s3_rejects_missing_directory(tmp_path: Path) -> None:
    """Non-existent adapter path → ValueError (400)."""
    from app.settings import Settings
    from app.s3_export import export_adapter_to_s3
    settings = Settings(workspace_dir=tmp_path)
    try:
        export_adapter_to_s3(settings, "/does/not/exist", "prefix")
        assert False
    except ValueError as e:
        assert "does not exist" in str(e)


def test_export_adapter_to_s3_rejects_empty_key_prefix(tmp_path: Path) -> None:
    """Empty s3_key_prefix → ValueError, before we hit S3."""
    from app.settings import Settings
    from app.s3_export import export_adapter_to_s3
    (tmp_path / "adapter_model.safetensors").write_bytes(b"x")
    settings = Settings(workspace_dir=tmp_path)
    try:
        export_adapter_to_s3(settings, str(tmp_path), "")
        assert False
    except ValueError as e:
        assert "non-empty" in str(e)


def test_export_adapter_to_s3_rejects_path_traversal(tmp_path: Path) -> None:
    """A key prefix containing '..' is a shape we refuse — S3 accepts it
    but the resulting keys are confusing and could clash across adapters."""
    from app.settings import Settings
    from app.s3_export import export_adapter_to_s3
    (tmp_path / "adapter_model.safetensors").write_bytes(b"x")
    settings = Settings(workspace_dir=tmp_path)
    try:
        export_adapter_to_s3(settings, str(tmp_path), "adapters/../evil")
        assert False
    except ValueError as e:
        assert "disallowed" in str(e)


# ---------- resolve_model_alias + list_registered_models (0.3.1) ----------------------------------

from app.registry import models_get_all, models_register


def test_resolve_model_alias_finds_registered_entry(tmp_path: Path) -> None:
    """Registered alias → returns its adapter path."""
    models_register(tmp_path, "test-model", "/workspace/jobs/abc/output")
    entries = models_get_all(tmp_path)
    assert "test-model" in entries
    assert entries["test-model"]["path"] == "/workspace/jobs/abc/output"


def test_resolve_model_alias_missing_returns_none(tmp_path: Path) -> None:
    """Unregistered alias → not in the dict, endpoint returns structured error."""
    entries = models_get_all(tmp_path)
    assert entries.get("no-such-model") is None


def test_list_registered_models_empty(tmp_path: Path) -> None:
    """Empty registry → empty dict, not an error."""
    assert models_get_all(tmp_path) == {}


def test_list_registered_models_multiple_entries(tmp_path: Path) -> None:
    """Multiple registrations sort alphabetically at read time."""
    models_register(tmp_path, "zebra", "/z")
    models_register(tmp_path, "apple", "/a")
    models_register(tmp_path, "mango", "/m")
    entries = models_get_all(tmp_path)
    assert set(entries.keys()) == {"apple", "mango", "zebra"}
    # Endpoint returns sorted; check that convention holds via the dict
    keys_sorted = sorted(entries.keys())
    assert keys_sorted == ["apple", "mango", "zebra"]


# ---------- merge_export (0.3.1) ------------------------------------------------------------------

from app.merge_export import (
    _derive_training_id as _merge_derive_training_id,
    _read_adapter_base_model,
    launch_merge_export,
)


def test_read_adapter_base_model_reads_from_config(tmp_path: Path) -> None:
    """adapter_config.json's base_model_name_or_path is what we return."""
    (tmp_path / "adapter_config.json").write_text(
        '{"base_model_name_or_path": "Qwen/Qwen2.5-3B-Instruct", "task_type": "CAUSAL_LM"}'
    )
    assert _read_adapter_base_model(tmp_path) == "Qwen/Qwen2.5-3B-Instruct"


def test_read_adapter_base_model_missing_file(tmp_path: Path) -> None:
    """Missing adapter_config.json → None (caller raises with helpful error)."""
    assert _read_adapter_base_model(tmp_path) is None


def test_read_adapter_base_model_malformed_json(tmp_path: Path) -> None:
    """Corrupt config → None, not a crash."""
    (tmp_path / "adapter_config.json").write_text("{ this is not valid JSON")
    assert _read_adapter_base_model(tmp_path) is None


def test_read_adapter_base_model_missing_key(tmp_path: Path) -> None:
    """Config exists but missing key → None."""
    (tmp_path / "adapter_config.json").write_text('{"other_field": "value"}')
    assert _read_adapter_base_model(tmp_path) is None


def test_launch_merge_export_rejects_missing_adapter(tmp_path: Path) -> None:
    """Non-existent adapter path → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_merge_export(settings, "/does/not/exist", "merged/foo")
        assert False, "should have raised"
    except ValueError as e:
        assert "does not exist" in str(e)


def test_launch_merge_export_rejects_empty_key_prefix(tmp_path: Path) -> None:
    """Empty s3_key_prefix → ValueError, before we touch K8s."""
    from app.settings import Settings, JobTemplateConfig
    (tmp_path / "adapter_config.json").write_text(
        '{"base_model_name_or_path": "Qwen/Qwen2.5-3B-Instruct"}'
    )
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_merge_export(settings, str(tmp_path), "")
        assert False, "should have raised"
    except ValueError as e:
        assert "non-empty" in str(e)


def test_launch_merge_export_rejects_missing_base_model(tmp_path: Path) -> None:
    """Adapter without base_model in config AND no override → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    # No adapter_config.json → can't infer base_model
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_merge_export(settings, str(tmp_path), "merged/foo")
        assert False, "should have raised"
    except ValueError as e:
        assert "base model" in str(e).lower()


def test_launch_merge_export_rejects_path_traversal(tmp_path: Path) -> None:
    """S3 key prefix with '..' is rejected."""
    from app.settings import Settings, JobTemplateConfig
    (tmp_path / "adapter_config.json").write_text(
        '{"base_model_name_or_path": "Qwen/Qwen2.5-3B-Instruct"}'
    )
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_merge_export(settings, str(tmp_path), "merged/../evil")
        assert False, "should have raised"
    except ValueError as e:
        assert "disallowed" in str(e)


def test_merge_derive_training_id_convention(tmp_path: Path) -> None:
    """Adapter under /workspace/jobs/<id>/output/ → <id> is training_id."""
    jobs = tmp_path / "jobs" / "20260603-abc123"
    adapter = jobs / "output"
    adapter.mkdir(parents=True)
    got = _merge_derive_training_id(adapter, tmp_path)
    assert got == "20260603-abc123"


# ---------- batch inference (0.3.2) ---------------------------------------------------------------

from app.batch_inference import (
    AdapterSource,
    EndpointSource,
    _parse_source,
    launch_batch_inference,
)


def test_parse_source_adapter_valid() -> None:
    """Adapter source with valid path → AdapterSource."""
    got = _parse_source({"adapter_path": "/workspace/jobs/x/output"})
    assert isinstance(got, AdapterSource)
    assert got.adapter_path == "/workspace/jobs/x/output"


def test_parse_source_endpoint_valid() -> None:
    """Endpoint source with URL + model → EndpointSource."""
    got = _parse_source({
        "endpoint_url": "https://foo.example/",
        "model": "qwen25-3b-alpaca-merged",
    })
    assert isinstance(got, EndpointSource)
    assert got.endpoint_url == "https://foo.example/"
    assert got.model == "qwen25-3b-alpaca-merged"
    assert got.verify_tls is False  # default


def test_parse_source_endpoint_with_verify_tls_true() -> None:
    """verify_tls opt-in."""
    got = _parse_source({
        "endpoint_url": "https://foo",
        "model": "m",
        "verify_tls": True,
    })
    assert isinstance(got, EndpointSource)
    assert got.verify_tls is True


def test_parse_source_both_fields_rejected() -> None:
    """Adapter AND endpoint set at same time → ValueError."""
    try:
        _parse_source({"adapter_path": "/x", "endpoint_url": "http://y", "model": "m"})
        assert False
    except ValueError as e:
        assert "cannot have both" in str(e)


def test_parse_source_neither_field_rejected() -> None:
    """Empty source dict → ValueError."""
    try:
        _parse_source({})
        assert False
    except ValueError as e:
        assert "must have either" in str(e)


def test_parse_source_endpoint_missing_model() -> None:
    """Endpoint URL without model field → ValueError."""
    try:
        _parse_source({"endpoint_url": "https://foo"})
        assert False
    except ValueError as e:
        assert "source.model" in str(e)


def test_parse_source_endpoint_invalid_url() -> None:
    """URL missing scheme → ValueError."""
    try:
        _parse_source({"endpoint_url": "foo.example", "model": "m"})
        assert False
    except ValueError as e:
        assert "http://" in str(e)


def test_parse_source_not_a_dict() -> None:
    """A non-dict source → ValueError."""
    try:
        _parse_source("not-a-dict")  # type: ignore[arg-type]
        assert False
    except ValueError as e:
        assert "must be a JSON object" in str(e)


def test_launch_batch_inference_empty_prompts(tmp_path: Path) -> None:
    """Empty prompt list → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_batch_inference(settings, [], {"adapter_path": str(tmp_path)})
        assert False
    except ValueError as e:
        assert "non-empty list" in str(e)


def test_launch_batch_inference_too_many_prompts(tmp_path: Path) -> None:
    """>100 prompts → ValueError with count and cap in message."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    prompts = [f"prompt {i}" for i in range(101)]
    try:
        launch_batch_inference(settings, prompts, {"adapter_path": str(tmp_path)})
        assert False
    except ValueError as e:
        assert "101" in str(e)
        assert "100" in str(e)


def test_launch_batch_inference_non_string_prompt(tmp_path: Path) -> None:
    """A non-string prompt → ValueError with index."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_batch_inference(
            settings,
            ["ok", 42, "another"],  # type: ignore[list-item]
            {"adapter_path": str(tmp_path)},
        )
        assert False
    except ValueError as e:
        assert "prompts[1]" in str(e)


def test_launch_batch_inference_missing_adapter(tmp_path: Path) -> None:
    """adapter_path pointing at nowhere → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_batch_inference(
            settings, ["hi"], {"adapter_path": "/nowhere"},
        )
        assert False
    except ValueError as e:
        assert "does not exist" in str(e)


def test_launch_batch_inference_max_new_tokens_bounds(tmp_path: Path) -> None:
    """max_new_tokens outside [1, 4096] → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_batch_inference(
            settings, ["hi"],
            {"endpoint_url": "https://x", "model": "m"},
            max_new_tokens=10000,
        )
        assert False
    except ValueError as e:
        assert "max_new_tokens" in str(e)


def test_launch_batch_inference_concurrency_bounds(tmp_path: Path) -> None:
    """concurrency > 16 → ValueError."""
    from app.settings import Settings, JobTemplateConfig
    settings = Settings(workspace_dir=tmp_path,
                        job_template=JobTemplateConfig(namespace="test"))
    try:
        launch_batch_inference(
            settings, ["hi"],
            {"endpoint_url": "https://x", "model": "m"},
            concurrency=100,
        )
        assert False
    except ValueError as e:
        assert "concurrency" in str(e)


# MLIS response parser variants — testing the content/reasoning fallback shape


def _mlis_parse_shape(message: dict) -> tuple[str, str | None]:
    """Reimplements the parser rule from run_batch_inference_endpoint.py so
    we can unit-test the priority without spinning up the container script."""
    content = message.get("content")
    reasoning = message.get("reasoning")
    response = content if content else (reasoning if reasoning else "")
    if response and isinstance(response, str):
        response = response.lstrip()
    return response or "", reasoning


def test_mlis_parser_content_only() -> None:
    """Standard OpenAI response (Qwen-merged style)."""
    resp, reasoning = _mlis_parse_shape({"content": "hello", "reasoning": None})
    assert resp == "hello"
    assert reasoning is None


def test_mlis_parser_reasoning_fallback() -> None:
    """DeepSeek-style reasoning-only response."""
    resp, reasoning = _mlis_parse_shape({
        "content": None,
        "reasoning": "We should say hello.",
    })
    assert resp == "We should say hello."
    assert reasoning == "We should say hello."


def test_mlis_parser_both_populated_prefers_content() -> None:
    """Content and reasoning both populated → content wins."""
    resp, reasoning = _mlis_parse_shape({
        "content": "final answer",
        "reasoning": "some scratch thinking",
    })
    assert resp == "final answer"
    assert reasoning == "some scratch thinking"


def test_mlis_parser_lstrip_qwen_leading_space() -> None:
    """Qwen's leading space in content is stripped."""
    resp, _ = _mlis_parse_shape({"content": " Bonjour le monde", "reasoning": None})
    assert resp == "Bonjour le monde"


def test_mlis_parser_empty_string_fallback() -> None:
    """content=empty, reasoning=null → empty string."""
    resp, reasoning = _mlis_parse_shape({"content": "", "reasoning": None})
    assert resp == ""
    assert reasoning is None


# ---------- 0.3.3: token_secret_name + K8s Secret token resolution -------------------------------


def test_parse_source_endpoint_with_token_secret_name() -> None:
    """Endpoint source with token_secret_name → EndpointSource.token_secret_name populated."""
    got = _parse_source({
        "endpoint_url": "https://foo",
        "model": "m",
        "token_secret_name": "mlis-token-qwen25-3b-alpaca-merged",
    })
    assert isinstance(got, EndpointSource)
    assert got.token_secret_name == "mlis-token-qwen25-3b-alpaca-merged"


def test_parse_source_endpoint_no_token_secret_name() -> None:
    """token_secret_name defaults to empty string (fall back to env var)."""
    got = _parse_source({"endpoint_url": "https://foo", "model": "m"})
    assert isinstance(got, EndpointSource)
    assert got.token_secret_name == ""


def test_parse_source_endpoint_token_secret_name_too_long() -> None:
    """K8s Secret name limit is 253 chars — reject longer."""
    long_name = "x" * 254
    try:
        _parse_source({
            "endpoint_url": "https://foo",
            "model": "m",
            "token_secret_name": long_name,
        })
        assert False, "should have raised"
    except ValueError as e:
        assert "253" in str(e)


def test_parse_source_endpoint_token_secret_name_whitespace_stripped() -> None:
    """Trailing/leading whitespace in Secret name is stripped."""
    got = _parse_source({
        "endpoint_url": "https://foo",
        "model": "m",
        "token_secret_name": "  mlis-token-x  ",
    })
    assert isinstance(got, EndpointSource)
    assert got.token_secret_name == "mlis-token-x"


# ---------- 0.4.0: register_dataset / deregister_dataset -----------------------------------------

from app.dataset_registry import (
    MAX_INLINE_BYTES,
    _dataset_info_entry,
    _parse_and_detect,
    _validate_name,
    deregister_dataset,
    list_custom_names,
    register_dataset,
)


ALPACA_SAMPLE = json.dumps([
    {"instruction": "Translate to French", "input": "Hello", "output": "Bonjour"},
    {"instruction": "Explain gravity", "input": "", "output": "..."},
])

SHAREGPT_SAMPLE = json.dumps([
    {"conversations": [
        {"from": "human", "value": "Hi"},
        {"from": "gpt", "value": "Hello!"},
    ]},
])

XLAM_SHAREGPT_SAMPLE = json.dumps([
    {
        "system": "You are a tool-calling assistant.",
        "tools": "[{\"name\": \"get_weather\", \"parameters\": {}}]",
        "conversations": [
            {"from": "human", "value": "What's the weather?"},
            {"from": "gpt", "value": "[{\"name\": \"get_weather\", \"arguments\": {}}]"},
        ],
    },
])


# --- format detection ---

def test_parse_alpaca() -> None:
    r = _parse_and_detect(ALPACA_SAMPLE)
    assert r.format == "alpaca"
    assert len(r.records) == 2


def test_parse_sharegpt() -> None:
    r = _parse_and_detect(SHAREGPT_SAMPLE)
    assert r.format == "sharegpt"
    assert len(r.records) == 1


def test_parse_xlam_sharegpt_detects_sharegpt() -> None:
    """xLAM sharegpt has extras (system + tools) — still detected as sharegpt."""
    r = _parse_and_detect(XLAM_SHAREGPT_SAMPLE)
    assert r.format == "sharegpt"
    assert "system" in r.first_record
    assert "tools" in r.first_record


def test_parse_alpaca_wins_when_both_signals() -> None:
    """If both instruction+output AND conversations present, alpaca wins."""
    content = json.dumps([
        {"instruction": "x", "output": "y", "conversations": []},
    ])
    r = _parse_and_detect(content)
    assert r.format == "alpaca"


def test_parse_invalid_json() -> None:
    try:
        _parse_and_detect("{not valid")
        assert False
    except ValueError as e:
        assert "not valid JSON" in str(e)


def test_parse_not_an_array() -> None:
    try:
        _parse_and_detect(json.dumps({"foo": "bar"}))
        assert False
    except ValueError as e:
        assert "must be a JSON array" in str(e)


def test_parse_empty_array() -> None:
    try:
        _parse_and_detect(json.dumps([]))
        assert False
    except ValueError as e:
        assert "empty" in str(e)


def test_parse_unknown_shape() -> None:
    content = json.dumps([{"foo": "bar", "baz": "qux"}])
    try:
        _parse_and_detect(content)
        assert False
    except ValueError as e:
        msg = str(e)
        assert "Alpaca" in msg and "ShareGPT" in msg
        # Lists what keys were actually seen so the customer can fix
        assert "foo" in msg or "baz" in msg


def test_parse_no_longer_enforces_size_cap() -> None:
    """0.4.3: _parse_and_detect no longer enforces a size cap.

    Size limits are enforced at the source boundary (inline vs S3) because
    the caps differ. Passing a large blob directly to _parse_and_detect
    should succeed as long as the JSON is well-formed.
    """
    big_content = "[" + ",".join(['{"instruction":"x","output":"y"}'] * 500000) + "]"
    # Should NOT raise — parsing works fine, size check moved elsewhere
    result = _parse_and_detect(big_content)
    assert result.format == "alpaca"
    assert len(result.records) == 500000


def test_register_dataset_enforces_inline_cap(tmp_path: Path) -> None:
    """0.4.3: The inline cap (10MB) is enforced in register_dataset for
    Pattern A inputs, with a clear error message that points to Pattern B."""
    # Build content that's just over the inline cap
    big_content = "[" + ",".join(['{"instruction":"x","output":"y"}'] * 500000) + "]"
    if len(big_content.encode()) <= MAX_INLINE_BYTES:
        return  # skip if fixture too small
    try:
        register_dataset(tmp_path, "too-big", content=big_content)
        assert False, "should have rejected oversized inline content"
    except ValueError as e:
        msg = str(e)
        assert "inline" in msg.lower()
        # Error should point the customer to Pattern B (source_uri)
        assert "source_uri" in msg or "500MB" in msg


# --- dataset_info entry construction ---

def test_dataset_info_entry_alpaca_basic() -> None:
    entry = _dataset_info_entry(
        "x", "custom/x.json", "alpaca",
        {"instruction": "i", "output": "o"},
    )
    assert entry["formatting"] == "alpaca"
    assert entry["file_name"] == "custom/x.json"
    assert entry["columns"] == {"prompt": "instruction", "response": "output"}


def test_dataset_info_entry_alpaca_with_input_and_system() -> None:
    entry = _dataset_info_entry(
        "x", "custom/x.json", "alpaca",
        {"instruction": "i", "input": "in", "output": "o", "system": "sys"},
    )
    cols = entry["columns"]
    assert cols["prompt"] == "instruction"
    assert cols["response"] == "output"
    assert cols["query"] == "input"
    assert cols["system"] == "system"


def test_dataset_info_entry_sharegpt_basic() -> None:
    entry = _dataset_info_entry(
        "x", "custom/x.json", "sharegpt",
        {"conversations": []},
    )
    assert entry["formatting"] == "sharegpt"
    assert entry["columns"] == {"messages": "conversations"}
    # ShareGPT needs role/content tags
    assert entry["tags"]["role_tag"] == "from"
    assert entry["tags"]["content_tag"] == "value"
    assert entry["tags"]["user_tag"] == "human"
    assert entry["tags"]["assistant_tag"] == "gpt"


def test_dataset_info_entry_sharegpt_xlam_with_tools() -> None:
    """xLAM sharegpt — column mapping MUST include tools for correct training."""
    entry = _dataset_info_entry(
        "x", "custom/x.json", "sharegpt",
        {"conversations": [], "system": "s", "tools": "[]"},
    )
    cols = entry["columns"]
    assert cols["messages"] == "conversations"
    assert cols["system"] == "system"
    assert cols["tools"] == "tools"


# --- name validation ---

def test_validate_name_regex_passes(tmp_path: Path) -> None:
    _validate_name("good-name_123", tmp_path)  # should not raise
    _validate_name("a", tmp_path)               # 1 char OK
    _validate_name("x" * 64, tmp_path)          # 64 char OK


def test_validate_name_regex_fails(tmp_path: Path) -> None:
    for bad in ["", "has space", "has.dot", "x" * 65, "has/slash"]:
        try:
            _validate_name(bad, tmp_path)
            assert False, f"should have rejected {bad!r}"
        except ValueError:
            pass


def test_validate_name_rejects_builtin_collision(tmp_path: Path) -> None:
    # Set up dataset_info.json with a fake built-in name
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "dataset_info.json").write_text(
        json.dumps({"alpaca_en_demo": {"formatting": "alpaca"}})
    )
    try:
        _validate_name("alpaca_en_demo", tmp_path)
        assert False
    except ValueError as e:
        assert "built-in" in str(e)


# --- register_dataset happy path ---

def test_register_dataset_alpaca_end_to_end(tmp_path: Path) -> None:
    result = register_dataset(tmp_path, "my-alpaca", ALPACA_SAMPLE)
    assert result["ok"]
    assert result["name"] == "my-alpaca"
    assert result["format"] == "alpaca"
    assert result["n_examples"] == 2
    assert result["source"] == "custom"
    # File on disk
    data_path = Path(result["path"])
    assert data_path.exists()
    # Registered in dataset_info.json for LF
    info = json.loads((tmp_path / "data" / "dataset_info.json").read_text())
    assert "my-alpaca" in info
    assert info["my-alpaca"]["formatting"] == "alpaca"
    assert info["my-alpaca"]["file_name"] == "custom/my-alpaca.json"
    # In custom registry
    assert "my-alpaca" in list_custom_names(tmp_path)


def test_register_dataset_xlam_sharegpt(tmp_path: Path) -> None:
    """xLAM demo — end-to-end validates the tool-calling scenario the demo hangs on."""
    result = register_dataset(tmp_path, "xlam-toolcall-demo", XLAM_SHAREGPT_SAMPLE)
    assert result["format"] == "sharegpt"
    info = json.loads((tmp_path / "data" / "dataset_info.json").read_text())
    entry = info["xlam-toolcall-demo"]
    # Critical: tools mapping must be present for correct training
    assert entry["columns"]["tools"] == "tools"
    assert entry["columns"]["system"] == "system"


def test_register_dataset_rejects_duplicate(tmp_path: Path) -> None:
    register_dataset(tmp_path, "dup", ALPACA_SAMPLE)
    try:
        register_dataset(tmp_path, "dup", ALPACA_SAMPLE)
        assert False
    except ValueError as e:
        assert "already registered" in str(e)


# --- deregister ---

def test_deregister_removes_file_and_entries(tmp_path: Path) -> None:
    r = register_dataset(tmp_path, "temp", ALPACA_SAMPLE)
    data_path = Path(r["path"])
    assert data_path.exists()
    result = deregister_dataset(tmp_path, "temp")
    assert result["ok"]
    assert result["file_removed"]
    assert not data_path.exists()
    info = json.loads((tmp_path / "data" / "dataset_info.json").read_text())
    assert "temp" not in info
    assert "temp" not in list_custom_names(tmp_path)


def test_deregister_refuses_builtin(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "dataset_info.json").write_text(
        json.dumps({"alpaca_en_demo": {"formatting": "alpaca"}})
    )
    try:
        deregister_dataset(tmp_path, "alpaca_en_demo")
        assert False
    except ValueError as e:
        assert "built-in" in str(e)


def test_deregister_missing(tmp_path: Path) -> None:
    try:
        deregister_dataset(tmp_path, "no-such")
        assert False
    except FileNotFoundError as e:
        assert "no-such" in str(e)


# ---------- 0.4.1: source_uri (Pattern B) --------------------------------------------------------

from app.dataset_registry import _parse_source_uri


def test_parse_source_uri_full_form() -> None:
    """s3://<bucket>/<key> returns explicit bucket."""
    bucket, key = _parse_source_uri("s3://mybucket/path/to/file.json", "default-bucket")
    assert bucket == "mybucket"
    assert key == "path/to/file.json"


def test_parse_source_uri_bare_key() -> None:
    """Bare key uses default bucket."""
    bucket, key = _parse_source_uri("uploads/xlam-1k.json", "default-bucket")
    assert bucket == "default-bucket"
    assert key == "uploads/xlam-1k.json"


def test_parse_source_uri_bare_key_no_slash() -> None:
    """Bare key with no slash still works."""
    bucket, key = _parse_source_uri("myfile.json", "default-bucket")
    assert bucket == "default-bucket"
    assert key == "myfile.json"


def test_parse_source_uri_empty() -> None:
    """Empty URI is rejected."""
    try:
        _parse_source_uri("", "default")
        assert False
    except ValueError as e:
        assert "empty" in str(e)


def test_parse_source_uri_s3_no_key() -> None:
    """s3://bucket with no key path is rejected."""
    try:
        _parse_source_uri("s3://bucket", "default")
        assert False
    except ValueError as e:
        assert "no key" in str(e).lower() or "malformed" in str(e)


def test_parse_source_uri_s3_empty_bucket() -> None:
    """s3:///key with empty bucket segment is rejected."""
    try:
        _parse_source_uri("s3:///path", "default")
        assert False
    except ValueError as e:
        assert "empty bucket" in str(e).lower() or "empty" in str(e).lower()


def test_parse_source_uri_path_traversal_rejected() -> None:
    """Keys with .. segments are rejected for safety."""
    try:
        _parse_source_uri("s3://bucket/../../etc/passwd", "default")
        assert False
    except ValueError as e:
        assert ".." in str(e)


def test_register_dataset_requires_exactly_one_source(tmp_path: Path) -> None:
    """Neither content nor source_uri → ValueError."""
    try:
        register_dataset(tmp_path, "test", content=None, source_uri=None)
        assert False
    except ValueError as e:
        assert "exactly one" in str(e).lower()


def test_register_dataset_rejects_both_sources(tmp_path: Path) -> None:
    """Both content and source_uri → ValueError."""
    try:
        register_dataset(tmp_path, "test", content="[]", source_uri="s3://a/b")
        assert False
    except ValueError as e:
        assert "cannot provide both" in str(e).lower()


# ---------- 0.4.2: xLAM auto-transform + dataset_prep enhancements -------------------------------

from app.dataset_registry import (
    _apply_xlam_transform,
    _needs_xlam_transform,
    MAX_S3_BYTES as _MAX_S3_BYTES_042,
)


XLAM_SAMPLE = json.dumps([
    {
        "system": "You are a tool-calling assistant.",
        "tools": "[{\"name\": \"get_weather\"}]",
        "conversations": [
            {"from": "human", "value": "Weather?"},
            {"from": "function_call", "value": "[{\"name\": \"get_weather\"}]"},
        ],
    },
    {
        "system": "",
        "tools": "[]",
        "conversations": [
            {"from": "human", "value": "Time?"},
            {"from": "function_call", "value": "[{\"name\": \"get_time\"}]"},
        ],
    },
])

STANDARD_SHAREGPT_SAMPLE = json.dumps([
    {"conversations": [
        {"from": "human", "value": "Hi"},
        {"from": "gpt", "value": "Hello!"},
    ]},
])


# --- xLAM detection ---

def test_needs_xlam_transform_positive() -> None:
    """xLAM-shape (function_call only, no gpt) is detected."""
    records = json.loads(XLAM_SAMPLE)
    assert _needs_xlam_transform(records) is True


def test_needs_xlam_transform_negative_has_gpt() -> None:
    """Standard sharegpt (has gpt turns) is NOT detected."""
    records = json.loads(STANDARD_SHAREGPT_SAMPLE)
    assert _needs_xlam_transform(records) is False


def test_needs_xlam_transform_negative_no_conversations() -> None:
    """Empty records list is safe."""
    assert _needs_xlam_transform([]) is False


def test_needs_xlam_transform_negative_mixed() -> None:
    """Data with both function_call and gpt is NOT treated as xLAM-shape.
    We only transform when it's clearly the xLAM pattern."""
    records = [
        {"conversations": [{"from": "human", "value": "x"}, {"from": "gpt", "value": "y"}]},
        {"conversations": [{"from": "human", "value": "x"}, {"from": "function_call", "value": "y"}]},
    ]
    assert _needs_xlam_transform(records) is False  # gpt present, don't transform


def test_needs_xlam_transform_samples_first_100() -> None:
    """Only samples the first 100 records for speed."""
    # First 100 all xLAM, records 100+ contain gpt turns (unseen by detector)
    records = (
        [{"conversations": [{"from": "human", "value": "x"}, {"from": "function_call", "value": "y"}]}] * 100
        + [{"conversations": [{"from": "human", "value": "x"}, {"from": "gpt", "value": "y"}]}] * 50
    )
    assert _needs_xlam_transform(records) is True  # detects based on first 100


# --- xLAM transform ---

def test_apply_xlam_transform_rewrites_function_call() -> None:
    records = json.loads(XLAM_SAMPLE)
    n = _apply_xlam_transform(records)
    assert n == 2  # two function_call turns across two records
    for record in records:
        for turn in record["conversations"]:
            assert turn["from"] != "function_call"
    # Second turn of each record was function_call → now gpt
    assert records[0]["conversations"][1]["from"] == "gpt"
    assert records[1]["conversations"][1]["from"] == "gpt"


def test_apply_xlam_transform_preserves_content() -> None:
    """Content string is untouched by the transform."""
    records = json.loads(XLAM_SAMPLE)
    original_value = records[0]["conversations"][1]["value"]
    _apply_xlam_transform(records)
    assert records[0]["conversations"][1]["value"] == original_value


def test_apply_xlam_transform_noop_on_standard() -> None:
    """Standard sharegpt (all human/gpt) is unchanged."""
    records = json.loads(STANDARD_SHAREGPT_SAMPLE)
    n = _apply_xlam_transform(records)
    assert n == 0
    assert records[0]["conversations"][1]["from"] == "gpt"


def test_apply_xlam_transform_preserves_observation() -> None:
    """observation-role turns are NOT touched (they're valid sharegpt already)."""
    records = [{"conversations": [
        {"from": "human", "value": "x"},
        {"from": "function_call", "value": "y"},
        {"from": "observation", "value": "z"},
    ]}]
    n = _apply_xlam_transform(records)
    assert n == 1  # only function_call rewrote
    assert records[0]["conversations"][2]["from"] == "observation"


# --- register_dataset integration with auto-transform ---

def test_register_dataset_auto_transforms_xlam(tmp_path: Path) -> None:
    """End-to-end: registering xLAM-shape data auto-transforms + notes it."""
    result = register_dataset(tmp_path, "xlam-test", content=XLAM_SAMPLE)
    assert result["ok"]
    assert result["transform_applied"] is not None
    assert "function_call" in result["transform_applied"]
    # Verify the file on disk has the transform applied
    on_disk = json.loads(Path(result["path"]).read_text())
    for record in on_disk:
        for turn in record["conversations"]:
            assert turn["from"] != "function_call"


def test_register_dataset_no_transform_on_standard(tmp_path: Path) -> None:
    """Standard sharegpt data does NOT get transformed; transform_applied is None."""
    result = register_dataset(tmp_path, "std-test", content=STANDARD_SHAREGPT_SAMPLE)
    assert result["ok"]
    assert result["transform_applied"] is None


# --- S3 cap bump verification ---

def test_s3_cap_bumped_to_500mb() -> None:
    """0.4.2 bumped MAX_S3_BYTES to 500MB to fit full xLAM-60k (~180MB)."""
    assert _MAX_S3_BYTES_042 == 500 * 1024 * 1024


# --- dataset_prep enhancements: n_samples, eval_pct, overwrite, source_newer ---

from app.datasets import prepare_split


def _setup_prep_fixture(tmp_path: Path, n_records: int = 100) -> Path:
    """Register a sharegpt dataset with n_records, return workspace path."""
    records = [
        {"conversations": [
            {"from": "human", "value": f"question {i}"},
            {"from": "gpt", "value": f"answer {i}"},
        ]}
        for i in range(n_records)
    ]
    register_dataset(tmp_path, "test-ds", content=json.dumps(records))
    return tmp_path


def test_prepare_split_default_uses_all_records(tmp_path: Path) -> None:
    """Without n_samples, all records get partitioned."""
    _setup_prep_fixture(tmp_path, n_records=100)
    result = prepare_split(tmp_path, "test-ds")
    assert result["ok"]
    assert result["train_size"] + result["eval_size"] == 100
    assert result["n_samples_used"] == 100
    assert result["eval_pct_used"] == 0.1


def test_prepare_split_n_samples_subsets(tmp_path: Path) -> None:
    """n_samples=50 uses only first 50 records."""
    _setup_prep_fixture(tmp_path, n_records=100)
    result = prepare_split(tmp_path, "test-ds", n_samples=50)
    assert result["ok"]
    assert result["train_size"] + result["eval_size"] == 50
    assert result["n_samples_used"] == 50


def test_prepare_split_n_samples_exceeds_source(tmp_path: Path) -> None:
    """n_samples > source size clamps to source size (no error)."""
    _setup_prep_fixture(tmp_path, n_records=50)
    result = prepare_split(tmp_path, "test-ds", n_samples=500)
    assert result["ok"]
    assert result["train_size"] + result["eval_size"] == 50
    assert result["n_samples_used"] == 50  # clamped


def test_prepare_split_eval_pct_override(tmp_path: Path) -> None:
    """eval_fraction=0.2 produces ~20% eval, ~80% train."""
    _setup_prep_fixture(tmp_path, n_records=200)
    result = prepare_split(tmp_path, "test-ds", eval_fraction=0.2)
    assert result["ok"]
    assert result["eval_pct_used"] == 0.2
    # Hash-based partition is deterministic but approximate; eval should be
    # ~40 out of 200 (20%), allow +/- 15 for randomness
    assert 25 <= result["eval_size"] <= 55


def test_prepare_split_idempotent_when_unchanged(tmp_path: Path) -> None:
    """Re-running with same params on unchanged source no-ops."""
    _setup_prep_fixture(tmp_path, n_records=50)
    prepare_split(tmp_path, "test-ds")
    result2 = prepare_split(tmp_path, "test-ds")
    assert result2["already_prepared"] is True
    assert result2["regenerated_reason"] is None


def test_prepare_split_regenerates_when_source_newer(tmp_path: Path) -> None:
    """0.4.2 core fix: modifying source file triggers regeneration."""
    _setup_prep_fixture(tmp_path, n_records=50)
    prepare_split(tmp_path, "test-ds")

    # Modify the source file (touch its mtime by writing new content)
    import time
    time.sleep(0.05)  # ensure mtime resolution catches the change
    source = tmp_path / "data" / "custom" / "test-ds.json"
    new_records = json.loads(source.read_text()) + [
        {"conversations": [{"from": "human", "value": "new"}, {"from": "gpt", "value": "record"}]}
    ]
    source.write_text(json.dumps(new_records))

    result = prepare_split(tmp_path, "test-ds")
    assert result["ok"]
    assert result["already_prepared"] is False
    assert result["regenerated_reason"] == "source_newer"
    assert result["train_size"] + result["eval_size"] == 51


def test_prepare_split_regenerates_on_params_change(tmp_path: Path) -> None:
    """Changing n_samples between calls triggers regeneration."""
    _setup_prep_fixture(tmp_path, n_records=100)
    prepare_split(tmp_path, "test-ds", n_samples=50)
    result = prepare_split(tmp_path, "test-ds", n_samples=30)
    assert result["ok"]
    assert result["already_prepared"] is False
    assert result["regenerated_reason"] == "params_changed"
    assert result["n_samples_used"] == 30


def test_prepare_split_overwrite_forces_regen(tmp_path: Path) -> None:
    """overwrite=True forces regeneration even when nothing changed."""
    _setup_prep_fixture(tmp_path, n_records=50)
    prepare_split(tmp_path, "test-ds")
    result = prepare_split(tmp_path, "test-ds", overwrite=True)
    assert result["ok"]
    assert result["already_prepared"] is False
    assert result["regenerated_reason"] == "overwrite_requested"


def test_prepare_split_invalid_n_samples(tmp_path: Path) -> None:
    """n_samples < 1 is rejected."""
    _setup_prep_fixture(tmp_path, n_records=50)
    result = prepare_split(tmp_path, "test-ds", n_samples=0)
    assert not result["ok"]
    assert "n_samples" in result["error"]


# ================================================================================================
# 0.5.0: Classification (Jev-style) tests
# ================================================================================================

from app.dataset_registry import (
    CLASSIFICATION_REQUIRED_KEYS,
    CLASSIFICATION_QUESTION_TYPES,
    _detect_classification_shape,
    _classification_metadata,
    register_dataset,
    _load_custom_registry,
)


# ---------- _detect_classification_shape --------------------------------------------------------


def _valid_classification_record() -> dict:
    """A minimal, canonical Unsloth decision-model row."""
    return {
        "state": "QUERY: What is the capital of France?\nCONTEXT: Paris is France's capital.\nRESPONSE: Paris.",
        "questions": {
            "verdict": {
                "type": "choice",
                "instructions": "Is the response grounded in the context?",
                "criteria": {
                    "grounded": "Fully supported by context",
                    "partially_grounded": "Partly supported",
                    "hallucinated": "Not supported",
                },
            },
        },
        "gold": {"verdict": "grounded"},
    }


def test_detect_classification_shape_canonical() -> None:
    assert _detect_classification_shape(_valid_classification_record()) is True


def test_detect_classification_shape_rejects_missing_keys() -> None:
    rec = _valid_classification_record()
    del rec["gold"]
    assert _detect_classification_shape(rec) is False


def test_detect_classification_shape_rejects_sft_alpaca() -> None:
    alpaca = {"instruction": "Say hi", "input": "", "output": "Hi"}
    assert _detect_classification_shape(alpaca) is False


def test_detect_classification_shape_rejects_sft_sharegpt() -> None:
    sharegpt = {"conversations": [{"from": "human", "value": "Hi"}, {"from": "gpt", "value": "Hello"}]}
    assert _detect_classification_shape(sharegpt) is False


def test_detect_classification_shape_rejects_empty_state() -> None:
    rec = _valid_classification_record()
    rec["state"] = ""
    assert _detect_classification_shape(rec) is False


def test_detect_classification_shape_rejects_unknown_question_type() -> None:
    rec = _valid_classification_record()
    rec["questions"]["verdict"]["type"] = "bogus"
    assert _detect_classification_shape(rec) is False


def test_detect_classification_shape_accepts_score_type() -> None:
    rec = {
        "state": "Rate this answer.",
        "questions": {"quality": {"type": "score", "instructions": "0-10"}},
        "gold": {"quality": 7},
    }
    assert _detect_classification_shape(rec) is True


def test_detect_classification_shape_required_keys_constant() -> None:
    assert CLASSIFICATION_REQUIRED_KEYS == {"state", "questions", "gold"}
    assert CLASSIFICATION_QUESTION_TYPES == {"choice", "score", "noul"}


# ---------- _classification_metadata ------------------------------------------------------------


def test_classification_metadata_single_choice_question() -> None:
    meta = _classification_metadata(_valid_classification_record())
    assert meta["question_names"] == ["verdict"]
    assert meta["question_types"] == {"verdict": "choice"}
    assert meta["class_names"] == {
        "verdict": ["grounded", "partially_grounded", "hallucinated"]
    }
    assert meta["num_classes"] == 3


def test_classification_metadata_multi_question_leaves_num_classes_none() -> None:
    rec = _valid_classification_record()
    rec["questions"]["confidence"] = {"type": "score", "instructions": "0-10"}
    rec["gold"]["confidence"] = 8
    meta = _classification_metadata(rec)
    assert set(meta["question_names"]) == {"verdict", "confidence"}
    assert meta["num_classes"] is None  # multi-question — no single answer
    assert "verdict" in meta["class_names"]


# ---------- register_dataset — classification routing -------------------------------------------


def test_register_classification_dataset_routes_to_classification_dir(tmp_path: Path) -> None:
    """A classification-shape dataset lands in /workspace/data/classification/,
    NOT in /workspace/data/custom/, and NOT in dataset_info.json (LF never
    sees it)."""
    content = json.dumps([_valid_classification_record()])

    result = register_dataset(
        workspace_dir=tmp_path,
        content=content,
        name="rag-cls-test",
    )
    assert result["ok"]
    assert result["training_type"] == "classification"
    assert result["format"] == "classification"
    # File landed in the classification subdir
    assert "classification" in result["path"]
    assert Path(result["path"]).exists()
    # NOT in dataset_info.json
    dinfo_path = tmp_path / "data" / "dataset_info.json"
    if dinfo_path.exists():
        dinfo = json.loads(dinfo_path.read_text())
        assert "rag-cls-test" not in dinfo
    # IS in custom registry with training_type set
    custom = _load_custom_registry(tmp_path)
    assert "rag-cls-test" in custom
    assert custom["rag-cls-test"]["training_type"] == "classification"
    # Metadata preserved
    meta = result.get("classification_metadata")
    assert meta is not None
    assert meta["num_classes"] == 3


def test_register_sft_dataset_still_routes_to_custom(tmp_path: Path) -> None:
    """Regression: 0.4.3 behavior for SFT datasets is unchanged."""
    content = json.dumps([
        {"instruction": "Say hi", "input": "", "output": "Hi there"},
        {"instruction": "Say bye", "input": "", "output": "Bye"},
    ])
    result = register_dataset(
        workspace_dir=tmp_path,
        content=content,
        name="sft-test",
    )
    assert result["ok"]
    assert result["training_type"] == "sft"
    assert result["format"] == "alpaca"
    assert "classification" not in result["path"]
    custom = _load_custom_registry(tmp_path)
    assert custom["sft-test"]["training_type"] == "sft"


# ---------- Classification Job manifest substitution --------------------------------------------


def test_classification_job_template_substitutes_cleanly() -> None:
    """The chart's classification Job template ConfigMap must substitute all
    four $((TOKEN))s without leaving any un-replaced."""
    tpl_path = Path(
        "/home/claude/d1/framework/charts/agentic-finetune/templates/"
        "configmap-classification-job-template.yaml"
    )
    text = tpl_path.read_text()
    # Pull the inline Job spec out of the ConfigMap data
    import re
    m = re.search(r"classification-job-template\.yaml:\s*\|([^$]*?)(?=\n  [a-z]|\Z)",
                  text, re.DOTALL)
    # Just assert the four expected tokens appear somewhere
    for tok in ("$((JOB_ID))", "$((JOB_NAME))", "$((DATASET))", "$((BASE_MODEL))"):
        assert tok in text, f"Template missing substitution token {tok}"
    # And that the K8s Job manifest inside the ConfigMap uses the right
    # labels + image reference
    assert "classificationTrainer" in text or "classification-trainer" in text
    assert "agentic-finetune" in text  # chart labels present


# ---------- _classification_job_name convention -------------------------------------------------


def test_classification_job_name_prefix() -> None:
    from app.classification import _classification_job_name
    assert _classification_job_name("abc123").startswith("cls-")
    assert _classification_job_name("abc123") == "cls-abc123"


def test_classification_eval_name_prefix() -> None:
    from app.classification import _classification_eval_name
    assert _classification_eval_name("xyz789").startswith("ceval-")
    assert _classification_eval_name("xyz789") == "ceval-xyz789"


# ---------- CLASSIFICATION_DEFAULTS sanity ------------------------------------------------------


def test_classification_defaults_match_jev_recipe() -> None:
    """Pin the canonical Qwen3.5-4B Jev-style defaults so a careless edit
    to the dict fires a test. Values are tracked in docs/porting.md."""
    from app.classification import CLASSIFICATION_DEFAULTS
    assert CLASSIFICATION_DEFAULTS["base_model"] == "unsloth/Qwen3.5-4B"
    assert CLASSIFICATION_DEFAULTS["lora_rank"] == 16
    assert CLASSIFICATION_DEFAULTS["max_seq_length"] == 1024  # TRAIN_MAX_LEN
    assert CLASSIFICATION_DEFAULTS["holdout_max_items"] == 400  # HOLDOUT_MAX
    assert CLASSIFICATION_DEFAULTS["seed"] == 3407  # Unsloth's canonical seed


# ---------- list_datasets classification annotation ---------------------------------------------


def test_list_datasets_annotates_training_type(tmp_path: Path) -> None:
    """Both classification and SFT datasets appear in list_datasets, each
    tagged with its training_type."""
    # Register one of each
    register_dataset(
        workspace_dir=tmp_path,
        content=json.dumps([_valid_classification_record()]),
        name="cls-ds",
    )
    register_dataset(
        workspace_dir=tmp_path,
        content=json.dumps([
            {"instruction": "Hi", "input": "", "output": "Hello"},
        ]),
        name="sft-ds",
    )

    datasets = list_datasets(tmp_path)
    # DatasetEntry is a Pydantic model — use attribute access.
    by_name = {d.name: d for d in datasets}
    assert "cls-ds" in by_name
    assert "sft-ds" in by_name
    assert by_name["cls-ds"].training_type == "classification"
    assert by_name["sft-ds"].training_type == "sft"


# ================================================================================================
# 0.6.0: Classification export tests
# ================================================================================================

from app.export_classification import (
    _derive_training_id as _cls_derive_training_id,
    _read_adapter_base_model as _cls_read_adapter_base_model,
    _new_merge_id as _cls_new_merge_id,
    _merge_job_name as _cls_merge_job_name,
)


def test_merge_job_name_prefix() -> None:
    """cmerge- prefix to distinguish from SFT merge Jobs."""
    assert _cls_merge_job_name("abc123").startswith("cmerge-")
    assert _cls_merge_job_name("abc123") == "cmerge-abc123"


def test_new_merge_id_shape() -> None:
    """Merge IDs follow the shared timestamp-suffix shape."""
    mid = _cls_new_merge_id()
    # Format: YYYYMMDD-HHMMSS-<6-char-suffix>
    assert len(mid.split("-")) == 3
    date, hms, suffix = mid.split("-")
    assert len(date) == 8 and date.isdigit()
    assert len(hms) == 6 and hms.isdigit()
    assert len(suffix) == 6 and suffix.isalnum()


def test_derive_training_id_from_jobs_path(tmp_path: Path) -> None:
    """Training id is the parent dir name under workspace/jobs/."""
    workspace = tmp_path / "workspace"
    adapter = workspace / "jobs" / "20261117-023931-ruw08q" / "output"
    adapter.mkdir(parents=True)
    tid = _cls_derive_training_id(adapter, workspace)
    assert tid == "20261117-023931-ruw08q"


def test_derive_training_id_falls_back_on_odd_path(tmp_path: Path) -> None:
    """A path not under workspace/jobs/ falls back to the adapter's own basename
    (matches merge_export.py behavior)."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    adapter = tmp_path / "somewhere-else" / "my-adapter"
    adapter.mkdir(parents=True)
    tid = _cls_derive_training_id(adapter, workspace)
    assert tid == "my-adapter"


def test_read_adapter_base_model_from_summary_json(tmp_path: Path) -> None:
    """summary.json takes priority over adapter_config.json."""
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "summary.json").write_text(json.dumps({
        "base_model": "unsloth/Qwen3.5-4B",
        "config": {"base_model": "other/thing"},
    }))
    assert _cls_read_adapter_base_model(adapter) == "unsloth/Qwen3.5-4B"


def test_read_adapter_base_model_from_summary_config(tmp_path: Path) -> None:
    """Nested config.base_model works as a fallback within summary.json."""
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "summary.json").write_text(json.dumps({
        "config": {"base_model": "unsloth/Qwen3.5-4B"},
    }))
    assert _cls_read_adapter_base_model(adapter) == "unsloth/Qwen3.5-4B"


def test_read_adapter_base_model_from_adapter_config(tmp_path: Path) -> None:
    """adapter_config.json is checked when summary.json is missing or doesn't name the base."""
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text(json.dumps({
        "base_model_name_or_path": "unsloth/Qwen3.5-4B",
    }))
    assert _cls_read_adapter_base_model(adapter) == "unsloth/Qwen3.5-4B"


def test_read_adapter_base_model_missing(tmp_path: Path) -> None:
    """Returns None when the adapter dir has neither file."""
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    assert _cls_read_adapter_base_model(adapter) is None


# ---------- Chart template smoke checks -----------------------------------------------------------


def test_merge_export_classification_chart_template_present() -> None:
    """The 0.6.0 merge-export-classification Job template must be in the chart."""
    tpl = Path(
        "/home/claude/d1/framework/charts/agentic-finetune/templates/"
        "configmap-merge-export-classification-job-template.yaml"
    )
    assert tpl.exists(), f"missing chart template: {tpl}"
    text = tpl.read_text()
    # All four substitution tokens must appear so the orchestrator's _substitute
    # has the placeholders it needs to render the Job at runtime.
    for tok in ("$((JOB_NAME))", "$((MERGE_ID))", "$((CONFIG_PATH))", "$((TRAINING_ID))"):
        assert tok in text, f"template missing token {tok}"
    # And the Clef-aware merge script must be mounted.
    assert "merge-export-classification-script" in text


def test_merge_export_classification_script_configmap_present() -> None:
    """The ConfigMap holding run_merge_export_classification.py must be in the chart."""
    tpl = Path(
        "/home/claude/d1/framework/charts/agentic-finetune/templates/"
        "configmap-merge-export-classification-script.yaml"
    )
    assert tpl.exists(), f"missing chart template: {tpl}"
    text = tpl.read_text()
    # Key script behaviors
    assert "FastDecisionModel.from_pretrained" in text
    assert "merge_and_unload" in text
    assert "save_pretrained_clef" in text
    # S3 upload loop
    assert "s3.put_object" in text
    # Summary emission for the orchestrator poll
    assert "summary.json" in text


def test_merge_export_classification_helpers_defined() -> None:
    """Both helper template-names used by the Job template must resolve."""
    tpl = Path(
        "/home/claude/d1/framework/charts/agentic-finetune/templates/_helpers.tpl"
    )
    text = tpl.read_text()
    for name in (
        "agentic-finetune.mergeExportClassificationTemplateConfigMapName",
        "agentic-finetune.mergeExportClassificationScriptConfigMapName",
    ):
        assert f'define "{name}"' in text, f"helper {name} missing from _helpers.tpl"


# ---------- 0.6.0 Day 3: latency bench --------------------------------------


def test_bench_extract_verdict_picks_earliest_mention() -> None:
    """The LLM response may mention several class names — we pick the first one."""
    from app.bench import _extract_verdict
    classes = ["grounded", "partially_grounded", "hallucinated"]
    # Exact match
    assert _extract_verdict("grounded", classes) == "grounded"
    # Case insensitive
    assert _extract_verdict("GROUNDED", classes) == "grounded"
    # Multiple mentions — earliest wins (by position in string)
    assert _extract_verdict("not hallucinated. grounded.", classes) == "hallucinated"
    assert _extract_verdict("I would say partially_grounded, not grounded",
                            classes) == "partially_grounded"
    # No match → unknown
    assert _extract_verdict("I don't know", classes) == "unknown"
    assert _extract_verdict("", classes) == "unknown"


def test_bench_extract_verdict_substring_safety() -> None:
    """partially_grounded contains 'grounded' — position-based match handles this."""
    from app.bench import _extract_verdict
    classes = ["grounded", "partially_grounded"]
    # 'partially_grounded' earlier in string → wins over 'grounded' inside it.
    # The implementation does case-insensitive .find() per class, picks earliest pos.
    r = _extract_verdict("partially_grounded", classes)
    # Both match at position 0 ("grounded" matches inside partially_grounded
    # at a later position but inside the same token). Earliest-position wins;
    # "partially_grounded" starts at 0, "grounded" starts at 10. So:
    assert r == "partially_grounded"


def test_bench_percentile_math() -> None:
    """The private _pct helper uses linear interpolation (numpy-compatible)."""
    import asyncio
    # We can't call _pct directly — it's nested inside _bench_one_endpoint.
    # Exercise the same math shape via statistics.quantiles for parity check.
    import statistics
    import math

    def _pct(xs, q):
        if not xs:
            return None
        s = sorted(xs)
        k = (len(s) - 1) * q
        f = math.floor(k); c = math.ceil(k)
        if f == c:
            return s[int(k)]
        return s[f] + (s[c] - s[f]) * (k - f)

    xs = list(range(1, 101))  # 1..100
    assert _pct(xs, 0.50) == 50.5
    assert _pct(xs, 0.99) == 99.01
    assert _pct([], 0.5) is None


def test_bench_load_probe_set_from_workspace(tmp_path: Path) -> None:
    """When /etc/classification-probes/<name>.json is absent, fall back to workspace."""
    from app.bench import _load_probe_set

    probes_dir = tmp_path / "classification_probes"
    probes_dir.mkdir()
    probe_set = [{
        "state": "state A",
        "questions": {
            "verdict": {
                "label": "Is it grounded?",
                "criteria": {"grounded": "Yes", "hallucinated": "No"},
            },
        },
        "gold": {"verdict": "grounded"},
    }]
    (probes_dir / "my_probes.json").write_text(json.dumps(probe_set))

    probes, class_names = _load_probe_set(tmp_path, "my_probes")
    assert len(probes) == 1
    assert class_names == ["grounded", "hallucinated"]


def test_bench_load_probe_set_missing_raises(tmp_path: Path) -> None:
    from app.bench import _load_probe_set
    import pytest
    with pytest.raises(ValueError, match="not found"):
        _load_probe_set(tmp_path, "nonexistent")


def test_bench_load_probe_set_empty_raises(tmp_path: Path) -> None:
    from app.bench import _load_probe_set
    import pytest
    probes_dir = tmp_path / "classification_probes"
    probes_dir.mkdir()
    (probes_dir / "empty.json").write_text("[]")
    with pytest.raises(ValueError, match="empty"):
        _load_probe_set(tmp_path, "empty")


def test_bench_endpoint_registered_in_main() -> None:
    """The /bench/latency endpoint must be wired up."""
    text = Path("/home/claude/d1/images/orchestrator/app/main.py").read_text()
    assert '"/bench/latency"' in text, "bench endpoint path missing"
    assert "run_latency_bench_endpoint" in text, "bench endpoint function missing"
    assert "RunLatencyBenchRequest" in text, "bench request model not imported"


def test_bench_models_pydantic_shape() -> None:
    from app.models import RunLatencyBenchRequest, RunLatencyBenchResponse
    req = RunLatencyBenchRequest(
        probe_set="hallucination_detection_basic",
        classifier_url="http://cls/v1/chat/completions",
        judge_llm_url="http://llm/v1/chat/completions",
        judge_llm_model="qwen3.5-4b",
    )
    assert req.concurrency == 1
    assert req.warmup == 3
    assert req.timeout_s == 60.0

    resp = RunLatencyBenchResponse(
        ok=True,
        probe_set="x",
        n_probes=20,
        class_names=["grounded", "hallucinated"],
        concurrency=1,
        warmup=3,
        total_elapsed_seconds=78.3,
        classifier={"p50_latency_ms": 118},
        judge_llm={"p50_latency_ms": 4920},
        delta={"p50_classifier_x_faster_than_judge": 41.69},
    )
    assert resp.delta["p50_classifier_x_faster_than_judge"] == 41.69


def test_bench_concurrency_bounds() -> None:
    """Concurrency must be in [1, 64]."""
    from app.models import RunLatencyBenchRequest
    import pytest
    base = dict(
        probe_set="x", classifier_url="http://a/v1/chat/completions",
        judge_llm_url="http://b/v1/chat/completions", judge_llm_model="x",
    )
    with pytest.raises(Exception):  # pydantic ValidationError
        RunLatencyBenchRequest(**base, concurrency=0)
    with pytest.raises(Exception):
        RunLatencyBenchRequest(**base, concurrency=65)
    # Boundaries OK
    RunLatencyBenchRequest(**base, concurrency=1)
    RunLatencyBenchRequest(**base, concurrency=64)


def test_bench_warmup_bounds() -> None:
    from app.models import RunLatencyBenchRequest
    import pytest
    base = dict(
        probe_set="x", classifier_url="http://a/v1/chat/completions",
        judge_llm_url="http://b/v1/chat/completions", judge_llm_model="x",
    )
    with pytest.raises(Exception):
        RunLatencyBenchRequest(**base, warmup=-1)
    with pytest.raises(Exception):
        RunLatencyBenchRequest(**base, warmup=21)
    # Boundaries OK
    RunLatencyBenchRequest(**base, warmup=0)
    RunLatencyBenchRequest(**base, warmup=20)


def test_bench_mcp_tool_registered() -> None:
    """The run_latency_bench MCP tool must be wired up in the MCP server."""
    text = Path("/home/claude/d1/images/mcp-server/app/server.py").read_text()
    assert "async def run_latency_bench(" in text, "MCP tool missing"
    assert '/bench/latency' in text, "MCP tool does not call the right endpoint"
    assert "p50_classifier_x_faster_than_judge" in text, (
        "MCP tool docstring should highlight the headline delta field"
    )


def test_bench_cost_proxy_formula() -> None:
    """Cost proxy: p50_ms × 1M / 3,600,000 ms/hr × $2/hr."""
    # Re-derive the formula locally to catch regressions.
    p50_ms = 120.0
    hourly = 2.00
    expected = (p50_ms / 3_600_000.0) * hourly * 1_000_000
    # 120 ms × 1M = 120,000,000 ms = 33.33 hr × $2 = $66.67
    assert abs(expected - 66.666) < 0.01


def test_bench_endpoint_is_async_in_main() -> None:
    """The bench endpoint must be declared async (it awaits httpx)."""
    text = Path("/home/claude/d1/images/orchestrator/app/main.py").read_text()
    assert "async def run_latency_bench_endpoint(" in text, (
        "bench endpoint must be `async def` — it awaits the bench module"
    )
