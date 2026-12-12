# Complaint Router

Фінансові компанії отримують скарги клієнтів у вигляді вільного тексту і мають передати кожну з них продуктовій команді, яка може її вирішити. Ручний triage повільний, а скарга, відправлена не туди, втрачає дні. Complaint Router читає скаргу і повертає одну з дев'яти продуктових черг (queues) з confidence score; predictions з високим confidence маршрутизуються автоматично, решта йде на manual triage. Модель тренується на архіві наративів CFPB Consumer Complaint Database (грудень 2011 – серпень 2026), який відтворюється помісячно (replay), щоб імітувати надходження нових даних. Кожен новий місяць версіонується, проходить quality gate і використовується для retraining candidate model, яку порівнюють з поточною моделлю перед promotion людиною, а drift моніториться, щоб проблеми з якістю помічати вчасно.

Design document: [docs/design.md](docs/design.md).

## Quick start

Потрібно: Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker з Compose, make (на Windows — Git Bash; без make кожну ціль можна виконати командою з [Makefile](Makefile)).

```bash
make setup            # .venv з uv.lock
make lint             # ruff check .
cp .env.example .env  # вписати власні паролі; AWS_* = ті самі значення, що MINIO_ROOT_*; для Lab 3 — AZURE_OPENAI_*
make up               # PostgreSQL, MinIO, MLflow, Airflow
```

| Service | URL |
|---|---|
| Airflow UI | http://localhost:8080 (без логіну, лише localhost) |
| MLflow UI | http://localhost:5000 |
| MinIO console | http://localhost:9001 (логін з `.env`) |
| PostgreSQL | `localhost:5432`, database `router` |

## Lab 2

### 1. Data versioning

Raw data — sample з архіву CFPB: 19 місячних файлів `data/raw/complaints_2025-01.csv` … `complaints_2026-07.csv`, по 3 000 рядків, 87 MB разом. Повний архів більший за 200 MB (1.37 GB у zip), тому sample: [sample.py](src/complaint_router/sample.py) бере з кожного календарного місяця рядки з наративом, прибирає точні дублікати тексту в межах місяця і лишає випадкові 3 000 рядків з `random_state=42`, відсортовані за `Complaint ID`.

