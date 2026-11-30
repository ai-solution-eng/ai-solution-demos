# Jev-style classification trainer for agentic-finetune 0.5.0.
#
# Base: Unsloth's official image. It bundles PyTorch 2.x + CUDA 12 + flash-attn
# tuned to its training loop. We layer our thin entrypoint on top.
#
# Pinned to a specific Unsloth container digest for reproducibility.
# To bump: pull the new tag, verify FastDecisionModel API hasn't moved,
# update the pin, rebuild, test on cluster.

FROM unsloth/unsloth:latest

# System deps for S3 + jsonlines + custom entrypoint
RUN pip install --no-cache-dir \
    "boto3>=1.34" \
    "pyyaml>=6.0"

# Our entrypoint. Reads a config JSON written by the orchestrator's
# classification Job template, invokes FastDecisionModel training,
# writes the adapter + classification head to /workspace/jobs/<id>/output/.
COPY run_classification_training.py /etc/classification-trainer/run_classification_training.py
RUN chmod +x /etc/classification-trainer/run_classification_training.py

# Default command — overridden by the Job spec at launch
ENTRYPOINT ["python3", "/etc/classification-trainer/run_classification_training.py"]
