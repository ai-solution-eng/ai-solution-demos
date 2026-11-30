"""FastAPI entrypoint for the classifier-server.

Loads the adapter at startup, then exposes two scoring endpoints plus
health + metrics. The two scoring endpoints wrap the same underlying
call — the OpenAI-compat path exists so existing LLM-judge clients
can be pointed at this URL unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field

from . import __version__
from . import model

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("classifier-server")


# ---------- Prometheus metrics ----------------------------------------------


REQ_COUNT = Counter(
    "classifier_requests_total",
    "Total classify requests by endpoint and verdict.",
    labelnames=("endpoint", "verdict"),
)
REQ_LATENCY = Histogram(
    "classifier_request_latency_ms",
    "Per-request latency in milliseconds (model-inference portion only).",
    labelnames=("endpoint",),
    buckets=(10, 25, 50, 100, 150, 200, 300, 500, 1000, 2500, 5000, 10000),
)


# ---------- request / response models ---------------------------------------


class ClassifyRequest(BaseModel):
    state: str = Field(..., description="The input string to classify. "
                                        "Typically 'QUERY: ...\\nCONTEXT: ...\\nRESPONSE: ...'.")


class ClassifyResponse(BaseModel):
    verdict: str
    probs: dict[str, float]
    confidence: float
    latency_ms: float


# ---------- OpenAI-compat shapes --------------------------------------------
#
# Trimmed to the fields a real caller actually uses. We accept anything
# extra via Pydantic's model_config = {"extra": "allow"} but ignore it.


class OAIMessage(BaseModel):
    role: str
    content: str


class OAIChatCompletionRequest(BaseModel):
    model: str
    messages: list[OAIMessage]
    # Extras (temperature, max_tokens, etc.) are accepted and ignored —
    # classification is a deterministic one-shot call.
    model_config = {"extra": "allow"}


class OAIChoiceMessage(BaseModel):
    role: str = "assistant"
    content: str


class OAIChoice(BaseModel):
    index: int = 0
    message: OAIChoiceMessage
    finish_reason: str = "stop"


class OAIUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class OAIChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[OAIChoice]
    usage: OAIUsage


# ---------- app lifecycle ---------------------------------------------------


app = FastAPI(
    title="agentic-finetune classifier-server",
    version=__version__,
    description="Serves a Clef-format classification adapter trained via agentic-finetune.",
)

# Serial inference — one GPU, one call at a time.
_executor = ThreadPoolExecutor(max_workers=1)
_schema_info: dict[str, Any] = {}


@app.on_event("startup")
def _startup() -> None:
    model_path = os.environ.get("MODEL_PATH", "/mnt/models")
    log.info(f"classifier-server {__version__} starting; MODEL_PATH={model_path}")
    global _schema_info
    _schema_info = model.load(model_path)
    log.info(f"ready; serving verdict={_schema_info['verdict_question']!r} "
             f"over {_schema_info['class_names']}")


# ---------- endpoints -------------------------------------------------------


@app.post("/classify", response_model=ClassifyResponse)
async def classify(req: ClassifyRequest) -> ClassifyResponse:
    """Native classification endpoint."""
    if not req.state or not req.state.strip():
        raise HTTPException(status_code=400, detail="'state' must be non-empty")

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(_executor, model.classify, req.state)
    except Exception as e:
        log.exception("classify failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}") from e

    REQ_COUNT.labels(endpoint="classify", verdict=result["verdict"]).inc()
    REQ_LATENCY.labels(endpoint="classify").observe(result["latency_ms"])
    return ClassifyResponse(**result)


@app.post("/v1/chat/completions", response_model=OAIChatCompletionResponse)
async def chat_completions(
    req: OAIChatCompletionRequest, response: Response,
) -> OAIChatCompletionResponse:
    """OpenAI-compat wrapper. Pulls the state out of the last user message,
    runs classification, returns the verdict as the assistant's content.

    Set `X-Classifier-Confidence` and `X-Classifier-Latency-Ms` response
    headers so clients that care about probs can still read them.
    """
    user_msgs = [m for m in req.messages if m.role == "user"]
    if not user_msgs:
        raise HTTPException(
            status_code=400,
            detail="At least one user message is required (its content is the state to classify).",
        )
    state = user_msgs[-1].content
    if not state or not state.strip():
        raise HTTPException(status_code=400, detail="Last user message is empty.")

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(_executor, model.classify, state)
    except Exception as e:
        log.exception("chat_completions failed")
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}") from e

    REQ_COUNT.labels(endpoint="chat_completions", verdict=result["verdict"]).inc()
    REQ_LATENCY.labels(endpoint="chat_completions").observe(result["latency_ms"])

    # Extra info for clients that read headers (our bench tool does).
    response.headers["X-Classifier-Confidence"] = f"{result['confidence']:.4f}"
    response.headers["X-Classifier-Latency-Ms"] = f"{result['latency_ms']:.2f}"
    response.headers["X-Classifier-Probs"] = ",".join(
        f"{k}:{v:.4f}" for k, v in result["probs"].items()
    )

    return OAIChatCompletionResponse(
        id=f"chatcmpl-{uuid.uuid4().hex[:24]}",
        created=int(time.time()),
        model=req.model,
        choices=[
            OAIChoice(
                index=0,
                message=OAIChoiceMessage(role="assistant", content=result["verdict"]),
                finish_reason="stop",
            )
        ],
        usage=OAIUsage(),  # all zeros — classification isn't token generation
    )


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Liveness + schema info. MLIS probes this; also useful for debugging."""
    return {
        "status": "ok",
        "version": __version__,
        "schema": _schema_info,
    }


@app.get("/metrics")
def metrics() -> PlainTextResponse:
    """Prometheus-style text exposition. Latency histogram + request counter."""
    return PlainTextResponse(
        content=generate_latest(), media_type=CONTENT_TYPE_LATEST
    )
