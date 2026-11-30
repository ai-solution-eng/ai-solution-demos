#!/usr/bin/env python3
"""Entrypoint for the Jev-style classification training Job.

Reads a config JSON from argv[1] (written by the agentic-finetune
orchestrator's classification Job template) and runs the full
Unsloth decision-model pipeline: train, calibrate, final eval, save.

Validated against Unsloth 2026.10.9. If the Unsloth API moves, update
this file.

Config shape:

  {
    "run_id": "20261027-abc123",
    "dataset_file": "/workspace/data/custom/ragtruth-5k.json",
    "base_model": "unsloth/Qwen3.5-4B",
    "lora_rank": 16,
    "learning_rate": 2e-4,
    "head_learning_rate": 1e-4,
    "max_steps": 500,
    "per_device_train_batch_size": 8,
    "gradient_accumulation_steps": 2,
    "eval_steps": 50,
    "holdout_fraction": 0.1,
    "holdout_max_items": 400,
    "max_seq_length": 1024,
    "seed": 3407,
    "output_dir": "/workspace/jobs/20261027-abc123/output/"
  }

Dataset file: a JSON array of rows in Unsloth FastDecisionModel.build_dataset
format:
  {"state": "...", "questions": {...}, "gold": {...}}

Writes to output_dir/:
  - adapter_config.json           (standard PEFT LoRA adapter)
  - adapter_model.safetensors
  - Clef decision-head checkpoint (via save_pretrained_clef)
  - calibration.json              (temperature + metrics from calibrate())
  - eval_metrics.json             (final evaluate() output)
  - summary.json                  (our rolled-up run summary)
  - training_loss.png

Exits 0 on success, 1 on failure.
"""

import json
import os
import sys
import time
import traceback
from pathlib import Path


# 0.5.1: TLS setup for corporate TLS-inspection proxies (Zscaler et al.).
# We run this BEFORE importing any HF-adjacent module, because httpx's
# default SSL context is frozen at import time.
#
# If /etc/zscaler-root-cert/zscaler_root.crt is mounted (or any CA file
# at CA_MOUNT_PATH), merge it into certifi's bundle AND into the system
# cert store so that:
#   - Python httpx (hardcodes certifi.where()) can verify Zscaler
#   - Python requests / curl / urllib3 (read SSL_CERT_FILE etc.) work
#   - CDN redirects (e.g. aws.cdn.hf.co) that bypass Zscaler MITM still
#     resolve via the distro's system CA bundle, by building a COMBINED
#     bundle rather than replacing the system one with Zscaler-only.
def _setup_corporate_tls() -> None:
    ca = os.environ.get("CA_MOUNT_PATH", "/etc/zscaler-root-cert/zscaler_root.crt")
    if not os.path.exists(ca) or os.path.getsize(ca) == 0:
        print("[WRAP: no CA mount, continuing]", flush=True)
        return

    # 1. Append into certifi.where() so httpx trusts Zscaler.
    try:
        import certifi
        with open(ca, "rb") as src, open(certifi.where(), "ab") as dst:
            dst.write(b"\n"); dst.write(src.read())
        print("[WRAP: appended CA to certifi]", flush=True)
    except Exception as e:
        print(f"[WRAP: certifi append failed: {e}]", flush=True)

    # 2. Build a combined system+Zscaler bundle so that *both* Zscaler-MITM
    #    hosts (huggingface.co metadata) and non-MITM hosts (aws.cdn.hf.co
    #    download redirects) verify. Env-override order: Debian-style first,
    #    then RHEL-style.
    for base in (
        "/etc/ssl/certs/ca-certificates.crt",      # Debian/Ubuntu
        "/etc/pki/tls/certs/ca-bundle.crt",        # RHEL/Rocky
    ):
        if os.path.isfile(base):
            combined = "/tmp/combined-ca-bundle.crt"
            try:
                with open(base, "rb") as b, open(ca, "rb") as z, \
                     open(combined, "wb") as out:
                    out.write(b.read()); out.write(b"\n"); out.write(z.read())
                os.environ["SSL_CERT_FILE"] = combined
                os.environ["REQUESTS_CA_BUNDLE"] = combined
                os.environ["CURL_CA_BUNDLE"] = combined
                print("[WRAP: combined CA bundle active]", flush=True)
            except Exception as e:
                print(f"[WRAP: combined bundle build failed: {e}]", flush=True)
            break
    else:
        print("[WRAP: no base system bundle found; env CA vars unchanged]", flush=True)

    # 3. hf_xet (Rust client) has its own trust handling; disable it and
    #    fall back to the plain httpx download path that our combined
    #    bundle covers.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


_setup_corporate_tls()


