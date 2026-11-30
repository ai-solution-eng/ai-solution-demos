# Makefile for agentic-finetune image build & deploy
#
# Required:
#   DOCKERHUB_USER  — your Docker Hub username (set in env or pass on command line)
#
# Optional:
#   VERSION         — image tag, defaults to 0.1.0
#   PLATFORM        — buildx target platforms, defaults to linux/amd64
#   NAMESPACE       — k8s namespace for the install, defaults to agentic-finetune
#   RELEASE         — helm release name, defaults to agentic-finetune
#   INGRESS_HOST    — Istio VirtualService host, e.g. agentic-finetune.example.pcai.local
#
# Usage:
#   make login
#   make build
#   make push
#   make install
#   make all          # = build + push + install
#   make uninstall
#   make test         # run all unit tests
#
# One-time prerequisite:
#   make login        # docker login
#   docker buildx create --use   # if you want multi-arch builds

DOCKERHUB_USER ?=
VERSION        ?= 0.1.0
PLATFORM       ?= linux/amd64
NAMESPACE      ?= agentic-finetune
RELEASE        ?= agentic-finetune
INGRESS_HOST   ?= agentic-finetune.example.pcai.local

ORCH_IMAGE  := $(DOCKERHUB_USER)/agentic-finetune-orchestrator:$(VERSION)
MCP_IMAGE   := $(DOCKERHUB_USER)/agentic-finetune-mcp-server:$(VERSION)
CLS_IMAGE   := $(DOCKERHUB_USER)/agentic-finetune-classification-trainer:$(VERSION)
# 0.6.0: Jev-style classifier serving container for MLIS deployment.
CSRV_IMAGE  := $(DOCKERHUB_USER)/agentic-finetune-classifier-server:$(VERSION)

CHART_PATH := ../framework/charts/agentic-finetune
# 0.5.0: the Unsloth-based classification trainer lives outside `images/`.
CLS_TRAINER_PATH ?= classification-trainer

# ----------------------------------------------------------------------------

.PHONY: help
help:
	@echo "agentic-finetune image build & deploy"
	@echo ""
	@echo "Required env: DOCKERHUB_USER=<your-username>"
	@echo ""
	@echo "Targets:"
	@echo "  make login       docker login docker.io"
	@echo "  make build       build both images"
	@echo "  make push        push both images"
	@echo "  make all         build + push + install"
	@echo "  make install     helm install with image refs"
	@echo "  make upgrade     helm upgrade --install"
	@echo "  make uninstall   helm uninstall"
	@echo "  make logs        kubectl logs of the pod"
	@echo "  make port-forward"
	@echo "  make test        run all unit tests locally (creates per-subproject venvs)"
	@echo "  make clean-test  remove the test venvs and pytest caches"
	@echo ""
	@echo "Current settings:"
	@echo "  DOCKERHUB_USER  = $(DOCKERHUB_USER)"
	@echo "  VERSION         = $(VERSION)"
	@echo "  ORCH_IMAGE      = $(ORCH_IMAGE)"
	@echo "  MCP_IMAGE       = $(MCP_IMAGE)"
	@echo "  CLS_IMAGE       = $(CLS_IMAGE)"
	@echo "  CSRV_IMAGE      = $(CSRV_IMAGE)"
	@echo "  NAMESPACE       = $(NAMESPACE)"
	@echo "  RELEASE         = $(RELEASE)"
	@echo "  INGRESS_HOST    = $(INGRESS_HOST)"

# ----------------------------------------------------------------------------

.PHONY: check-user
check-user:
	@if [ -z "$(DOCKERHUB_USER)" ]; then \
		echo "Error: DOCKERHUB_USER is not set. Run with DOCKERHUB_USER=<you> or export it."; \
		exit 1; \
	fi

.PHONY: login
login:
	docker login docker.io

# ----------------------------------------------------------------------------

.PHONY: build
build: build-orchestrator build-mcp-server build-classification-trainer build-classifier-server

.PHONY: build-orchestrator
build-orchestrator: check-user
	docker build \
		--platform $(PLATFORM) \
		-t $(ORCH_IMAGE) \
		orchestrator/

.PHONY: build-mcp-server
build-mcp-server: check-user
	docker build \
		--platform $(PLATFORM) \
		-t $(MCP_IMAGE) \
		mcp-server/

