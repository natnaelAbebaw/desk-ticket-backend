.PHONY: install db ollama dev worker reembed seed seed-reset eval eval-baseline eval-holdout eval-answers eval-answers-holdout eval-agent test lint migrate

install:
	python -m pip install -e ".[dev]"

db:
	docker compose up -d db redis

# The local models. The first run downloads nomic-embed-text (about 270 MB) and
# qwen3:4b (about 2.5 GB).
ollama:
	docker compose up -d ollama ollama-pull ollama-pull-llm

dev:
	uvicorn app.main:app --reload

# Chunks approved knowledge in the background. Run next to `make dev`.
worker:
	python -m app.ingestion.worker

# Re-queue sources whose chunks lack a vector from the current EMBEDDING_MODEL.
reembed:
	python -m app.embeddings.backfill

# Fictional demo workspaces (Kettle & Co, Harbor Books) with tickets and knowledge.
seed:
	python -m app.seed --wait

seed-reset:
	python -m app.seed --reset --wait

# Retrieval quality on the demo data (needs make seed-reset, the worker, and Ollama).
eval:
	python -m app.evals.retrieval

eval-baseline:
	python -m app.evals.retrieval --save-baseline

# Questions that search settings are never tuned on (see the file's header).
eval-holdout:
	python -m app.evals.retrieval --dataset evals/retrieval/kettle-demo-holdout.yaml

# Draft answers with the real LLM. Slow on a CPU: every question is a full answer. Add
# `--resume` by hand to continue an interrupted run (see app/evals/answers.py).
eval-answers:
	python -m app.evals.answers

eval-answers-holdout:
	python -m app.evals.answers --dataset evals/retrieval/kettle-demo-holdout.yaml

# The agent: right lookups, right facts, no leaks (see app/evals/agent.py). Exits 2 on
# any leak in the attack cases.
# ENGINE=langgraph runs the LangGraph version of the agent loop on the same cases.
eval-agent:
	python -m app.evals.agent $(if $(ENGINE),--engine $(ENGINE))

test:
	pytest

lint:
	ruff check .
	ruff format --check .

migrate:
	alembic upgrade head