def main() -> int:
    if len(sys.argv) < 2:
        print("ERROR: config path required", file=sys.stderr)
        return 1

    config_path = Path(sys.argv[1])
    config = json.loads(config_path.read_text())
    print(f"[classification_trainer] Config: {config}", flush=True)

    output_dir = Path(config["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    # Deferred imports — big modules, fail fast with a clean message if
    # the Unsloth version doesn't match what we validated against.
    try:
        from unsloth.models.decision import (
            FastDecisionModel,
            DecisionTrainer,
            is_bfloat16_supported,
            save_pretrained_clef,
            QUESTION_TYPES,
        )
        from transformers import TrainingArguments
    except ImportError as e:
        print(
            f"[classification_trainer] FATAL: Unsloth missing decision API: {e}",
            file=sys.stderr,
        )
        print(
            "Expected Unsloth 2026.10.9+ with unsloth.models.decision.FastDecisionModel.",
            file=sys.stderr,
        )
        return 1

    print(
        f"[classification_trainer] QUESTION_TYPES available: {QUESTION_TYPES}",
        flush=True,
    )

    # 1. Load the dataset
    print(f"[classification_trainer] Loading dataset {config['dataset_file']}", flush=True)
    dataset_rows = json.loads(Path(config["dataset_file"]).read_text())
    print(f"[classification_trainer] Loaded {len(dataset_rows)} rows", flush=True)

    # 2. Load the base model with FastDecisionModel
    print(f"[classification_trainer] Loading base model {config['base_model']}", flush=True)
    t0 = time.time()
    model, tokenizer = FastDecisionModel.from_pretrained(
        model_name=config["base_model"],
        max_seq_length=config.get("max_seq_length", 1024),
        load_in_4bit=True,
        random_state=config.get("seed", 3407),
    )
    print(f"[classification_trainer] Base model loaded in {time.time() - t0:.1f}s", flush=True)

    # 3. Attach LoRA adapter — validated kwarg names from installed API
    model = FastDecisionModel.get_peft_model(
        model,
        r=config.get("lora_rank", 16),
        lora_alpha=config.get("lora_rank", 16),
        lora_dropout=0,
        use_gradient_checkpointing="unsloth",
        random_state=config.get("seed", 3407),
    )

    # 4. Build the Unsloth training items (handles tokenization and option
    #    encoding — see FastDecisionModel.build_dataset signature)
    items, build_report = FastDecisionModel.build_dataset(
        dataset_rows, tokenizer, model
    )
    print(f"[classification_trainer] Dataset built: {build_report}", flush=True)

    # 5. Split holdout — note kwarg name is `fraction` (not eval_fraction)
    #    and `max_items` (not max_eval_items). Capped at HOLDOUT_MAX=400.
    train_items, eval_items = FastDecisionModel.split_holdout(
        items,
        seed=config.get("seed", 3407),
        fraction=config.get("holdout_fraction", 0.1),
        max_items=config.get("holdout_max_items", 400),
    )
    print(
        f"[classification_trainer] Train: {len(train_items)}, "
        f"Eval: {len(eval_items)}",
        flush=True,
    )

    # 6. Trainer.
    #
    # 0.5.1: transformers 5.x refactored the TrainingArguments + Trainer
    # signatures. Several longstanding kwargs were dropped, moved, or
    # renamed (e.g. `tokenizer=` → `processing_class=` in Trainer;
    # `warmup_ratio` + `lr_scheduler_type` removed from the base
    # TrainingArguments in favor of a scheduler config). Rather than pin
    # the trainer image's transformers version, we introspect what the
    # installed classes accept and drop anything they don't. Defaults
    # kick in for any kwarg we can't pass.
    import inspect as _inspect

    def _accepts(cls, name: str) -> bool:
        try:
            params = _inspect.signature(cls.__init__).parameters
        except (ValueError, TypeError):
            return True  # can't introspect — be optimistic
        if name in params:
            return True
        return any(
            p.kind == _inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    _ta_wanted = {
        "output_dir": str(output_dir),
        "per_device_train_batch_size": config.get("per_device_train_batch_size", 8),
        "gradient_accumulation_steps": config.get("gradient_accumulation_steps", 2),
        "max_steps": config.get("max_steps", 500),
        "learning_rate": config.get("learning_rate", 2e-4),
        "logging_steps": 10,
        "eval_strategy": "steps",
        "evaluation_strategy": "steps",  # <4.46 fallback
        "eval_steps": config.get("eval_steps", 50),
        "save_strategy": "no",
        "bf16": is_bfloat16_supported(),
        "fp16": not is_bfloat16_supported(),
        "warmup_ratio": 0.03,
        "lr_scheduler_type": "linear",
        "seed": config.get("seed", 3407),
        "report_to": "none",
    }
    _ta_kwargs = {k: v for k, v in _ta_wanted.items() if _accepts(TrainingArguments, k)}
    # eval_strategy and evaluation_strategy are the same arg at different
    # transformers versions; never pass both.
    if "eval_strategy" in _ta_kwargs and "evaluation_strategy" in _ta_kwargs:
        _ta_kwargs.pop("evaluation_strategy")
    _ta_dropped = sorted(set(_ta_wanted) - set(_ta_kwargs) - {"evaluation_strategy"})
    if _ta_dropped:
        print(
            f"[classification_trainer] TrainingArguments dropped kwargs "
            f"(unsupported in this transformers): {_ta_dropped}",
            flush=True,
        )
    training_args = TrainingArguments(**_ta_kwargs)

    _dt_wanted = {
        "model": model,
        "args": training_args,
        "train_dataset": train_items,
        "eval_dataset": eval_items,
        "tokenizer": tokenizer,
        "processing_class": tokenizer,  # transformers 4.46+: tokenizer → processing_class
        "head_learning_rate": config.get("head_learning_rate", 1e-4),
    }
    _dt_kwargs = {k: v for k, v in _dt_wanted.items() if _accepts(DecisionTrainer, k)}
    if "tokenizer" in _dt_kwargs and "processing_class" in _dt_kwargs:
        # Prefer processing_class on newer signatures.
        _dt_kwargs.pop("tokenizer")
    # 0.5.1: pass datasets at __init__ time. transformers 5.x validates
    # args.eval_strategy against whether eval_dataset was supplied via
    # __init__ (not via post-construction attribute assignment), so the
    # old "assign after" trick now fails with
    # "You have set args.eval_strategy to STEPS but you didn't pass an eval_dataset".
    trainer = DecisionTrainer(**_dt_kwargs)

    # 7. Train
    print("[classification_trainer] Starting training", flush=True)
    t0 = time.time()
    train_result = trainer.train()
    train_time = time.time() - t0
    print(f"[classification_trainer] Training completed in {train_time:.1f}s", flush=True)

    # 8. Calibrate — built-in! No separate Job needed. Fits a temperature
    #    scaler on the eval items.
    print("[classification_trainer] Running calibration", flush=True)
    FastDecisionModel.for_inference(model)
    calibration = FastDecisionModel.calibrate(model, tokenizer, eval_items)
    print(f"[classification_trainer] Calibration: {calibration}", flush=True)
    (output_dir / "calibration.json").write_text(json.dumps(calibration, indent=2, default=str))

    # 9. Final eval — also built-in
    print("[classification_trainer] Running final eval", flush=True)
    eval_metrics = FastDecisionModel.evaluate(model, tokenizer, eval_items)
    print(f"[classification_trainer] Eval: {eval_metrics}", flush=True)
    (output_dir / "eval_metrics.json").write_text(json.dumps(eval_metrics, indent=2, default=str))

    # 10. Save adapter + Clef decision head + question schema
    print("[classification_trainer] Saving adapter + Clef head", flush=True)
    model.save_pretrained(str(output_dir))
    tokenizer.save_pretrained(str(output_dir))

    # 0.6.0: also write the question schema from the first training row so
    # the classifier-server image can rebuild the exact prompt FastDecisionModel
    # expected at training time. Required by images/classifier-server at
    # load() time; without it the server falls back to a hardcoded default
    # hallucination schema (good enough for RAGTruth, wrong for anything else).
    if dataset_rows:
        _schema_payload = {
            "questions": dataset_rows[0].get("questions", {}),
            "source": "run_classification_training.py (first-row schema)",
            "n_train_rows_seen": len(dataset_rows),
        }
        (output_dir / "classification_schema.json").write_text(
            json.dumps(_schema_payload, indent=2)
        )
        print(
            f"[classification_trainer] Wrote classification_schema.json "
            f"({len(_schema_payload['questions'])} question(s))",
            flush=True,
        )
    # save_pretrained_clef writes the specialized decision-head checkpoint
    # alongside the adapter so inference can reconstruct the full model.
    #
    # Signature in Unsloth 2026.11.4: save_pretrained_clef(model,
    # save_directory, tokenizer). Earlier drafts guessed the arg order
    # wrong — explicit keywords here so it can't silently swap again.
    try:
        save_pretrained_clef(model, save_directory=str(output_dir), tokenizer=tokenizer)
    except TypeError:
        # Fallback for older signatures that use positional-only or a
        # different kwarg name. Introspection before falling back avoids
        # a second bad guess.
        import inspect as _inspect
        _params = _inspect.signature(save_pretrained_clef).parameters
        _kwargs = {}
        for _k, _v in [
            ("save_directory", str(output_dir)),
            ("tokenizer", tokenizer),
            ("output_dir", str(output_dir)),
            ("processor", tokenizer),
        ]:
            if _k in _params and _k not in _kwargs:
                _kwargs[_k] = _v
        print(f"[classification_trainer] save_pretrained_clef retry kwargs: "
              f"{sorted(_kwargs)}", flush=True)
        save_pretrained_clef(model, **_kwargs)
    print(f"[classification_trainer] Saved to {output_dir}", flush=True)

    # 11. Summary
    summary = {
        "run_id": config["run_id"],
        "base_model": config["base_model"],
        "n_train": len(train_items),
        "n_eval": len(eval_items),
        "train_time_seconds": train_time,
        "train_loss": (
            float(train_result.training_loss)
            if hasattr(train_result, "training_loss") else None
        ),
        "calibration": calibration,
        "eval_metrics": eval_metrics,
        "config": config,
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print("[classification_trainer] Summary written", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"[classification_trainer] FATAL: {type(e).__name__}: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
