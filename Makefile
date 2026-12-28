# GrantRadar — atajos comunes
.DEFAULT_GOAL := help
.PHONY: help install lock test lint fix typecheck check init-db crawl-boe run-once notify-test serve build deploy logs restart stop down clean ingest search

PROJECT_NAME := grant-radar
PYTHON := uv run

help: ## Lista de targets disponibles
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

# === Desarrollo local ===

install: ## uv sync con dev deps
	uv sync --extra dev

lock: ## Regenera uv.lock
	uv lock

test: ## Tests unitarios
	$(PYTHON) pytest tests/unit -v

test-int: ## Tests integración
	$(PYTHON) pytest tests/integration -v

lint: ## Ruff check (no auto-fix)
	$(PYTHON) ruff check src/ tests/

fix: ## Ruff con auto-fix
	$(PYTHON) ruff check --fix src/ tests/
	$(PYTHON) ruff format src/ tests/

typecheck: ## mypy estricto
	$(PYTHON) mypy src/

check: lint test ## Lint + tests (gating)

# === Comandos del agente ===

init-db: ## Aplica migraciones SQLite
	$(PYTHON) $(PROJECT_NAME) init-db

notify-test: ## Email de prueba a GRANT_NOTIFY_TO
	$(PYTHON) $(PROJECT_NAME) notify-test

crawl-boe: ## Crawl BOE de hoy (read-only)
	$(PYTHON) $(PROJECT_NAME) crawl --source boe

run-once: ## Pipeline completo (descubre, filtra, persiste, notifica)
	$(PYTHON) $(PROJECT_NAME) run-once

ingest: ## Ingesta del corpus en data/corpus/
	$(PYTHON) $(PROJECT_NAME) ingest-corpus ./data/corpus

search: ## Búsqueda BM25 sobre corpus. Uso: make search Q='infancia rural'
	$(PYTHON) $(PROJECT_NAME) search "$(Q)"

serve: ## FastAPI con /health y /metrics en localhost:8000
	$(PYTHON) $(PROJECT_NAME) serve

# === Docker / despliegue ===

build: ## Build imagen Docker
	docker compose build

up: ## Levanta el stack en background
	docker compose up -d

down: ## Para y elimina el stack
	docker compose down

logs: ## Logs en vivo del container app
	docker compose logs -f app

restart: ## Restart del container app
	docker compose restart app

stop: ## Para el stack sin eliminar
	docker compose stop

ps: ## Estado del stack
	docker compose ps

shell: ## Shell dentro del container app
	docker compose exec app /bin/bash

deploy: ## Despliegue idempotente en el servidor (requiere sudo)
	sudo bash scripts/deploy.sh

# === Utilidades ===

clean: ## Limpia caches Python + ruff + mypy
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .mypy_cache .ruff_cache build dist *.egg-info

clean-data: ## CUIDADO: borra data/ (DB + drafts + corpus). NO usar en prod.
	@echo "Esto borrará data/store.db, drafts y corpus indexado."
	@echo "Pulsa Ctrl-C para abortar. Sigues en 5s..."
	@sleep 5
	rm -rf data/store.db data/store.db-* data/starter_docs/*

prune: ## Elimina imagen + container + network del proyecto
	docker compose down --rmi local --volumes --remove-orphans
