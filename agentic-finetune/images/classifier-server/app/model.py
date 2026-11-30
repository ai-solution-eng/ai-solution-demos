"""Model loading + inference wrapper.

Loads a Clef-format adapter once at boot, keeps it hot. Exposes a single
`classify(state)` call that returns verdict + probabilities + per-call latency.

The decision head is single-question single-choice by design (the training
schema has exactly one "verdict" question with class-labeled criteria).
Multi-question classifiers aren't supported in 0.6.0 — the demo use case
is 3-way hallucination detection.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("classifier-server.model")


# ---------- corporate TLS setup (mirrors run_classification_training.py) -----


def _setup_corporate_tls() -> None:
    """Fold a mounted corporate-proxy CA into certifi + system bundle before
    any HF-adjacent import. No-op if the mount is absent or empty.
    """
    ca = os.environ.get("CA_MOUNT_PATH", "/etc/zscaler-root-cert/zscaler_root.crt")
    if not os.path.exists(ca) or os.path.getsize(ca) == 0:
        log.info("[WRAP: no CA mount, continuing]")
        return
    try:
        import certifi
        with open(ca, "rb") as src, open(certifi.where(), "ab") as dst:
            dst.write(b"\n"); dst.write(src.read())
        log.info("[WRAP: appended CA to certifi]")
    except Exception as e:
        log.warning(f"[WRAP: certifi append failed: {e}]")
    for base in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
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
                log.info("[WRAP: combined CA bundle active]")
            except Exception as e:
                log.warning(f"[WRAP: combined bundle build failed: {e}]")
            break
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


# Must run before any import that initializes an HF/httpx SSL context.
_setup_corporate_tls()


# ---------- module globals, populated in load() ------------------------------


_model = None
_tokenizer = None
_questions: dict[str, Any] = {}
_verdict_key: str = "verdict"
_class_names: list[str] = []
_calibration: dict[str, Any] = {}


# ---------- public API -------------------------------------------------------


def load(model_path: str) -> dict[str, Any]:
    """Load the adapter + head from `model_path`, build the question schema,
    warm the model up.

    Returns a small dict with the resolved schema for /healthz to expose.
    """
    global _model, _tokenizer, _questions, _verdict_key, _class_names, _calibration

    from unsloth.models.decision import FastDecisionModel

    path = Path(model_path)
    log.info(f"loading classifier from {path}")

    # 1. Model + tokenizer. Loading from the exported directory restores the
    #    merged base + LoRA adapter + Clef decision head in one call.
    _model, _tokenizer = FastDecisionModel.from_pretrained(str(path))
    FastDecisionModel.for_inference(_model)

    # 2. Question schema. At export time the training entrypoint writes
    #    classification_schema.json alongside the adapter; it contains the
    #    question (name + type + criteria + instructions) exactly as the
    #    training data had it. This is what FastDecisionModel.predict needs
    #    to assemble the prompt and interpret the head's output.
    schema_path = path / "classification_schema.json"
    if schema_path.exists():
        schema = json.loads(schema_path.read_text())
        _questions = schema.get("questions", {})
    else:
        log.warning(
            "classification_schema.json not found in model dir — falling back "
            "to a default hallucination_detection schema. For arbitrary "
            "classifier adapters, export with classification_schema.json present."
        )
        _questions = _default_hallucination_schema()

    if not _questions:
        raise RuntimeError(
            "No question schema found. Cannot serve classification requests."
        )

    # Single-question single-choice contract (0.6.0 scope).
    _verdict_key = next(iter(_questions.keys()))
    verdict_q = _questions[_verdict_key]
    if verdict_q.get("type") != "choice":
        raise RuntimeError(
            f"Question type {verdict_q.get('type')!r} not supported in 0.6.0. "
            "Only 'choice' questions are served; 'score' and 'noul' are deferred."
        )
    _class_names = list(verdict_q.get("criteria", {}).keys())
    if not _class_names:
        raise RuntimeError(f"Question {_verdict_key!r} has no criteria/classes.")

    # 3. Optional calibration (temperature-scaled head). Written by the
    #    trainer's save step as calibration.json. If absent we serve raw logits.
    cal_path = path / "calibration.json"
    if cal_path.exists():
        try:
            _calibration = json.loads(cal_path.read_text())
            log.info(f"loaded calibration: {_calibration}")
        except json.JSONDecodeError:
            log.warning("calibration.json present but not valid JSON; ignoring")

    # 4. Warmup — run N throwaway inferences so the first real request isn't
    #    dominated by JIT compile.
    n_warmup = int(os.environ.get("WARMUP_REQUESTS", "1"))
    warmup_state = (
        "QUERY: warmup\n"
        "CONTEXT: this is a warmup request to pre-compile the model.\n"
        "RESPONSE: warming up."
    )
    log.info(f"running {n_warmup} warmup request(s)")
    for _ in range(n_warmup):
        _predict_raw(warmup_state)
    log.info("warmup complete; server ready")

    return {
        "model_path": str(path),
        "verdict_question": _verdict_key,
        "class_names": _class_names,
        "num_classes": len(_class_names),
        "has_calibration": bool(_calibration),
    }


def classify(state: str) -> dict[str, Any]:
    """Run inference on a single state. Returns verdict + probs + latency_ms.

    Thread-safe for callers but the underlying model call is serial — the
    GPU can't actually parallelize across threads. Callers should rely on
    FastAPI's single-worker + async IO model.
    """
    if _model is None:
        raise RuntimeError("Model not loaded. load() must be called at startup.")

    t0 = time.perf_counter()
    raw = _predict_raw(state)
    latency_ms = (time.perf_counter() - t0) * 1000.0

    # FastDecisionModel.predict returns a mapping of question_name → result.
    # For a choice question, result has 'prediction' (the chosen label) and
    # 'probabilities' (a dict of label → probability). Exact field names
    # depend on Unsloth version; we probe defensively.
    q_result = raw[_verdict_key] if _verdict_key in raw else next(iter(raw.values()))
    verdict = (
        q_result.get("prediction")
        or q_result.get("verdict")
        or q_result.get("choice")
        or (max(q_result["probabilities"].items(), key=lambda kv: kv[1])[0]
            if "probabilities" in q_result else None)
    )
    probs = q_result.get("probabilities") or q_result.get("probs") or {}
    if isinstance(probs, list):
        probs = dict(zip(_class_names, probs))
    confidence = probs.get(verdict, max(probs.values()) if probs else 0.0)

    return {
        "verdict": verdict,
        "probs": {c: float(probs.get(c, 0.0)) for c in _class_names},
        "confidence": float(confidence),
        "latency_ms": latency_ms,
    }


def class_names() -> list[str]:
    return list(_class_names)


def verdict_question() -> str:
    return _verdict_key


# ---------- internals --------------------------------------------------------


def _predict_raw(state: str):
    from unsloth.models.decision import FastDecisionModel
    return FastDecisionModel.predict(_model, _tokenizer, state, _questions)


def _default_hallucination_schema() -> dict[str, Any]:
    """Default schema used when classification_schema.json is missing.
    Matches the ragtruth-halluc-3class training data verbatim so adapters
    trained against it serve correctly even without the exported schema file.
    """
    return {
        "verdict": {
            "type": "choice",
            "instructions": (
                "Classify the response as grounded (fully supported by context), "
                "partially_grounded (some unsupported claims), or hallucinated "
                "(significantly unsupported)."
            ),
            "criteria": {
                "grounded": "Every factual claim in the response is directly supported by the context.",
                "partially_grounded": "Most claims are supported but the response contains minor unsupported details.",
                "hallucinated": "The response contains claims that contradict the context or are entirely baseless.",
            },
        }
    }
