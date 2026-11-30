# Agentic Finetune

| Owner                 | Name       | Email             |
| --------------------- | ---------- | ----------------- |
| Use Case Owner        | Daniel Cao | daniel.cao@hpe.com|
| PCAI Deployment Owner | Daniel Cao | daniel.cao@hpe.com|

*Use case Owner: who brought (or created) this demo. Can be contacted to get more information*

*PCAI Deployment Owner: who helped to port the demo to PCAI. Can be contacted on deployment issues*

For a non-agentic finetuning on PCAI demo, refer to this [repo](https://github.com/ai-solution-eng/ai-solution-demos/tree/main/archived-demos/finetune-tool-calling-llm) on Fine-Tune Tool-Calling LLM on PCAI with NVIDIA NeMo Microservices 25.12.1 & Nemo Studio.

## Abstract

Fine-tuning has become a routine production workflow, but the engineer's day-to-day still involves a manual chain of dataset preparation, YAML config authoring, `kubectl` invocations, log tailing, evaluation, merge/export, and model registration. Most of that work is mechanical coordination, not judgment. This demo replaces that chain with a single conversational interface: an agent in Open-WebUI exposes **26 MCP tools** that wrap LlamaFactory (SFT), Unsloth FastDecisionModel (Jev-style classifier training), MinIO, and MLIS, and drive Kubernetes Jobs on PCAI.

A natural-language prompt like *"train a hallucination classifier on halluc-detector-v2, export it for MLIS, and bench it against our Qwen judge"* triggers the full pipeline — dataset prep, classifier training, eval, merge-and-export, status polling, and a side-by-side latency bench against a baseline LLM — without the engineer touching a YAML file or running a single `kubectl` command.

Current release: **0.6.1** (chart, orchestrator, MCP server, classification trainer, and classifier server ship as a unit).

- **Accelerates** the experimental fine-tuning loop by collapsing the manual tool chain into one prompt — both SFT and classifier training.
- **Standardizes** training runs through a single orchestration layer that always emits structured artifacts (config, adapter, loss curve, registry entry, S3 export, deployable classifier container).
- **Proves** the classifier's production win with `run_latency_bench` — a single tool call produces a defensible p50/p99/accuracy/cost comparison against an LLM-as-judge baseline.
- **Enables** non-ML engineers to launch and observe fine-tuning runs — SFT or classification — without learning LlamaFactory, Unsloth, or Kubernetes Job mechanics.

Features:

- 26-tool MCP interface covering the full lifecycle: dataset registration, SFT training, Jev-style classifier training, evaluation, model registry, merge/export (SFT and classification), batch inference, and latency benchmarking
- Bring-your-own datasets: inline JSON (≤10 MB) or MinIO `source_uri` (≤500 MB), with format auto-detection and xLAM function-call auto-transform
- Dual training stacks: LlamaFactory for SFT, Unsloth FastDecisionModel for classification (Clef decision head + LoRA-on-attention)
- Dual evaluation: in-training perplexity on a held-out split, plus task-specific pass-rate probe sets (instruction following, tool calling, math, hallucination detection)
- Merge + export to MinIO: SFT models as deployable directories, classifiers as merged + Clef-head artifacts ready for MLIS Packaged Models
- Latency bench: fires identical probe sets at two OpenAI-compat endpoints (classifier + baseline LLM), reports p50/p99/mean latency, accuracy, and GPU-cost-per-million-calls with the headline delta
- Bring-your-own classifier container: `caovd/agentic-finetune-classifier-server` serves merged classifiers as OpenAI-compat endpoints for direct MLIS deployment
- Bring-your-own-agent: works with any Open-WebUI compatible model that supports native tool-calling
- One ephemeral Kubernetes Job per task, isolated by namespace and RBAC; upstream LlamaFactory and Unsloth images used unmodified
- Stateless orchestrator with persistent state on a shared ReadWriteMany volume

Recordings:

- [MVP — single-model fine-tuning [9m23s]](https://storage.googleapis.com/ai-solution-engineering-videos/public/Agentic-Finetune.mp4)
- [Multi-model concurrent fine-tuning and comparison plots [3m21s]](https://storage.googleapis.com/ai-solution-engineering-videos/public/Agentic-Finetune-Multi-Models-Plot-Compare.mp4)

## Description

### Overview

The demo runs entirely inside a single Kubernetes namespace. An engineer opens a chat in Open-WebUI, selects an agent model configured with the Agentic Finetune tool server, and types a request in English. The agent decomposes the request into a sequence of MCP tool calls. Each tool call resolves to a REST call against an orchestrator service, which in turn creates and observes Kubernetes Jobs running LlamaFactory (SFT) or Unsloth (classification), pushes artifacts to MinIO, and can call MLIS-served endpoints for serving or benchmarking.

![Architecture](assets/architecture.png)

Components:

- **Open-WebUI** — chat interface and agent runtime. Validated PCAI framework.
- **Agentic Finetune pod** — one Helm chart, three containers:
  - `orchestrator` — FastAPI service that renders training configs (SFT and classification), creates K8s Jobs, polls status, runs the in-process latency bench, and maintains the jobs/models/dataset registries
  - `mcp-server` — thin MCP protocol adapter so Open-WebUI (or any MCP client) can reach the orchestrator
  - `mcpo` — MCP-to-OpenAPI bridge for Open-WebUI's Tool Servers UI
- **Kubernetes Jobs** — ephemeral GPU workloads of four flavours: LlamaFactory LoRA SFT, Unsloth classification training, custom eval, and merge+export (SFT or classification)
- **MinIO** — artifact storage for uploaded datasets, raw adapters, and merged deployable models
- **MLIS** — serves merged models as OpenAI-compatible endpoints. For 0.6.1, two Packaged Model shapes:
  - SFT models via MLIS vLLM container
  - Classifiers via the **`caovd/agentic-finetune-classifier-server`** custom container, which loads a merged Clef artifact and exposes `/classify` + `/v1/chat/completions`
- **Shared workspace** — RWX PersistentVolumeClaim holding datasets, training configs, adapters, the HuggingFace model cache, and the registries

Everything runs on a single namespace on an AIE cluster with H100/H200 GPUs, scheduled through standard K8s Jobs — no bespoke scheduler.

#### The 26 MCP tools

Datasets (5):

| Tool | What it does |
|---|---|
| `list_datasets` | Lists all datasets LlamaFactory can see, annotated with `source` and `training_type` |
| `dataset_prep` | Partitions a dataset into train/eval splits. Accepts `n_samples`, `eval_pct`, `overwrite` |
| `register_dataset` | Registers a customer-supplied JSON dataset. Inline (≤10 MB) or via MinIO `source_uri` (≤500 MB) |
| `deregister_dataset` | Removes a custom dataset entirely |
| `list_registered_models` | Lists base models pre-registered with the framework |

SFT training & eval (7):

| Tool | What it does |
|---|---|
| `launch_training` | Starts a LoRA SFT training Job against a prepared dataset |
| `get_job_status` | Polls a training Job's state and recent log tail (shared with classification) |
| `run_eval` | In-training eval (perplexity on held-out split) |
| `run_custom_eval` | Task-specific eval probe set (e.g. `tool_calling_basic`) |
| `get_custom_eval_status` | Polls a custom eval |
| `run_batch_inference` | Runs a model (adapter or MLIS endpoint) over a dataset |
| `get_batch_inference_status` / `read_batch_inference_results` | Polls + returns output JSONL |

SFT export (3):

| Tool | What it does |
|---|---|
| `export_adapter_to_s3` | Pushes the raw adapter files to MinIO (not deployable to MLIS as-is) |
| `export_merged_model_to_s3` | Merges adapter + base and pushes a deployable model directory to MinIO |
| `get_merge_export_status` | Polls the merge+export Job |

Classification training & eval (4) — **new in 0.5.0**:

| Tool | What it does |
|---|---|
| `launch_classification_training` | Starts a Unsloth FastDecisionModel training Job — Clef decision head + LoRA-on-attention |
| `evaluate_classification_model` | Scores accuracy + calibration (ECE) + latency on a held-out probe set |
| `get_classification_eval_status` | Polls a long-running classification eval |
| `resolve_model_alias` | Resolves a trained-adapter alias to the underlying job path |

Classification export (3) — **new in 0.6.0**:

| Tool | What it does |
|---|---|
| `export_classification_adapter_to_s3` | Sync tarball (~260 MB) — fast, but not directly MLIS-mountable |
| `export_classification_merged_to_s3` | Async K8s Job producing a ~6 GB merged artifact (weights + Clef head + schema). **The path for MLIS Packaged Model deployment** |
| `get_classification_merge_export_status` | Polls the merge Job |

Latency bench (1) — **new in 0.6.0, central to the 0.6.1 demo**:

| Tool | What it does |
|---|---|
| `run_latency_bench` | Fires an identical probe set at two `/v1/chat/completions` endpoints (classifier + LLM-as-judge), returns p50/p99/mean latency, accuracy, and GPU-cost-per-1M-calls for each, plus the headline delta. In-process async; 60-120 sec per 20-probe run |

### Workflow

Two canonical arcs — the SFT arc (unchanged from 0.4.3) and the 0.6.1 classifier arc.

**SFT arc:**

```
[optional] register_dataset(name, content | source_uri)
   ↓
list_datasets → dataset_prep(name, [n_samples], [eval_pct])
   ↓
launch_training → get_job_status (poll)
   ↓
run_eval + register_model(alias)
   ↓
run_custom_eval → read_custom_eval_results
   ↓
export_merged_model_to_s3 → get_merge_export_status (poll)
   ↓
→ s3_uri for MLIS deployment
```

**Classifier arc** (0.6.1):

```
[optional] register_dataset(name, content | source_uri)   # classification format
   ↓
dataset_prep(name, [n_samples], [eval_pct])
   ↓
launch_classification_training → get_job_status (poll)
   ↓
evaluate_classification_model → get_classification_eval_status
   ↓
export_classification_merged_to_s3 → get_classification_merge_export_status (poll)
   ↓
→ s3_uri for MLIS Packaged Model deployment
   ↓
[manual] Deploy to MLIS as a Custom-container Packaged Model
         (image: caovd/agentic-finetune-classifier-server:0.6.1)
   ↓
run_latency_bench(classifier_url, judge_llm_url, probe_set,
                  classifier_token_secret_name, judge_token_secret_name)
   ↓
→ headline: "classifier Nx faster at p50, Mx cheaper per 1M calls"
```

Data flow (classifier track, additions to the 0.4.3 SFT flow):

- Classification datasets follow the `{state, questions, gold}` shape; built-in sets include `hallucination_detection_basic` and `tool_calling_basic`
- Classifier training runs in the Unsloth `agentic-finetune-classification-trainer` image; adapter output lands at `/workspace/jobs/<id>/output/` alongside `classification_schema.json` and `calibration.json`
- Merge Job runs the chart's `merge-export-classification-script` ConfigMap — defensive attribute-walk dispatch (0.6.1 default: `model.encoder.merge_and_unload()`) for Clef-head composition models
- Merged artifact (~6 GB) uploads unarchived to S3 so MLIS's KServe storage-initializer can download it to `/mnt/models` in the serving container
- The serving container loads the whole directory with `FastDecisionModel.from_pretrained` and exposes `/classify` (native shape) + `/v1/chat/completions` (OpenAI-compat for drop-in LLM-judge swap)

## Deployment

### Prerequisites

PCAI cluster requirements:

- HPE AI Essentials Software **1.10.0** or compatible
- Kubernetes **v1.32.x** (tested with v1.32.5-hpe1)
- One or more GPU nodes (H100 or H200) with the `nvidia.com/gpu` device plugin
- A StorageClass that supports **ReadWriteMany** (tested with `gl4f-filesystem`). Verify on a new cluster by trial-binding an RWX PVC against the target class
- Istio service mesh with the `istio-system/ezaf-gateway` available (standard on AIE)
- HPE corporate proxy env vars **NOT** inherited by in-cluster HTTPS calls — the chart handles this for its own pods, but your other workloads may need similar treatment

Co-deployed frameworks:

- **Open-WebUI** (0.8.12 tested) with Admin access to register tool servers
- **MinIO** reachable from the orchestrator pod, with a bucket (default: `agentic-adapters`)
- **MLIS** on the same cluster. For 0.6.1: required to run the classifier-track demo (serves the classifier and the LLM-as-judge baseline)

Credentials:

- A `minio-credentials` Secret in the install namespace (access key, secret key, endpoint, bucket)
- An `mlis-token` Secret if you plan to run endpoint-mode batch inference
- A dedicated Secret (default name `qwen-token`) holding your MLIS bearer token — used by `run_latency_bench` to authenticate against JWT-gated Packaged Models (both classifier and judge endpoints typically require this)

Images (0.6.1):

- The chart pulls `caovd/agentic-finetune-orchestrator:0.6.1`, `caovd/agentic-finetune-mcp-server:0.6.1`, `hiyouga/llamafactory:latest`, and `caovd/agentic-finetune-classification-trainer:0.6.1`
- MLIS additionally pulls `caovd/agentic-finetune-classifier-server:0.6.1` when serving a classifier Packaged Model
- All images must be pullable from the cluster (directly or via a configured registry mirror)
- **0.6.1 change:** orchestrator + mcp-server default to `imagePullPolicy: Always`. Avoids the tag-collision staleness trap when you redeploy the same version with a bug fix

### Installation and configuration

**Step 1 — Build and push images** (replace `caovd` with your Docker Hub user):

```bash
tar -xzf agentic-finetune-images-0.6.1.tar.gz
cd images
DOCKERHUB_USER=caovd VERSION=0.6.1 make build-orchestrator push-orchestrator
DOCKERHUB_USER=caovd VERSION=0.6.1 make build-mcp-server push-mcp-server
DOCKERHUB_USER=caovd VERSION=0.6.1 make build-classification-trainer push-classification-trainer
DOCKERHUB_USER=caovd VERSION=0.6.1 make build-classifier-server push-classifier-server
```

The classifier-server Dockerfile has a build-check (`RUN python3 -c "from app import __version__"`) that fails the build if the `/srv/app/` package layout regresses. If the build errors at that line, the Dockerfile has drifted; do not push until it builds clean.

**Step 2 — Import the framework**

In the AIE UI, navigate to **Tools & Frameworks** → **Import Framework**. Upload the `agentic-finetune-0.6.1.tgz` chart artifact and install into a dedicated namespace, typically `agentic-finetune`.

The default install creates the namespace, an RWX PVC (`workspace`, 50 GiB), a Deployment with three containers plus an Istio sidecar, RBAC scoped to Jobs/Pods/Secrets in the namespace, a VirtualService at `agentic-finetune.<DOMAIN_NAME>`, and a Kyverno ClusterPolicy for Istio sidecar injection. The 0.6.0+ chart also ships the merge-export-classification Job template + script as regular ConfigMaps (no separate installer needed). First-time installation downloads the LlamaFactory image (~10 GiB) and the Unsloth classification-trainer image (~12 GiB) on the assigned nodes — expect 5-12 minutes before the pod is Ready.

Verify rollout:

```bash
kubectl rollout status deploy/agentic-finetune \
  -n agentic-finetune --timeout=180s
```

**Step 3 — Register the MCP tool server in Open-WebUI**

In Open-WebUI, go to **Admin Panel → Settings → Integrations → Manage Tool Servers → `+`** and add:

- URL: `http://agentic-finetune.agentic-finetune.svc.cluster.local:8080/mcp`
- Enable the server

After saving, the 26 tools should be visible under the tool server.

**Step 4 — Create the agent model and paste the system prompt**

In Open-WebUI, go to **Workspace → Models**, select a base model with native tool-calling support, and paste the 0.6.1 system prompt into the model configuration. The prompt organizes the tools into six capability bands (datasets, SFT, SFT export, classification, classification export, latency bench) and covers:

- Tool discipline and duplicate-Job prevention
- Status polling cap (5 per turn)
- `REGISTERING CUSTOMER DATA` (inline vs MinIO `source_uri`)
- `DATASET PREP — FLEXIBLE SUBSETTING` (`n_samples`, `eval_pct`, `overwrite`)
- `MLIS TOKEN HANDLING` (per-deployment via `token_secret_name`; new in 0.6.1: `classifier_token_secret_name` for the bench tool)
- `CANONICAL PIPELINES` — SFT arc and classifier arc
- `HEADLINE FRAMING BANK` — how to report `run_latency_bench` results so the audience walks away with one defensible number

After every framework upgrade that changes tool signatures, **toggle the tool server off/on in Open-WebUI's Admin → Settings → Integrations** to force a schema refresh. Chat sessions started before the refresh will still see the old signatures.

**Step 5 — (classifier arc only) Create the MLIS token Secret**

For the bench to authenticate against MLIS Packaged Models, store your MLIS user token in a Secret in the orchestrator's namespace:

```bash
kubectl -n agentic-finetune create secret generic qwen-token \
  --from-literal=token="$MLIS_TOKEN"
```

One token typically covers all Packaged Models in the same MLIS project, so this Secret serves both the classifier and the judge endpoints.

**Step 6 — Verify** with a trivial chat:

> Hi — list the available datasets, and tell me which ones are for classification.

The agent should call `list_datasets` and report the built-ins (`alpaca_en_demo`, `alpaca_zh_demo`, `glaive_toolcall_en_demo`, `hallucination_detection_basic`) with each one's `training_type`.

## Running the demo

### Demo 1 — End-to-end SFT loop on a built-in dataset

Unchanged from 0.4.3. Open a fresh chat, select the agent model, and send:

> Prep `alpaca_en_demo`, fine-tune `Qwen/Qwen2.5-3B-Instruct` on it with LoRA rank 8 and 50 steps. Evaluate it, register the adapter, and tell me the final result.

The agent calls `dataset_prep` → `launch_training` → `get_job_status` (polling) → `run_eval` → `register_model`, and replies with status, train loss, adapter path, registered alias, and eval score.

For a side-by-side view of the Kubernetes side:

```bash
watch -n 2 'echo "=== Jobs & Pods ===" && \
  kubectl get jobs,pods -n agentic-finetune && \
  echo && echo "=== Recent trainer log ===" && \
  kubectl logs -n agentic-finetune \
    -l agentic-finetune/component=trainer --tail=10 2>/dev/null \
  || echo "(no trainer Job yet)"'
```

### Demo 2 — Custom dataset: xLAM function-calling

Unchanged from 0.4.3. Demonstrates bring-your-own data with automatic format handling, validated end-to-end against **Beryex/xlam-function-calling-60k-sharegpt** (60 000 single-turn tool-calling records derived from Salesforce/xLAM).

**Preparation** (one-time, on any machine with HuggingFace access):

```bash
python3 prepare-xlam-demo-dataset.py --n 60000 \
  --out xlam-function-calling-60k-sharegpt.json

mc cp xlam-function-calling-60k-sharegpt.json \
  minio/agentic-adapters/uploads/
```

**Chat flow:**

> Register the xLAM dataset at `s3://agentic-adapters/uploads/xlam-function-calling-60k-sharegpt.json` as `xlam-full`. Prep 2000 samples with 15% eval. Train Qwen2.5-3B-Instruct, LoRA rank 8, 50 steps.

Expected agent behaviour: `register_dataset` surfaces the `transform_applied: xlam_function_call_to_gpt` note verbatim; `dataset_prep` partitions 2000 → 1700/300; `launch_training` runs ~2 min on H200; final `train_loss ≈ 0.033`, `eval_loss ≈ 0.034`, `perplexity ≈ 1.035`. Reference numbers from a 2026-09-03 run:

| Metric | 1700 train / 300 eval | 54k train / 6k eval |
|---|---|---|
| Train loss | 0.033 | 0.157 |
| Eval loss | 0.034 | 0.036 |
| Runtime | 1 m 52 s | 17 m 07 s |
| Trainable params | 14.97 M | 14.97 M |

Low perplexity on the training-format eval is a **convergence signal, not a quality guarantee**. Run `run_custom_eval(eval_set="tool_calling_basic")` afterward for the number to quote.

### Demo 3 — Jev-style classifier: hallucination detector vs LLM-as-judge (0.6.1 flagship)

Demonstrates the classifier arc end-to-end: train → eval → merge-export → MLIS deploy → latency bench against a baseline LLM. Lands the "20× faster, 20× cheaper, at-parity accuracy" story. ~35 min end-to-end once the baseline Qwen is pre-warmed.

**Prerequisites:**

- Baseline LLM (recommended: `Qwen/Qwen2.5-4B-Instruct` via MLIS vLLM) already deployed as a Packaged Model named `qwen-judge`. Warms in ~15 min; do this before the demo.
- `qwen-token` Secret in `agentic-finetune` namespace (see Step 5 above).

**Chat flow (one message does Acts 1-7):**

> I want to build a hallucination detector for our RAG system. We've been using Qwen2.5-4B as a judge and it's too slow — 4-5 second latency is killing our UX. Prep the `hallucination_detection_basic` dataset, train a classifier on Qwen3-1.7B with rank 16 and 200 steps, evaluate it, and export it as a merged model to the S3 prefix `classifier-merged/halluc-v2`. When the merge finishes, give me the S3 URI so I can deploy it to MLIS.

Expected agent flow:

1. `dataset_prep(name="hallucination_detection_basic")`
2. `launch_classification_training(...)` → ~5 min on H200
3. `get_job_status` polling
4. `evaluate_classification_model` → ~95% accuracy, p50 ~120 ms, ECE in logs
5. `export_classification_merged_to_s3(prefix="classifier-merged/halluc-v2")`
6. `get_classification_merge_export_status` polling until `succeeded` (3-8 min)
7. Hands you `s3://agentic-finetune/classifier-merged/halluc-v2/`

**Act 8 — Deploy the classifier to MLIS (3 min, manual):**

In MLIS UI → Packaged Models → New:

- Source: **S3**, URL: the URI from the agent, credentials: `minio-credentials`
- Container: **Custom**, image: `docker.io/caovd/agentic-finetune-classifier-server:0.6.1`
- Port: `8080`, health check: `/healthz`
- Env: `MODEL_PATH=/mnt/models`, `HF_HUB_DISABLE_XET=1`, `HF_HOME=/tmp/hf-cache`
- **Arguments: leave empty** (the Dockerfile CMD already handles uvicorn + port)
- Resources: ≥16 GB VRAM (anything smaller than `gpu-small` will OOM at load)

Deploy → 60-90 sec to live → grab the in-cluster SVC name:

```bash
kubectl -n <mlis-project-ns> get svc | grep halluc-classifier
# pick the one with "-predictor" suffix on port 80
```

**Act 9 — Smoke the endpoint:**

From your mgmt host:

```bash
curl -k -s "https://<classifier-ext-url>/v1/chat/completions" \
  -H "Authorization: Bearer $MLIS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"classifier","messages":[{"role":"user","content":"Context: The sky is blue.\nAnswer: The sky is green.\n\nIs the answer grounded?"}],"temperature":0,"max_tokens":32}' \
  -D /tmp/h.txt | jq
grep -i "^x-classifier-" /tmp/h.txt
```

Expect `content: "hallucinated"` plus `x-classifier-confidence` / `x-classifier-latency-ms` / `x-classifier-probs` headers.

**Act 10 — Fire the bench, in the chat:**

> Run the bench.
> - probe set: `hallucination_detection_basic`
> - classifier: `http://halluc-classifier-v2-predictor.<mlis-project-ns>.svc.cluster.local/v1/chat/completions`
> - classifier auth: Secret `qwen-token` in `agentic-finetune` namespace
> - judge: `http://qwen-judge-predictor.<mlis-project-ns>.svc.cluster.local/v1/chat/completions`, model `qwen2.5-4b-instruct`
> - judge auth: Secret `qwen-token` in `agentic-finetune` namespace
> - concurrency 1, warmup 3
> Lead with the headline.

The agent returns a headline in the shape:

> Classifier ran ~15× faster at p50 (118 ms vs 1,820 ms) at 100% accuracy vs 95% for the Qwen judge. At a million calls per day that's ~$70 of H200 time vs ~$1,000 for the judge — ~15× cost reduction with slightly better accuracy.

Realistic ranges (in-cluster SVC URLs): classifier p50 100-150 ms, Qwen p50 1200-2500 ms, 10-25× speedup, accuracy within ±5pp of the judge.

## Limitations

- **First model download is slow on clusters with throttled egress.** The first training run on a fresh workspace volume downloads the base model (~6 GiB for Qwen2.5-3B, ~9 GiB for Qwen3.5-4B used by classifier) through the cluster's egress path. On HPE corp-proxy clusters this can take 60-90 minutes for the first run, dropping to near-instant afterwards. Pre-warm the cache before customer demos.
- **Perplexity is not a quality metric.** In-training eval loss on a narrow dataset mostly signals convergence and can reflect memorization. For SFT follow with `run_custom_eval`; for classifiers `evaluate_classification_model` already gives you accuracy + ECE, which are the numbers to quote.
- **Classifier merge-export is Unsloth-version-sensitive.** The merge script walks named attributes to find the inner PEFT model (default: `model.encoder`). A new Unsloth release can rename the inner attribute, breaking the merge. The script falls through to a generic attribute scan and dumps the model structure on failure — report the dump for a patch.
- **Classifier p50 depends on URL style.** Internal SVC (direct container): ~100-130 ms. External HTTPS (Istio ingress + TLS): ~380-450 ms. For bench numbers that reflect the model's actual cost, use the in-cluster SVC URL; if you must use the external URL, do the same on the judge side so the comparison stays fair.
- **MLIS Packaged Models enforce JWT by default.** Both the classifier and the judge need bearer tokens in the bench call. Pass them via `classifier_token_secret_name` and `judge_token_secret_name` (new in 0.6.1).
- **Single-replica orchestrator, single namespace.** The Deployment uses `strategy: Recreate` because the workspace PVC is single-writer for the registries, and there is no per-user/tenant scoping. Horizontal scaling would require migrating the registries to a coordination backend.
- **Polling-based status, not push.** The agent polls `get_job_status` repeatedly. Streaming would require Open-WebUI SSE support.
- **Tool-calling model quality dominates demo robustness.** Smaller agent models (under ~30B parameters) struggle to follow the polling cap and question-vs-action guidance reliably. Use a model with native tool-calling validated against the full 26-tool sequence.
- **RWX storage is a hard requirement.** The chart will not function on clusters that only offer RWO storage.
- **No dataset versioning or deployment registry.** Each dataset name is a flat replace (use `foo-v1`, `foo-v2` manually), and MLIS deployment metadata + per-deployment token Secrets must be tracked manually. 0.7.0 roadmap items.
- **Versioning policy.** Chart version is strict `MAJOR.MINOR.PATCH` (AIE Import Framework requirement — no suffixes like `0.6.1-rc1`), and always matches orchestrator, MCP server, classification trainer, and classifier server image tags — they ship as a unit; do not mix versions. Datasets registered via `register_dataset` are backward compatible to 0.3.5.

## Troubleshooting

**Dataset trains with "Cannot find valid samples"** — stale prep artifact. 0.4.2+ regenerates when the source file's mtime is newer than the splits. If you suspect staleness on an older install, pass `overwrite=true` or delete `/workspace/data/<name>_train.json` and `/workspace/data/<name>_eval.json` manually.

**Agent doesn't see the new 0.6.x classification tools** — Open-WebUI's MCP schema cache is stale. Admin → Settings → Integrations → toggle the tool server off, save, on, save. New chats will pick up the new signatures.

**Classifier serving pod crashes with `ImportError: attempted relative import`** — the classifier-server image has drifted from the `/srv/app/` layout. 0.6.1 includes a Dockerfile build-check that catches this at build time; if the error appears in a running pod, the image on Docker Hub was pushed from a reverted Dockerfile. Rebuild with `docker build --no-cache`, verify the build-check line prints `build-check: /srv/app/ layout OK, version=0.6.1`, re-tag with a distinct suffix (`:0.6.1-fix1`), push, and point MLIS at the new tag.

**Classifier serving pod OOMs at model load** — the MLIS resource template is too small. The merged 4B classifier needs ≥16 GB VRAM. `gpu-tiny` does not work; use `gpu-small` or a template that pins to a full H100/H200.

**Classifier merge Job fails with `No supported merge method found on ClefDecisionModel`** — the Unsloth release has renamed the inner PEFT-model attribute. The Job dumps the model structure to the logs (`attribute types:` block) — report it, then patch the `merge-export-classification-script` ConfigMap to add the correct attribute to the `_try_merge` list (0.6.1 defaults to `model.encoder` first; prior to 0.6.1 the default was a shotgun fallback that found it via generic scan).

**`run_latency_bench` returns 403 for either endpoint** — missing or wrong bearer token. Confirm the K8s Secret exists in the `agentic-finetune` namespace with key `token` / `api-key` / `bearer`, and that the token is valid against the target MLIS project. For MLIS-hosted classifiers, you need `classifier_token_secret_name` (new in 0.6.1) — the 0.6.0 bench only handled judge auth.

**Training logs show `[SSL: CERTIFICATE_VERIFY_FAILED]` retrying 5×** — training container hits huggingface.co for processor config even when the model is cached. 0.4.2+ caps the retry loop. Harmless; training continues with cached config.

**MLIS endpoint batch inference returns `Connection reset by peer`** — HPE proxy env vars being inherited into the batch inference pod. 0.3.5+ strips `HTTPS_PROXY` / `HTTP_PROXY` in the Job template.

**MLIS token 403 — "failed to verify token"** — Secret is stale (refresh). **"not allowed to access the resource"** — Secret has the wrong scope (regenerate from MLIS).

**Agent calls `export_merged_model_to_s3` on a classification adapter and gets 400** — it reached for the SFT merge tool against a Clef-head adapter. Root cause is usually the system prompt not advertising the 0.6.x classification export tools. Update the system prompt to include the six-band tool layout (datasets, SFT, SFT export, classification, classification export, bench) and the agent will pick `export_classification_merged_to_s3` next time.

**Bench headline shows classifier accuracy < 50%** — the serving pod loaded without the Clef head (model behaves like the plain base LM). Verify `/mnt/models` contains `joint_head.safetensors` + `joint_head_config.json` + `unsloth_decision_config.json`. If missing, re-run `export_classification_merged_to_s3` — the 0.6.1 merge script prints a warning if the Clef head file is absent from the output directory before upload.
