# Common tasks. On Windows without make, use scripts/dev.ps1 (same targets).
.DEFAULT_GOAL := help
.PHONY: help install up down logs ps api worker migrate migration seed smoke lint format typecheck test test-integration check e2e mcp-stdio

help:              ## List targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'

install:           ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

up:                ## Build and start db, jaeger, api, worker
	docker compose up -d --build

down:              ## Stop the stack (data volume kept)
	docker compose down

logs:              ## Follow api and worker logs
	docker compose logs -f api worker

ps:                ## Show service health
	docker compose ps

api:               ## Run the API locally with reload (needs a database)
	uv run uvicorn app.main:create_app --factory --reload --port 8000

worker:            ## Run the worker locally
	uv run python -m app.worker.main

migrate:           ## Apply migrations to DATABASE_URL (compose runs this automatically on up)
	uv run alembic upgrade head

migration:         ## Autogenerate a migration: make migration m="add x" (then review it)
	uv run alembic revision --autogenerate -m "$(m)"

seed:              ## Insert a finished demo run (plan, steps, sources, report)
	uv run python -m scripts.seed

smoke:             ## Run search, read, notes and a model call once: make smoke q="question"
	uv run python -m scripts.tool_smoke "$(q)"

lint:              ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

format:            ## Apply formatting and safe lint fixes
	uv run ruff format .
	uv run ruff check --fix .

typecheck:         ## Strict type check of app/
	uv run mypy

test:              ## Unit tests (no database needed)
	uv run pytest -m "not integration"

test-integration:  ## Integration tests (needs DATABASE_URL pointing at Postgres)
	uv run pytest -m integration

e2e:               ## End-to-end against the running stack (make up first): curl script, then pytest -m e2e
	./scripts/e2e.sh
	uv run pytest -m e2e

mcp-stdio:         ## Serve MCP over stdio (for Claude Desktop and other local MCP clients)
	uv run python -m app.mcp_server

check: lint typecheck test  ## Everything CI runs except integration tests
