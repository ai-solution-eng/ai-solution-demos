"""agentic-finetune orchestrator — FastAPI service exposing 25 REST endpoints.

0.5.0 adds Jev-style classification (decision-model) fine-tuning as a
first-class capability alongside existing SFT training.

0.5.1 fixes get_job_status to look up the real K8s Job name from the
registry entry instead of recomputing with the SFT `ft-` prefix.

0.6.0 adds three classification export endpoints — adapter-only sync
export, merged-model async export (K8s Job), and status polling — so
classifiers can be deployed via MLIS the same way SFT models are.
Also adds the latency benchmark endpoint for guardrail demos.

0.6.1 folds in field fixes from the first 0.6.0 deployment:
- bench.py: adds classifier_token_secret_name for MLIS JWT-enforced classifiers
- merge-export-classification: makes model.encoder.merge_and_unload() the
  primary strategy (field-confirmed on Qwen3.5-4B ClefDecisionModel)
- chart: imagePullPolicy: Always for orchestrator + mcp-server
- classifier-server: Dockerfile build-check guards against /srv/app layout drift
"""

__version__ = "0.6.1"
