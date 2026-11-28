# Render the canonical Structurizr DSL into tracked SVG diagrams.
SHELL := bash
ROOT := $(abspath $(dir $(firstword $(MAKEFILE_LIST))))
SRC := $(ROOT)/src/workspace.dsl
OUT := $(ROOT)/rendered

# Multiplatform manifests; update both pins with the README procedure.
STRUCTURIZR_IMG ?= docker.io/structurizr/structurizr@sha256:16af27248e962c97f05f035571e1a1eb1ffc252d96ff128a550f2e0b8d24d8b3
PLANTUML_IMG ?= docker.io/plantuml/plantuml@sha256:75321ef9b2b843196aa497b4cb2b5d78fec47f29d77af7b27f04b8d31d3060ae
DOCKER ?= docker

# Preserve host ownership with rootless Podman or Docker.
ifeq ($(shell $(DOCKER) --version 2>/dev/null | grep -ci podman),1)
USER_FLAGS := --userns=keep-id --user $(shell id -u):$(shell id -g)
else
USER_FLAGS := --user $(shell id -u):$(shell id -g)
endif

.PHONY: render render-svg clean help

render render-svg: ## Generate SVG diagrams; publish only after rendering succeeds
	@set -euo pipefail; shopt -s nullglob; \
	stage=$$(mktemp -d); trap 'rm -rf "$$stage"' EXIT; \
	$(DOCKER) run --rm $(USER_FLAGS) \
		-v "$(dir $(SRC))":/src:ro -v "$$stage":/output \
		$(STRUCTURIZR_IMG) export -w /src/$(notdir $(SRC)) \
		-f plantuml/structurizr -o /output; \
	rm -f "$$stage"/*-key.puml; \
	$(DOCKER) run --rm $(USER_FLAGS) \
		-v "$(dir $(SRC))":/src:ro -v "$$stage":/data \
		$(PLANTUML_IMG) -tsvg -nometadata -failfast2 "/data/structurizr-*.puml"; \
	svgs=("$$stage"/structurizr-*.svg); \
	(( $${#svgs[@]} > 0 )) || { echo 'No SVG diagrams generated' >&2; exit 1; }; \
	mkdir -p "$(OUT)"; \
	for svg in "$${svgs[@]}"; do cp "$$svg" "$(OUT)/$${svg##*/}"; done; \
	for svg in "$(OUT)"/structurizr-*.svg; do \
		test -f "$$stage/$${svg##*/}" || rm -f "$$svg"; \
	done; \
	rm -rf "$(OUT)/.java" "$(OUT)"/*.puml; \
	echo "Done. SVG files are in $(OUT)/"

clean: ## Remove generated files, including tracked SVGs
	rm -rf "$(OUT)"/*.svg "$(OUT)"/*.puml "$(OUT)/.java"

help: ## Show available targets
	@grep -E '^[a-zA-Z_ -]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  %-20s %s\n", $$1, $$2}'