Версіонування: DVC 3.67.1, remote типу S3 на MinIO (bucket `dvc`, endpoint `http://localhost:9000`). Конфігурація remote лежить у [.dvc/config](.dvc/config); ключі доступу — лише в `.env` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`).

Отримати дані на clean clone, коли MinIO працює (`make up`):

```bash
make pull     # те саме: uv run --env-file .env dvc pull
uv run dvc status
```

Що має прийти: каталог `data/raw`, 19 файлів, 91 076 246 байт, md5 каталогу `13b5062c6f921975f073ea479134acdb.dir` (записаний у [data/raw.dvc](data/raw.dvc)). `dvc status` після pull відповідає `Data and pipelines are up to date.`

MinIO локальний, тому на іншій машині bucket спершу порожній. Sample детермінований, тож його можна відтворити з джерела і отримати той самий md5:

```bash
# завантажити CCDB_Export_9 … CCDB_Export_20 (січень 2025 – липень 2026) з сторінки архіву CFPB у ../cfpb_archive
uv run python -m complaint_router.sample ../cfpb_archive
uv run dvc status                        # up to date: md5 збігається з data/raw.dvc
uv run --env-file .env dvc push
```

### 2. ETL pipeline

DAG [monthly_pipeline](dags/monthly_pipeline.py) в Airflow 3.3.1: `extract → validate → transform → quality_check → load → build_features`. Логіка кожного task — функція в [pipeline.py](src/complaint_router/pipeline.py).

| Task | Що робить |
|---|---|
| `extract` | Читає `data/raw/complaints_<місяць>.csv`, лишає рядки з `Date received` у межах data interval |
| `validate` | Schema: потрібні колонки, дати парсяться, `Complaint ID` — унікальне ціле число |
| `transform` | Лишає 4 колонки, робить mapping `Product` → queue, прибирає e-mail і телефони, відкидає наративи коротші за 20 символів |
| `quality_check` | Quality gate: ≥ 500 рядків, 0 продуктів без mapping, відкинуто ≤ 5 % рядків |
| `load` | Delete-then-insert місяця в `dwh.complaints` |
| `build_features` | Delete-then-insert місяця в `features.complaint_features` з `feature_version` |

Batch. Schedule заданий явно: `CronDataIntervalTimetable("0 0 1 * *", timezone="UTC")`, тобто data interval — календарний місяць. Tasks беруть `data_interval_start` і `data_interval_end` з контексту run; поточний час ніде не використовується.

Завантажити всі 19 місяців: `make backfill` знімає DAG з паузи, і scheduler сам проганяє кожен місяць від 2025-01 до 2026-07 (`catchup=True`). Запустити або перезапустити один місяць за logical date:

```bash
make run-month MONTH=2026-03
# docker compose exec airflow airflow backfill create --dag-id monthly_pipeline \
#   --from-date 2026-03-01 --to-date 2026-03-01 --reprocess-behavior completed \
#   --dag-run-conf '{"raw_dir": "raw"}'
make count
```

Logical date run-а — початок місяця (`2026-03-01`); у run id Airflow пише кінець interval (`scheduled__2026-04-01…`). Після run за березень у `dwh.complaints` для `batch_month = 2026-03-01` лежать рядки з `date_received` від 2026-03-01 до 2026-03-31 і ніякі інші.

Idempotency. `load` виконує в одній транзакції `DELETE FROM dwh.complaints WHERE batch_month = %s` і потім `INSERT`; `build_features` так само для своєї таблиці. Той самий interval (2026-03) запущено двічі:

| | `dwh.complaints`, 2026-03 | `features.complaint_features`, 2026-03 | `dwh.complaints`, усього |
|---|---|---|---|
| Після першого run | 3000 | 3000 | 57000 |
| Після другого run | 3000 | 3000 | 57000 |

Quality gate. [bad_batch.py](src/complaint_router/bad_batch.py) робить зламану копію місяця: у 30 % рядків (900 з 3 000) `Product` замінено на невідомий `Crypto wallet`. Run отримує цей файл через параметр `raw_dir`:

```bash
uv run python -m complaint_router.bad_batch 2026-07
docker compose exec airflow airflow backfill create --dag-id monthly_pipeline \
  --from-date 2026-07-01 --to-date 2026-07-01 --reprocess-behavior completed \
  --dag-run-conf '{"raw_dir": "bad"}'
