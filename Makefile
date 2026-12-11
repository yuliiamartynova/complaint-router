-include .env
export

AIRFLOW = docker compose exec airflow airflow
MONTH ?= 2026-03

setup:
	uv sync

lint:
	uv run ruff check .

up:
	docker compose up -d --build

down:
	docker compose down

pull:
	uv run dvc pull

backfill:
	$(AIRFLOW) dags unpause monthly_pipeline

run-month:
	$(AIRFLOW) backfill create --dag-id monthly_pipeline --from-date $(MONTH)-01 --to-date $(MONTH)-01 --reprocess-behavior completed --dag-run-conf '{"raw_dir": "raw"}'

count:
	docker compose exec postgres psql -U postgres -d router -c "SELECT batch_month, count(*) FROM dwh.complaints GROUP BY 1 ORDER BY 1"

train:
	uv run python -m complaint_router.train --register

reproduce:
	uv run python -m complaint_router.reproduce $(if $(VERSION),--version $(VERSION))

.PHONY: setup lint up down pull backfill run-month count train reproduce
