"""agentic-finetune classifier server — Clef-head classifier serving container.

Wraps a merged ClefDecisionModel (Unsloth FastDecisionModel output) in a
FastAPI service that exposes both a native /classify endpoint and an
OpenAI-compat /v1/chat/completions wrapper, suitable for direct MLIS
Packaged Model deployment.

0.6.0 — initial release.
0.6.1 — Dockerfile build-check guards against /srv/app layout regression.
"""

__version__ = "0.6.1"
