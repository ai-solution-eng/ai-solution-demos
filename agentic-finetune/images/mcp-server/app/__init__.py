"""agentic-finetune MCP server — thin protocol adapter over the orchestrator REST API.

0.5.0 adds two classification tools: launch_classification_training and
evaluate_classification_model.

0.5.1 pins the `mcp` package to <2 and adds get_classification_eval_status
as a separate polling tool (fixes the "agent retries evaluate and spawns
duplicate Jobs" pattern).

0.6.0 adds three classification export tools (adapter-only, merged
via K8s Job, and status) plus the run_latency_bench tool for the
guardrail-vs-LLM latency demo.

0.6.1 adds classifier_token_secret_name to run_latency_bench so MLIS-
served classifiers (JWT-gated by default) can be benched alongside the
judge LLM.
"""

__version__ = "0.6.1"