# 0.5.0: Unsloth-based classification trainer. Build context is outside
# `images/` because the base image (unsloth/unsloth:latest) is distinct
# from the LlamaFactory stack used by the other two services.
.PHONY: build-classification-trainer
build-classification-trainer: check-user
	docker build \
		--platform $(PLATFORM) \
		-t $(CLS_IMAGE) \
		$(CLS_TRAINER_PATH)/

# 0.6.0: FastAPI classifier server for MLIS. Same Unsloth base so a model
# trained by classification-trainer loads identically here.
.PHONY: build-classifier-server
build-classifier-server: check-user
	docker build \
		--platform $(PLATFORM) \
		-t $(CSRV_IMAGE) \
		classifier-server/

# ----------------------------------------------------------------------------

.PHONY: push
push: push-orchestrator push-mcp-server push-classification-trainer push-classifier-server

.PHONY: push-orchestrator
push-orchestrator: check-user
	docker push $(ORCH_IMAGE)

.PHONY: push-classification-trainer
push-classification-trainer: check-user
	docker push $(CLS_IMAGE)

.PHONY: push-classifier-server
push-classifier-server: check-user
	docker push $(CSRV_IMAGE)

.PHONY: push-mcp-server
push-mcp-server: check-user
	docker push $(MCP_IMAGE)

# ----------------------------------------------------------------------------

.PHONY: install
install: check-user
	helm install $(RELEASE) $(CHART_PATH) \
		--namespace $(NAMESPACE) \
		--create-namespace \
		--set images.orchestrator.repository=docker.io/$(DOCKERHUB_USER)/agentic-finetune-orchestrator \
		--set images.orchestrator.tag=$(VERSION) \
		--set images.mcpServer.repository=docker.io/$(DOCKERHUB_USER)/agentic-finetune-mcp-server \
		--set images.mcpServer.tag=$(VERSION) \
		--set ezua.virtualService.endpoint=$(INGRESS_HOST) \
		--wait --timeout 10m

.PHONY: upgrade
upgrade: check-user
	helm upgrade --install $(RELEASE) $(CHART_PATH) \
		--namespace $(NAMESPACE) \
		--create-namespace \
		--set images.orchestrator.repository=docker.io/$(DOCKERHUB_USER)/agentic-finetune-orchestrator \
		--set images.orchestrator.tag=$(VERSION) \
		--set images.mcpServer.repository=docker.io/$(DOCKERHUB_USER)/agentic-finetune-mcp-server \
		--set images.mcpServer.tag=$(VERSION) \
		--set ezua.virtualService.endpoint=$(INGRESS_HOST) \
		--wait --timeout 10m

.PHONY: uninstall
uninstall:
	helm uninstall $(RELEASE) --namespace $(NAMESPACE)

# ----------------------------------------------------------------------------

.PHONY: all
all: build push install

# ----------------------------------------------------------------------------

.PHONY: logs
logs:
	kubectl -n $(NAMESPACE) logs -l app.kubernetes.io/name=agentic-finetune --all-containers --tail=200

.PHONY: logs-orchestrator
logs-orchestrator:
	kubectl -n $(NAMESPACE) logs -l app.kubernetes.io/name=agentic-finetune -c orchestrator --tail=200

.PHONY: logs-mcp
logs-mcp:
	kubectl -n $(NAMESPACE) logs -l app.kubernetes.io/name=agentic-finetune -c mcp-server --tail=200

.PHONY: port-forward
port-forward:
	@echo "Forwarding $(RELEASE):8765 -> localhost:8765 (MCP SSE)"
	kubectl -n $(NAMESPACE) port-forward svc/$(RELEASE) 8765:8765

# ----------------------------------------------------------------------------

.PHONY: test
test: test-orchestrator test-mcp-server

# Test orchestrator: create a per-subproject venv and install its [dev] extras.
# This avoids polluting your base Python and removes the "ModuleNotFoundError: pytest" surprise.
.PHONY: test-orchestrator
test-orchestrator:
	cd orchestrator && \
		python -m venv .venv && \
		.venv/bin/pip install --quiet --upgrade pip && \
		.venv/bin/pip install --quiet -e ".[dev]" && \
		.venv/bin/python -m pytest tests/ -v

.PHONY: test-mcp-server
test-mcp-server:
	cd mcp-server && \
		python -m venv .venv && \
		.venv/bin/pip install --quiet --upgrade pip && \
		.venv/bin/pip install --quiet -e ".[dev]" && \
		.venv/bin/python -m pytest tests/ -v

# Clean up per-subproject venvs (and pytest caches)
.PHONY: clean-test
clean-test:
	rm -rf orchestrator/.venv mcp-server/.venv
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
