.PHONY: help install test lint format check run run-backend clean docker-build docker-up docker-down

help: ## Show this help message
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install dependencies
	uv sync

test: ## Run tests
	uv run pytest

lint: ## Check lint and formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Format code and apply safe lint fixes
	uv run ruff check --fix .
	uv run ruff format .

check: lint test ## Run all checks

run: ## Run the bot
	uv run python main.py

run-backend: ## Run the Zoom FastAPI backend
	uv run uvicorn zoom_backend.app:app --host 0.0.0.0 --port 8080 --proxy-headers --no-access-log

clean: ## Remove caches (keeps temp/, which holds the databases)
	rm -rf .pytest_cache .ruff_cache
	find . -path ./.venv -prune -o -type d -name __pycache__ -exec rm -rf {} +

docker-build: ## Build the Docker image
	docker compose build

docker-up: ## Start all services
	docker compose up -d

docker-down: ## Stop all services
	docker compose down