```

`quality_check` падає з `quality gate failed for 2026-07: unmapped product rate 0.3 (products: ['Crypto wallet'])`, `load` і `build_features` отримують `upstream_failed`, а в `dwh.complaints` за 2026-07 лишаються попередні 3 000 рядків. Повернути run у зелений стан: `make run-month MONTH=2026-07` (ціль явно передає `raw_dir=raw`, бо перезапуск інакше успадковує параметри попереднього run).

Failed task:

![Quality gate failed](docs/screenshots/quality-gate-failed.png)

Successful run:

![Successful run](docs/screenshots/run-success.png)

### 3. Feature table

`features.complaint_features`: один рядок на скаргу і `feature_version`. Єдиний input моделі — колонка `text`. Звідки кожна колонка береться під час serving, описано в [design.md, 5.3](docs/design.md#53-techniques). Feast не використовується.

### 4. Baseline і модель

Split за часом, без перемішування: train 2025-01 … 2025-12, validation 2026-01 … 2026-03, test 2026-04 … 2026-07 (обґрунтування в [design.md, 5.4](docs/design.md#54-experimentation-and-validation)). Перед split прибрано 1 516 точних дублікатів тексту. Рядків: train 34 688, validation 8 903, test 11 893.

| Model | Validation macro-F1 | Test macro-F1 | Test accuracy |
|---|---|---|---|
| `keyword-rules` (rule: keywords з [configs/keywords.yaml](configs/keywords.yaml), інакше найчастіша черга з train) | 0.471 | 0.477 | 0.442 |
| `tfidf-logreg` (TF-IDF unigrams і bigrams + logistic regression) | 0.732 | 0.743 | 0.772 |

Модель обходить rule на 0.266 macro-F1 на test.

### 5. MLflow і reproduce

Tracking server: MLflow 3.16.1 з `compose.yaml`, backend store — PostgreSQL (database `mlflow`), artifact store — MinIO (bucket `mlflow`), UI на http://localhost:5000.

```bash
make train       # uv run python -m complaint_router.train --register
```

[train.py](src/complaint_router/train.py) читає `features.complaint_features` і створює два runs в experiment `complaint-router`: `keyword-rules` і `tfidf-logreg`. Кожен run має params (межі split, кількість рядків, hyperparameters), metrics і tags `data_version` (md5 з `data/raw.dvc`), `git_commit` і `feature_version`. З `--register` run `tfidf-logreg` стає новою версією моделі `complaint-router` з тими самими tags і alias `champion`.

Зараз зареєстровано: `complaint-router` v2, alias `champion`, run `392056fd997346efa428f147789b1940`, `data_version = 13b5062c6f921975f073ea479134acdb.dir`, `git_commit = 4835b5573fa6489f69af9e940cebcfc842fadab1`.

Завантаження моделі з ноутбука: `mlflow.sklearn.load_model("models:/complaint-router@champion")`. Потрібна змінна `MLFLOW_ENABLE_PROXY_MULTIPART_DOWNLOAD=false` (є в `.env.example`), інакше client пробує качати напряму з `minio:9000`.

Reproduce. Одна команда відтворює зареєстровану версію з її tags:

```bash
make reproduce              # champion; або make reproduce VERSION=2
# uv run --env-file .env python -m complaint_router.reproduce [--version 2]
```

[reproduce.py](src/complaint_router/reproduce.py) читає `git_commit` і `data_version` версії моделі, робить `git checkout` цього commit і `dvc pull data/raw.dvc`, перевіряє, що md5 збігається з tag, перебудовує `dwh` і `features` тими самими функціями pipeline, тренує і логує новий run з tag `reproduces`, а потім повертає робочу гілку. Working tree має бути без незакомічених змін.

Tolerance: `test_macro_f1` нового run має відрізнятися від зареєстрованого не більше ніж на 0.005. Дані, split і seed фіксовані, тому на тій самій машині різниця нульова; tolerance покриває інші версії BLAS або ОС. Останній прогін:

```
test_macro_f1: registered 0.742464, reproduced 0.742464, diff 0.000000
OK: within the tolerance 0.005 (run e02deaccb56f44b9899081d8a1e3e0d6)
```

## Lab 3

### 1. LLM component

LLM робить ту саму задачу, що й модель з Lab 2: читає текст скарги і повертає одну з 9 черг. Два варіанти: `llm-zero-shot` (у prompt лише опис черг) і `rag` (у prompt додаються найсхожіші минулі скарги з їхніми чергами).

Corpus: 360 наративів CFPB із train period (2025-01 … 2025-12), по 40 на чергу, вибрані з `features.complaint_features` з seed 42. Дані публічні й версіонуються в DVC разом з усім sample (`data_version` той самий, що в Lab 2).

Inference: API, Azure OpenAI, deployment `gpt-4o-mini`. Endpoint і ключ — у `.env` (`AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`), назва deployment і всі параметри — у [configs/llm.yaml](configs/llm.yaml).

### 2. LLM baseline

```bash
make llm-baseline     # uv run python -m complaint_router.llm_baseline
```

[llm_baseline.py](src/complaint_router/llm_baseline.py) бере 300 випадкових рядків test period (seed 42), питає LLM з prompt [prompts/classify.txt](prompts/classify.txt) (`temperature=0`, `max_tokens=20`) і логує run `llm-zero-shot` у той самий experiment `complaint-router`. Метрика та сама, що в Lab 2; на тих самих 300 рядках рахується і `champion`.

| Model | Rows | Test macro-F1 | Test accuracy |
|---|---|---|---|
| `keyword-rules` | весь test, 11 893 | 0.477 | 0.442 |
| `tfidf-logreg` (`champion`) | весь test, 11 893 | 0.743 | 0.772 |
| `tfidf-logreg` (`champion`) | ті самі 300 | 0.730 | |
| `llm-zero-shot`, run `d88c899ea3b3403886d61bf5deb168b5` | 300 | 0.647 | 0.627 |

LLM без training обходить rule, але поступається `tfidf-logreg` на 0.083 macro-F1. Відповіді API не цілком детерміновані навіть з `temperature=0`: три прогони того самого коду дали macro-F1 0.635, 0.657 і 0.647.

Prompt — це файл. Run має tag `prompt_sha256` (sha256 файлу) поруч із `data_version` і `git_commit`; зміна файлу дає новий run з новим хешем.

### 3. Retrieval pipeline

Ingestion: corpus → chunks (800 символів, overlap 100) → embeddings (`sentence-transformers/all-MiniLM-L6-v2`, локально на CPU через fastembed) → таблиця `rag.chunks` у PostgreSQL з pgvector. Chunk size, overlap, embedding model і top-k лежать лише в [configs/llm.yaml](configs/llm.yaml).

Перебудувати index з corpus (потрібні `make up` і завантажені таблиці з Lab 2):

```bash
make index            # uv run python -m complaint_router.rag_index
```

Команда друкує `documents: 360, chunks: 735`. Вона видаляє таблицю і створює її заново, тому повторний запуск дає той самий index.

Query path: питання → embedding → top-k chunks за cosine distance → prompt [prompts/rag.txt](prompts/rag.txt) з цими chunks → LLM → черга. Діаграма — в [design.md, 6.1](docs/design.md#retrieval-pipeline).

### 4. Evaluation

Evaluation set: [eval/questions.jsonl](eval/questions.jsonl), 30 питань. Кожне має id релевантної скарги з corpus (`complaint_id`) і reference answer (`queue`). Питання згенеровані LLM з документів corpus і прочитані мною; вони перефразовують скаргу без назв компаній і без унікальних фраз документа.

```bash
make rag-eval         # uv run python -m complaint_router.rag_eval
```

[rag_eval.py](src/complaint_router/rag_eval.py) рахує hit rate at k і MRR (релевантна скарга серед top-k chunks) та answer accuracy (черга від LLM збігається з reference answer) і логує по одному run на значення параметра. Змінюється один параметр, `top_k`; решта фіксована.

| `top_k` | Run ID | Hit rate | MRR | Answer accuracy |
|---|---|---|---|---|
| 1 | `f3076aaf67374979bd819a6dcaf12952` | 0.533 | 0.533 | 0.833 |
| 3 | `a905ad73915f46458798846a5cf62ba5` | 0.800 | 0.656 | 0.967 |
| 5 | `5ed63bb95756465fb6e1fe37e773626c` | 0.867 | 0.671 | 0.967 |

Після `top_k=3` answer accuracy не росте, а prompt довшає в півтора раза, тому в конфігурації лишається 3. Answer accuracy вища за hit rate, бо кожен chunk у prompt підписаний своєю чергою: відповідь буває правильною і тоді, коли знайдено не ту саму скаргу, а сусідні з тієї самої черги. На 30 питаннях одна відповідь змінює метрику на 0.033.

### 5. Cost і latency

Кожен run логує `calls`, `tokens_in`, `tokens_out`, `cost_usd`, `cost_usd_per_call`, `latency_p50_ms` і `latency_p95_ms`. Tokens — ті, що повертає API в `usage`; ціна — $0.15 за 1M input і $0.60 за 1M output tokens (`configs/llm.yaml`). Latency — час одного виклику API з ноутбука; усі prompts різні, тож повторів того самого prompt немає.

| Run | Calls | Tokens in | Tokens out | Cost, USD | USD per request | p50, ms | p95, ms |
|---|---|---|---|---|---|---|---|
| `llm-zero-shot` | 300 | 112 871 | 873 | 0.0175 | 0.000058 | 406 | 889 |
| `rag-top1` | 30 | 8 185 | 98 | 0.0013 | 0.000043 | 434 | 893 |
| `rag-top3` | 30 | 16 436 | 105 | 0.0025 | 0.000084 | 392 | 721 |
| `rag-top5` | 30 | 24 575 | 104 | 0.0037 | 0.000125 | 428 | 761 |

API проти локального inference — у [design.md, 6.3 і 6.7](docs/design.md#63-performance).

## Maturity scorecard

| Property | Evidence a reviewer checks | Added in |
|---|---|---|
| Repository reproducible from a clean clone | CI зелений; `make setup` і `make lint` працюють на clean clone | Lab 1 |
| Design document exists and is current | [docs/design.md](docs/design.md) відповідає template, кожен розділ заповнений або позначений як assumption | Lab 1 |
| Data versioned | `make pull` отримує `data/raw` з DVC remote на MinIO; md5 `13b5062c6f921975f073ea479134acdb.dir` у [data/raw.dvc](data/raw.dvc) ([Data versioning](#1-data-versioning)) | Lab 2 |
| Pipeline idempotent | Interval 2026-03 запущено двічі: 3000 і 3000 рядків, обидва числа в [ETL pipeline](#2-etl-pipeline) | Lab 2 |
| Quality gate present | Batch з 30 % невідомих продуктів валить `quality_check`: [скріншот](docs/screenshots/quality-gate-failed.png) і команди в [ETL pipeline](#2-etl-pipeline) | Lab 2 |
| Experiments tracked | Кожен run в experiment `complaint-router` на http://localhost:5000 має params, metrics і tags `data_version`, `git_commit` ([MLflow і reproduce](#5-mlflow-і-reproduce)) | Lab 2 |
| Model registered with lineage | `complaint-router` v2, alias `champion`, tags `data_version` і `git_commit`; `make reproduce` відтворює її з різницею 0.000000 | Lab 2 |
| LLM component evaluated | [eval/questions.jsonl](eval/questions.jsonl), 30 питань; `make rag-eval` логує hit rate, MRR і answer accuracy як runs `rag-top1`, `rag-top3`, `rag-top5` ([Evaluation](#4-evaluation)) | Lab 3 |
| Prompts versioned | [prompts/classify.txt](prompts/classify.txt) і [prompts/rag.txt](prompts/rag.txt); sha256 файлу — tag `prompt_sha256` на кожному LLM run | Lab 3 |
| Cost and latency recorded | Кожен LLM run має tokens in і out, `cost_usd`, `latency_p50_ms`, `latency_p95_ms` ([Cost і latency](#5-cost-і-latency)) | Lab 3 |

## Repository layout

```
.github/workflows/lint.yml   CI: make setup і make lint на кожен push
.dvc/config                  DVC remote (MinIO), без ключів
compose.yaml                 PostgreSQL з pgvector, MinIO, MLflow, Airflow
configs/queues.yaml          mapping продуктів CFPB у 9 черг
configs/keywords.yaml        keywords для baseline keyword-rules
configs/llm.yaml             LLM, chunking, embedding model, top-k
prompts/                     prompt-файли для LLM
eval/questions.jsonl         evaluation set, 30 питань
dags/monthly_pipeline.py     Airflow DAG
data/raw.dvc                 версія raw-даних
docker/                      Dockerfiles для Airflow і MLflow, init.sql для PostgreSQL
docs/design.md               design document з діаграмами
docs/screenshots/            скріншоти Airflow UI
params.yaml                  split і hyperparameters
src/complaint_router/        sample, pipeline, cleaning, rules, train, reproduce, llm, llm_baseline, rag_index, rag_eval
Makefile                     setup, lint, up, pull, backfill, run-month, count, train, reproduce, llm-baseline, index, rag-eval
pyproject.toml, uv.lock      залежності
```

## Data

Архів наративів CFPB Consumer Complaint Database, публічні дані уряду США:
https://www.consumerfinance.gov/foia-requests/foia-electronic-reading-room/cfpb-consumer-complaint-database-narratives-archive/

Дані не зберігаються в git: `data/raw` відстежує DVC.
