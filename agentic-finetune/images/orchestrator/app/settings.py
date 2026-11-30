"""Runtime configuration. Driven by env vars + the orchestrator ConfigMap."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class TrainingDefaults:
    base_model: str = "Qwen/Qwen2.5-3B-Instruct"
    lora_rank: int = 8
    max_steps: int = 50
    learning_rate: float = 1e-4
    cutoff_len: int = 2048
    per_device_train_batch_size: int = 2
    gradient_accumulation_steps: int = 4
    eval_steps: int = 10
    per_device_eval_batch_size: int = 2


@dataclass(frozen=True)
class JobTemplateConfig:
    namespace: str = "default"
    service_account: str = "default"
    pvc_name: str = "agentic-finetune-workspace"


@dataclass(frozen=True)
class Settings:
    workspace_dir: Path = Path("/workspace")
    job_template_path: Path = Path("/etc/agentic-finetune/job-template.yaml")
    lf_config_template_path: Path = Path("/etc/agentic-finetune/lf-config-template.yaml")
    custom_eval_job_template_path: Path = Path("/etc/agentic-finetune/custom-eval-job-template.yaml")
    merge_export_job_template_path: Path = Path("/etc/agentic-finetune/merge-export-job-template.yaml")
    batch_inference_adapter_job_template_path: Path = Path(
        "/etc/agentic-finetune/batch-inference-adapter-job-template.yaml"
    )
    batch_inference_endpoint_job_template_path: Path = Path(
        "/etc/agentic-finetune/batch-inference-endpoint-job-template.yaml"
    )
    # 0.5.0: classification training + eval templates
    classification_job_template_path: Path = Path(
        "/etc/agentic-finetune/classification-job-template.yaml"
    )
    classification_eval_template_path: Path = Path(
        "/etc/agentic-finetune/classification-eval-job-template.yaml"
    )
    # 0.6.0: Clef-aware merge-export Job template
    merge_export_classification_template_path: Path = Path(
        "/etc/agentic-finetune/merge-export-classification-job-template.yaml"
    )
    port: int = 8080
    namespace: str = "default"
    pod_name: str = ""
    defaults: TrainingDefaults = field(default_factory=TrainingDefaults)
    job_template: JobTemplateConfig = field(default_factory=JobTemplateConfig)

    @property
    def job_namespace(self) -> str:
        """K8s namespace where child Jobs are created. Preferred over
        top-level `namespace` for Job-creating code paths."""
        return self.job_template.namespace or self.namespace


def _load_config_yaml() -> dict[str, Any]:
    """Load the ConfigMap-mounted YAML, if present."""
    path = Path(os.environ.get("ORCHESTRATOR_CONFIG_PATH", "/etc/agentic-finetune/config.yaml"))
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def load_settings() -> Settings:
    """Build Settings from env vars + ConfigMap. Env wins over ConfigMap on conflict."""
    cm = _load_config_yaml()

    workspace_dir = Path(os.environ.get("WORKSPACE_DIR", cm.get("workspace_dir", "/workspace")))
    job_template_path = Path(
        cm.get("job_template_path", "/etc/agentic-finetune/job-template.yaml")
    )
    lf_config_template_path = Path(
        cm.get("lf_config_template_path", "/etc/agentic-finetune/lf-config-template.yaml")
    )
    custom_eval_job_template_path = Path(
        cm.get("custom_eval_job_template_path",
               "/etc/agentic-finetune/custom-eval-job-template.yaml")
    )
    merge_export_job_template_path = Path(
        cm.get("merge_export_job_template_path",
               "/etc/agentic-finetune/merge-export-job-template.yaml")
    )
    batch_inference_adapter_job_template_path = Path(
        cm.get("batch_inference_adapter_job_template_path",
               "/etc/agentic-finetune/batch-inference-adapter-job-template.yaml")
    )
    batch_inference_endpoint_job_template_path = Path(
        cm.get("batch_inference_endpoint_job_template_path",
               "/etc/agentic-finetune/batch-inference-endpoint-job-template.yaml")
    )
    # 0.5.0
    classification_job_template_path = Path(
        cm.get("classification_job_template_path",
               "/etc/agentic-finetune/classification-job-template.yaml")
    )
    classification_eval_template_path = Path(
        cm.get("classification_eval_template_path",
               "/etc/agentic-finetune/classification-eval-job-template.yaml")
    )
    # 0.6.0
    merge_export_classification_template_path = Path(
        cm.get("merge_export_classification_template_path",
               "/etc/agentic-finetune/merge-export-classification-job-template.yaml")
    )
    port = int(os.environ.get("ORCHESTRATOR_PORT", "8080"))
    namespace = os.environ.get("NAMESPACE", cm.get("job_template", {}).get("namespace", "default"))
    pod_name = os.environ.get("POD_NAME", "")

    d = cm.get("defaults", {})
    defaults = TrainingDefaults(
        base_model=d.get("base_model", "Qwen/Qwen2.5-3B-Instruct"),
        lora_rank=int(d.get("lora_rank", 8)),
        max_steps=int(d.get("max_steps", 50)),
        learning_rate=float(d.get("learning_rate", 1e-4)),
        cutoff_len=int(d.get("cutoff_len", 2048)),
        per_device_train_batch_size=int(d.get("per_device_train_batch_size", 2)),
        gradient_accumulation_steps=int(d.get("gradient_accumulation_steps", 4)),
        eval_steps=int(d.get("eval_steps", 10)),
        per_device_eval_batch_size=int(d.get("per_device_eval_batch_size", 2)),
    )

    jt = cm.get("job_template", {})
    job_template = JobTemplateConfig(
        namespace=jt.get("namespace", namespace),
        service_account=jt.get("service_account", "default"),
        pvc_name=jt.get("pvc_name", "agentic-finetune-workspace"),
    )

    return Settings(
        workspace_dir=workspace_dir,
        job_template_path=job_template_path,
        lf_config_template_path=lf_config_template_path,
        custom_eval_job_template_path=custom_eval_job_template_path,
        merge_export_job_template_path=merge_export_job_template_path,
        batch_inference_adapter_job_template_path=batch_inference_adapter_job_template_path,
        batch_inference_endpoint_job_template_path=batch_inference_endpoint_job_template_path,
        classification_job_template_path=classification_job_template_path,
        classification_eval_template_path=classification_eval_template_path,
        merge_export_classification_template_path=merge_export_classification_template_path,
        port=port,
        namespace=namespace,
        pod_name=pod_name,
        defaults=defaults,
        job_template=job_template,
    )
