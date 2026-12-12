# Complaint Router: design document

## 1 Overview

Фінансові компанії отримують скарги клієнтів у вигляді вільного тексту і мають передати кожну з них продуктовій команді, яка може її вирішити. Ручний triage повільний, а скарга, відправлена не туди, втрачає дні, поки переходить між командами. Complaint Router читає скаргу і повертає одну з дев'яти продуктових черг (queues) з confidence score; predictions з високим confidence маршрутизуються автоматично, решта йде на manual triage. Модель тренується на архіві наративів CFPB Consumer Complaint Database, проходить retraining на кожному новому місячному batch і моніториться на drift. Мета  щоб більшість скарг потрапляла до правильної команди без ручної роботи.

## 2 Motivation

 У production дані постійно змінюються: назви продуктів змінюються з роками, змінюється і розподіл скарг і модель потребує retraining на нових даних, порівняння з поточною моделлю і monitoring під час роботи. Для цього потрібні pipeline, model registry, сервіс і monitoring, а не ноутбук.

Хто використовує predictions:
- Intake system. У курсі це клієнтський скрипт. Вона викликає `router-api` для кожної нової скарги і ставить тікет у повернуту чергу.
- Triage analysts. Вони обробляють скарги з низьким confidence і виправляють неправильні черги.

Як часто: навантаження як у CFPB у 2026 році, близько 600 000 скарг на місяць (497 000–672 000 у січні–серпні 2026, пораховано в архіві). Це близько 20 000 на день, або в середньому 0.23 requests per second.

Що відбувається, коли prediction хибний:
- Неправильна черга з високим confidence: тікет потрапляє не до тієї команди, і його перепризначають вручну. Це найдорожча помилка, тому threshold підібрано так, щоб вона була рідкісною (розділ 3).
- Низький confidence: тікет іде на manual triage. Повільніше, але безпечно.
- Сервіс недоступний: intake system відправляє все на manual triage. Нічого не губиться.

## 3 Success metrics

| Layer | Metric | Target | Type |
|---|---|---|---|
| Business | Automation rate: частка скарг, маршрутизованих автоматично, за умови що серед них не більше 5 % помилок | ≥ 70 % (assumption: реальної служби, на якій можна виміряти, немає) | Optimizing: threshold обирається так, щоб максимізувати її при обмеженні 5 % |
| Model | Macro-F1 за 9 чергами на test period | ≥ baseline + 0.15, тобто ≥ 0.627 (baseline `keyword-rules` у Lab 2 дав 0.477; зараз 0.743, див. 7.2) | Satisficing: умова для promotion моделі |
| System | p95 latency `POST /route` | ≤ 300 ms (assumption: достатньо швидко для вебформи) | Satisficing |

## 4 Requirements and constraints

### Functional requirements

| # | Requirement |
|---|---|
| F1 | Input: `POST /route` з JSON `{complaint_id, narrative}`. `narrative` має бути від 20 до 20 000 символів. |
| F2 | Output: `{queue, confidence, route, model_version}`, де `route` = `auto`, якщо `confidence` ≥ threshold, інакше `manual`. Threshold зберігається разом з моделлю. |
| F3 | Хто викликає: intake system, з API key. Анонімного доступу немає. |
| F4 | `POST /feedback` `{complaint_id, true_queue}`: виправлення від triage analyst. |
| F5 | `GET /health`: сервіс працює і модель завантажена. `GET /metrics`: requests, errors і latency для Prometheus. |
| F6 | Кожен prediction логується з model version, predicted queue, confidence і latency (6.6). |
| F7 | Щомісячний pipeline робить retraining на нових даних і реєструє candidate model. Promotion робить людина (5.5). |

### Non-functional requirements

| Category | Requirement |
|---|---|
| Freshness | Prediction рахується із request у момент запиту. Retraining раз на місяць, коли labels за минулий місяць зібрані повністю. Assumption: щомісячного retraining достатньо, бо розподіл скарг змінюється за місяці, а не за години. |
| Latency and throughput | p95 ≤ 300 ms при 10 requests per second. Assumption: 10 requests per second — це приблизно в 43 рази більше за середнє 2026 року, що покриває пікові години. |
| Availability and fallback | ≥ 99 % успішних health checks під час демо. Fallback: якщо `router-api` недоступний, відповідає довше за 1 с або повертає помилку, тікет іде на manual triage. |
| Reproducibility | Будь-яку модель можна перебудувати з git commit, DVC data version і `uv.lock`; random seeds зафіксовані. Одна команда на модель з Lab 2. |
| Adaptability | Нові дані надходять як нова місячна partition через ingestion pipeline. Нова модель реєструється в MLflow як `challenger` і замінює `champion` лише після схвалення людиною. |
| Observability without ground truth | Labels приходять приблизно через 15 днів після prediction (5.2). До того я відстежую розподіл predicted queues, частку predictions з низьким confidence, довжину текстів, помилки й latency. Macro-F1 рахується, коли надходять labels. |
| Cost and resources | Усе працює локально на одному ноутбуці (32 GB RAM, Intel i7-10750H, виміряно); Minikube отримує 4 GB. Training має вкладатися в 15 хвилин на CPU. Оцінка в хмарі: близько $960 на місяць (6.7). |

### 4.1 In scope and out of scope

In scope: routing однієї скарги в одну з 9 черг через API; щомісячний retraining на replay архіву CFPB; model registry з ручною promotion; monitoring і alerts.

Out of scope: routing до issue чи sub-issue; prediction відповіді компанії; інтеграція з реальною тікет-системою; streaming ingestion; мови, крім англійської. Агент (Lab 5) додається у своїй лабі.

---

## 5 Methodology

### 5.1 Problem statement

Framing: multi-class text classification з reject option. Input — текст скарги, output — ймовірність для кожної з 9 черг. Якщо ймовірність top-1 черги вища за threshold, використовується вона; інакше скарга йде на manual triage.

9 черг групують значення поля `Product` у CFPB (mapping у `configs/queues.yaml`):

| Queue | CFPB products |
|---|---|
| `CREDIT_REPORTING` | Credit reporting; Credit reporting, credit repair services, or other personal consumer reports; Credit reporting or other personal consumer reports |
| `DEBT_COLLECTION` | Debt collection |
| `BANKING` | Checking or savings account; Bank account or service |
| `CARDS` | Credit card; Prepaid card; Credit card or prepaid card |
| `MORTGAGE` | Mortgage |
| `STUDENT_LOAN` | Student loan |
| `VEHICLE_LOAN` | Vehicle loan or lease |
| `CONSUMER_LOAN` | Payday loan; Payday loan, title loan, or personal loan; Payday loan, title loan, personal loan, or advance loan; Consumer Loan; Debt or credit management |
| `PAYMENTS` | Money transfer, virtual currency, or money service; Money transfers; Virtual currency |

В архіві 21 різне значення `Product`. 20 з них мають mapping на чергу; останнє, `Other financial service`, має 292 наративи лише за 2015–2017 роки і відкидається.

Rejected framing: predict поле `issue` замість продукту. Це було б точніше, але issues десятки, у багатьох мало прикладів, і їхній список змінюється з часом. Triage desk насамперед потрібен продукт.

LLM component (Lab 3). LLM виконує ту саму задачу, що й модель з Lab 2: отримує текст скарги і повертає одну з 9 черг. Є два варіанти. `llm-zero-shot` бачить у prompt лише опис черг. `rag` додатково отримує top-k найсхожіших минулих скарг з їхніми чергами, знайдених у vector index. Corpus — минулі скарги з train period (5.2). Метрики ті самі, що в Lab 2 (macro-F1 і accuracy), тож результати стоять поруч із `keyword-rules` і `tfidf-logreg` в одному experiment. LLM не замінює `champion` у `router-api`: це ще один baseline і кандидат на допомогу triage analysts зі скаргами з низьким confidence.

### 5.2 Data

Source: архів наративів CFPB Consumer Complaint Database на consumerfinance.gov. У ньому скарги, отримані з 1 грудня 2011 до 14 серпня 2026, у 21 zip-файлі CSV (1.37 GB у zip, 9.3 GB розпакованими, 17.5 млн рядків). 3 851 415 рядків мають наратив; решта відкидається. CFPB припинив публікувати наративи 14 серпня 2026, тож архів більше не зростатиме. Це публічні дані уряду США.

Використані поля: `Date received`, `Product` (label), `Consumer complaint narrative` (текст), `Complaint ID`. Не використовуються: `ZIP code` (privacy) і поля, невідомі в момент надходження скарги, наприклад `Issue`, `Company response to consumer` і `Timely response?` (data leakage).

Що реально використовується (Lab 2). Повний архів більший за 200 MB, тому в роботі sample: 13 zip-файлів архіву за 2025-01 … 2026-07, з кожного календарного місяця береться до 3 000 наративів. `src/complaint_router/sample.py` лишає рядки з наративом, прибирає точні дублікати тексту в межах місяця і бере випадкові 3 000 рядків з `random_state=42`. Результат: 19 файлів `data/raw/complaints_YYYY-MM.csv`, 57 000 рядків, 87 MB, усі 16 колонок архіву без змін.

Batch grain: календарний місяць, один файл на місяць. DAG `monthly_pipeline` бере місяць з data interval запуску (`data_interval_start` … `data_interval_end`), а не з поточного часу.

Data version identifier: md5 каталогу `data/raw` з `data/raw.dvc` (зараз `13b5062c6f921975f073ea479134acdb.dir`). DVC remote: bucket `dvc` у MinIO. Цей хеш записується як tag `data_version` на кожен run і на кожну версію моделі в MLflow.

Arrival pattern. Архів відтворюється помісячно (replay): run за певний місяць завантажує саме цей місяць.

Labels and delay. Label — продукт, під яким подали скаргу. У реальному процесі правильна черга стає відомою лише після того, як команда обробила тікет. Assumption: label delay 15 днів після скарги, це вікно відповіді компанії в CFPB. У Lab 2 label береться з архіву разом з рядком; `label-feeder`, який видає label через 15 днів, з'явиться в Lab 4 разом з monitoring. На training це не впливає: train period закінчується щонайменше за місяць до validation.

Serving time vs training time:

| Data | Serving time | Training time |
|---|---|---|
| Narrative | У request | В архіві |
| Product label | Ні, це і є prediction | Так |
| Issue, відповідь компанії | Ні | Так, але не використовуються (data leakage) |

Data checklist:

| Item | Justification |
|---|---|
| Time axis | Кожен рядок має `Date received`. Місячні batches: 138 місяців містять наративи (2015-03 до 2026-07). Архів заморожений, тому «наступний місяць» береться з replay архіву зі змодельованим годинником; ціна цього — немає справді нових даних. В архіві вже є реальний drift: у січні 2026 частка кредитної звітності серед наративів упала з 58–81 % на місяць до приблизно 4 %, а кількість наративів на місяць — з 56–173 тис. до 10–22 тис. |
| History for a held-out period | В архіві близько 11 років наративів; у sample 19 місяців. Train: 2025-01 до 2025-12. Validation: 2026-01 до 2026-03. Test: 2026-04 до 2026-07. Кількість рядків після deduplication — у 7.2. |
| Labels with a known delay | Label — продукт. Assumption: приходить через 15 днів після скарги. |
| Text surface or corpus | Задача — text classification наративу. Corpus для Lab 3: 360 наративів із train period (2025-01 … 2025-12), по 40 на чергу, вибрані з `features.complaint_features` з seed 42. Це публічні дані CFPB, які вже версіонуються в DVC. У Lab 1 тут були названі статті «Ask CFPB» і регуляції з eCFR; corpus змінено, бо скарги вже проходять через pipeline з версією даних, а відповідь LLM перевіряється тією самою label, що й модель з Lab 2. |

### 5.3 Techniques

Baseline: `keyword-rules`. 10–20 keywords на чергу («credit report», «collector», «escrow», ...); перемагає черга з найбільшою кількістю збігів, а якщо збігів немає, береться найчастіша черга. Keywords лежать у `configs/keywords.yaml`. Training не потрібен (з train береться лише найчастіша черга), і модель має обійти baseline щонайменше на 0.15 macro-F1.

Candidate: `tfidf-logreg`. TF-IDF на unigrams і bigrams, далі logistic regression з `class_weight="balanced"` (class imbalance). Training на CPU займає хвилини, inference — мілісекунди, і модель дає probabilities для threshold.

Features:

Feature table: `features.complaint_features` у PostgreSQL, один рядок на скаргу і `feature_version` (зараз `v1`). Її заповнює task `build_features`.

| Column | Роль | Training source | Serving source |
|---|---|---|---|
| `text` | Єдиний input моделі | `build_text(narrative)` над `dwh.complaints`, рахує pipeline | Request: `router-api` викликає ту саму `build_text` над `narrative` із request |
| `queue` | Label | `Product` з архіву через `configs/queues.yaml` | Немає: це prediction; справжнє значення приходить пізніше через `POST /feedback` |
| `complaint_id`, `batch_month`, `event_date`, `feature_version` | Ключі, не features | Pipeline | `complaint_id` із request; решта не потрібна |

Windowed aggregates, lookups у warehouse і streams не використовуються: кожна feature рахується лише з тексту одного request.

`build_text` (`src/complaint_router/cleaning.py`) прибирає e-mail і телефони, переводить текст у lower case і викидає маски CFPB (`XXXX`, `XX/XX/XXXX`). Маски викидаються саме через training-serving skew: в архіві вони є, а в живому request їх не буде. TF-IDF vectorizer зберігається разом з моделлю як один sklearn `Pipeline`, тож training і serving використовують одне перетворення. Залишковий ризик skew: живі тексти містять справжні імена й номери там, де в архіві було порожньо.

Challengers. Наступні моделі пробуються лише як `challenger` через той самий процес порівняння (5.4); архітектура системи при цьому не змінюється, змінюється тільки модель усередині `router-api`.

| Challenger | Що змінюється | Що потрібно | Коли пробувати |
|---|---|---|---|
| TF-IDF з word і char n-grams + calibrated linear SVM | Char n-grams краще працюють з опечатками й формами слів | CPU, хвилини | Перший, майже без додаткової ціни |
| Sentence embeddings (наприклад, MiniLM або BGE) + logistic regression | Готова мовна модель дає embedding тексту і краще розуміє синоніми й перефразування | CPU для inference, embedding model не тренується | Якщо TF-IDF-моделі не досягають цілі macro-F1 |
| Fine-tuned transformer: DeBERTa-v3-base або ModernBERT-base | Модель донавчається на скаргах; ModernBERT читає до 8 000 tokens, тож довгі narratives майже не треба обрізати | GPU з 8 GB VRAM для training (assumption: ноутбук з 8 GB GPU, на поточному GTX 1650 Ti з 4 GB вміщуються лише малі моделі на зразок DistilBERT); ONNX або quantization для serving на CPU | Якщо embeddings не досягають цілі; лише після виміру p95 latency на CPU |

Обмеження для всіх challengers: p95 ≤ 300 ms на CPU, training на 300 000 рядків, а не на всіх 2.5 млн. Fine-tuned transformer тренуватиметься години, а не хвилини, тож для нього вимога «training ≤ 15 хв» у розділі 4 переглядається. Виграш обмежений шумом у labels: продукт обирає сам споживач.

LLM і retrieval (Lab 3). Усі налаштування лежать в одному файлі `configs/llm.yaml`.

| Що | Значення |
|---|---|
| LLM | Azure OpenAI, deployment `gpt-4o-mini`, `temperature=0`, `max_tokens=20`; текст скарги в prompt обрізається до 2 000 символів |
| Prompts | Файли `prompts/classify.txt` (zero-shot) і `prompts/rag.txt` (з retrieved chunks); sha256 файлу записується на run як tag `prompt_sha256` |
| Ingestion | `rag_index.py`: corpus → chunks по 800 символів з overlap 100 → embeddings → таблиця `rag.chunks` у PostgreSQL з pgvector |
| Embedding model | `sentence-transformers/all-MiniLM-L6-v2`, 384 виміри, локально на CPU через fastembed (ONNX) |
| Retrieval | Cosine distance, exact search без ANN index (735 chunks), `top_k=3` |
| Query path | Питання → embedding → top-k chunks → `prompts/rag.txt` → LLM → черга |

### 5.4 Experimentation and validation

Time-based split, а не random split. Скарги надходять у часі, і їхні формулювання змінюються; random split дав би моделі побачити майбутні дані. Train 2025-01 до 2025-12, validation 2026-01 до 2026-03, test 2026-04 до 2026-07 (межі в `params.yaml`). У повному архіві 41 % наративів з 2023 року — точні дублікати іншого наративу (1 093 632 з 2 645 239). Тому `train.py` сортує рядки за датою і лишає перше входження кожного `text` до split; інакше той самий текст міг би опинитися і в train, і в test.

Class distribution між train і test різний: кредитна звітність — близько 60 % train у sample (75 % у повному архіві) і лише близько 3 % validation і test. Тому threshold обирається на validation period, а головна метрика — macro-F1, яка рахує всі черги однаково.

Offline metric: macro-F1 за 9 чергами на test period. Threshold і automation rate рахуватимуться в Lab 4 разом з `router-api`. Обидві моделі (`keyword-rules` і `tfidf-logreg`) оцінюються на тих самих рядках; результати в 7.2.

Model comparison: кожен retraining реєструє `challenger`. Його оцінюють разом з поточним `champion` на останньому місяці з labels. Challenger можна промотувати, якщо його macro-F1 нижчий за champion не більше ніж на 0.005, а automation rate не нижчий.

Evaluation LLM-компонента (Lab 3). `llm-zero-shot` оцінюється на 300 випадкових рядках test period (seed 42) тими самими macro-F1 і accuracy; на тих самих рядках рахується і `champion`. Retrieval і `rag` оцінюються на evaluation set `eval/questions.jsonl`: 30 питань, кожне з id релевантної скарги з corpus і правильною чергою. Питання згенеровані LLM з документів corpus, перефразовані без назв компаній і унікальних фраз документа та прочитані мною. Метрики: hit rate at k і MRR (релевантний документ серед top-k chunks) та answer accuracy (черга від LLM збігається з правильною). Один параметр, `top_k`, змінюється на трьох значеннях (1, 3, 5), решта фіксована. Кожен run також логує tokens, вартість і p50/p95 latency. Результати в 7.2.

### 5.5 Human in the loop

| Event | Who | Action |
|---|---|---|
| Drift alert | ML owner (я) | Відкриває Evidently report і вирішує: це проблема в даних, яку треба виправити, чи реальна зміна, що потребує retraining. |
| Model promotion | ML owner | Порівнює `challenger` і `champion` у MLflow і вручну переносить alias `champion`. Pipeline сам ніколи не робить promotion. |
| Override хибного prediction | Triage analyst | Обирає правильну чергу; виправлення надсилається в `POST /feedback` і стає label при наступному retraining. |

---

## 6 Implementation

### 6.1 High-level design

Source усіх трьох діаграм: [diagrams/complaint-router.drawio](diagrams/complaint-router.drawio), по одній сторінці на діаграму.

#### System context

![System context](diagrams/1-system-context.png)

`label-feeder` намальований поза системою, бо він представляє label source — команду, яка вирішила тікет. У цьому курсі це Airflow task, що видає labels з архіву із затримкою 15 днів.

#### Data flow

![Data flow](diagrams/2-data-flow.png)

Три обов'язкові позначки:
- Version point: після ingestion. Каталог `data/raw` з місячними файлами версіонується в DVC, remote — bucket `dvc` у MinIO.
- Quality gate: task `quality_check`, після `transform` і перед `load`. Падає, якщо в batch менше 500 рядків, якщо хоч один продукт не має mapping на чергу або якщо `transform` відкинув більше 5 % рядків. Schema (колонки, дати, унікальний `Complaint ID`) перевіряє task `validate`. Якщо перевірка не пройшла, run зупиняється і batch не потрапляє в `dwh.complaints`.
- Training path і serving path: training читає `features.complaint_features`; `router-api` отримує текст у request і рахує з нього `text` тією самою функцією `build_text`. Feature store (Feast) немає.

DAG `monthly_pipeline`: `extract → validate → transform → quality_check → load → build_features`. `load` і `build_features` спершу видаляють рядки свого `batch_month`, потім вставляють нові, в одній транзакції, тому повторний run того самого місяця не дублює рядки.

#### Retrieval pipeline

```mermaid
flowchart LR
  subgraph ingest["Ingestion: rag_index.py"]
    A["features.complaint_features<br/>train period"] --> B["360 documents<br/>40 per queue"]
    B --> C["chunks<br/>800 chars, overlap 100"]
    C --> D["fastembed<br/>all-MiniLM-L6-v2"]
    D --> E[("pgvector<br/>rag.chunks")]
  end
  subgraph query["Query: rag_eval.py"]
    Q["question"] --> F["fastembed<br/>same model"]
    F --> R["top-k chunks<br/>cosine distance"]
    R --> P["prompts/rag.txt<br/>+ chunks"]
    P --> L["Azure OpenAI<br/>gpt-4o-mini"]
    L --> N["queue"]
  end
  E --> R
  N --> M["MLflow run: hit rate, MRR, accuracy,<br/>tokens, cost, latency, prompt_sha256"]
```

Chunk size, overlap, embedding model і top-k читаються з `configs/llm.yaml` і в ingestion, і в query path.

#### Deployment, first draft

![Deployment, first draft](diagrams/3-deployment.png)

### 6.2 Infra

| Component | Local | AWS | GCP | Azure |
|---|---|---|---|---|
| `MinIO`: object storage, buckets `dvc` (DVC remote) і `mlflow` (artifacts) | `pgsty/silo:RELEASE.2026-09-16T00-00-00Z` | Amazon S3 | Cloud Storage | Blob Storage |
| `DVC`: data versioning | DVC 3.67.1 з dvc-s3 3.3.0, remote на MinIO | S3 remote | GCS remote | Azure Blob remote |
| `PostgreSQL`: databases `airflow` і `mlflow` (metadata), `router` (schemas `dwh` і `features`; з Lab 4 таблиці `prediction_log` і `labels`) | PostgreSQL 16 | Amazon RDS | Cloud SQL | Azure Database for PostgreSQL |
| `Airflow`: DAG `monthly_pipeline` (`extract` → `validate` → `transform` → `quality_check` → `load` → `build_features`); з Lab 4 щоденна задача `label-feeder` | Apache Airflow 3.3.1, LocalExecutor, `airflow standalone` в одному контейнері | Amazon MWAA | Cloud Composer | Azure Data Factory |
| `MLflow`: experiment tracking і model registry; registered model `complaint-router`, aliases `challenger` і `champion` | MLflow 3.16.1, backend store у PostgreSQL, artifacts у MinIO через proxy сервера | SageMaker with MLflow | Vertex AI Experiments and Model Registry | Azure ML with MLflow |
| Vector store: таблиця `rag.chunks` у database `router` | pgvector 1.0.0, image `pgvector/pgvector:pg16` (той самий PostgreSQL) | OpenSearch Serverless vector search | Vertex AI Vector Search | Azure AI Search |
| LLM inference | API: Azure OpenAI, deployment `gpt-4o-mini` | Amazon Bedrock | Vertex AI generative AI | Azure OpenAI |
| `router-api`: FastAPI service з моделлю `champion`; `/route`, `/feedback`, `/health`, `/metrics` | Docker container, на Minikube з Lab 4 | Amazon EKS | GKE | AKS |
| Container registry для image `router-api:<git sha>` | Вбудований registry Minikube | Amazon ECR | Artifact Registry | Azure Container Registry |
| Kubernetes cluster (Lab 4) | Minikube 1.33.1, Kubernetes 1.30.0, 4 GB | Amazon EKS | GKE | AKS |
| `Evidently`: drift reports | Evidently | SageMaker Model Monitor | Vertex AI Model Monitoring | Azure ML model monitoring |
| `Prometheus` і `Grafana`: service metrics, dashboards, alerts | Prometheus, Grafana | Amazon CloudWatch | Cloud Monitoring | Azure Monitor |

Не використовується: feature store (Feast), бо всі features беруться з тексту одного request; feature table — звичайна таблиця PostgreSQL. Embedding model працює локально на CPU; LLM викликається як API, свого LLM service немає.

Що де зберігається:

| Storage | Що | Хто пише | Хто читає |
|---|---|---|---|
| `data/raw` (локально, під DVC) | Місячні CSV із sample архіву CFPB, усі колонки без змін | `sample.py` | task `extract` |
| MinIO `dvc` | DVC remote: версії `data/raw` | `dvc push` | `dvc pull` |
| `data/staging` (локально, не версіонується) | Проміжні CSV одного run: `extract.csv`, `clean.csv` | `extract`, `transform` | `validate`, `transform`, `quality_check`, `load` |
| PostgreSQL `router.dwh.complaints` | Clean layer, один рядок на скаргу: `complaint_id`, `batch_month`, `date_received`, `product`, `queue`, `narrative` (без e-mail і телефонів) | `load` | `build_features` |
| PostgreSQL `router.features.complaint_features` | Feature table (5.3) з `feature_version` | `build_features` | `train.py` |
| PostgreSQL `router.rag.chunks` | Vector index: `chunk_id`, `complaint_id`, `queue`, `text`, `embedding` (384 виміри) | `rag_index.py` | `rag_eval.py` |
| MinIO `mlflow` | Artifacts версії моделі: sklearn pipeline (TF-IDF vectorizer + logistic regression) | MLflow (з `train.py`) | `router-api` |
| PostgreSQL `airflow` | Metadata Airflow: DAG runs, task instances | Airflow | Airflow UI |
| PostgreSQL `mlflow` | Runs, params, metrics, model versions, aliases, tags | MLflow | MLflow UI, `router-api` |
| PostgreSQL `router.prediction_log` | `request_id`, `created_at`, `complaint_id`, `model_version`, `queue`, `confidence`, `route`, `latency_ms`, `text_hash`, `text_len` (без тексту наративу) | `router-api` | Evidently, Grafana |
| PostgreSQL `router.labels` | `complaint_id`, `true_queue`, `source` (`label-feeder` \| `analyst`), `received_at` | `label-feeder`, `POST /feedback` | Evidently (macro-F1), `train` |

Clean layer переїхав з Parquet у MinIO (план Lab 1) у PostgreSQL: так idempotency перевіряється одним `SELECT count(*)`, а training читає одну таблицю.

Model lineage. `data_version` — md5 з `data/raw.dvc`. Кожен run у MLflow і кожна версія `complaint-router` мають tags `data_version`, `git_commit` і `feature_version`. Разом з `uv.lock` цього достатньо, щоб перебудувати модель: `python -m complaint_router.reproduce` робить checkout commit і даних, перебудовує таблиці, тренує і порівнює macro-F1 (Reproducibility, розділ 4).

### 6.3 Performance

Тільки online inference. Intake system черга потрібна в момент надходження скарги, тому `router-api` обробляє одну скаргу на request. Batch inference не потрібен, бо жодному consumer не потрібні predictions одразу за цілий місяць.

| Path | Budget |
|---|---|
| `POST /route` | p95 ≤ 300 ms. Inference TF-IDF з logistic regression займає кілька мілісекунд на CPU (assumption, виміряємо в Lab 4). |
| Throughput | 10 requests per second з однією replica. |
| Retraining | ≤ 15 хв на CPU, не більше 300 000 training rows (sample з 2.5 млн). |

LLM (Lab 3), виміряно з ноутбука через API: `llm-zero-shot` p50 406 ms і p95 889 ms на 300 викликах; `rag` з `top_k=3` p50 392 ms і p95 721 ms на 30 викликах (лише виклик LLM, без embedding і пошуку). Це не вкладається в budget p95 ≤ 300 ms для `POST /route`, тому LLM лишається поза online path.

Inference: API, а не локальна модель. Локальний vLLM потребує Linux з NVIDIA GPU; на цьому ноутбуці (Windows, GTX 1650 Ti з 4 GB) лишається CPU, де мала модель на 0.5–1.5 млрд параметрів відповідає секундами і займає близько 7 GB пам'яті. API дає сильнішу модель без GPU і коштує центи за весь evaluation (6.7); ціна цього — тексти скарг ідуть до третьої сторони (6.5), latency залежить від мережі, а відповіді не цілком детерміновані.

### 6.4 Security

- Secrets (паролі MinIO і PostgreSQL, API key, токен бота для alerts) лежать у локальному файлі `.env`, який git ігнорує; `.env.example` містить назви без значень. `compose.yaml` читає їх з `.env`. У Lab 4 вони стануть Kubernetes Secrets.
- DVC: у git лежить `.dvc/config` з URL remote і endpoint; ключі доступу DVC бере зі змінних `AWS_ACCESS_KEY_ID` і `AWS_SECRET_ACCESS_KEY` з `.env`.
- MLflow client не має ключів MinIO: artifacts ідуть через tracking server (`--serve-artifacts`).
- Усі порти в `compose.yaml` прив'язані до `127.0.0.1`. Airflow UI працює без логіну (`SIMPLE_AUTH_MANAGER_ALL_ADMINS`), MLflow UI теж; це прийнятно лише тому, що вони доступні тільки з localhost.
- `POST /route` і `POST /feedback` вимагатимуть API key (Lab 4).
- Ключ Azure OpenAI лежить лише в `.env` (`AZURE_OPENAI_API_KEY`); endpoint теж там, назва deployment — у `configs/llm.yaml`.

### 6.5 Data privacy

- CFPB публікував наративи лише за згодою споживача й замінював імена та номери рахунків на `XXXX`. У даних усе ще є ZIP codes і можуть бути персональні деталі, які CFPB пропустив.
- Raw-файли в `data/raw` і в DVC remote містять усі колонки архіву, зокрема `ZIP code`. Task `transform` лишає тільки `Complaint ID`, `Date received`, `Product` і наратив та видаляє з тексту e-mail і телефони (`scrub_pii`), тож у `dwh` і `features` їх уже немає. Prediction log не зберігатиме текст наративу.
- У MLflow потрапляють лише params, metrics і модель; тексти скарг як artifacts не логуються. Vocabulary TF-IDF усередині моделі містить окремі слова й bigrams з наративів.
- LLM-компонент надсилає тексти скарг в Azure OpenAI. Це вже очищений `text` (без e-mail, телефонів і масок) з публічного архіву; для справжніх скарг клієнтів це було б окреме рішення про передачу даних третій стороні.
- Дані зберігаються до 2027-02-28 (кінець курсу), після чого видаляються. Prediction logs зберігаються 90 днів.

### 6.6 Monitoring and alarms

First draft; Lab 4 його реалізує. Кожен prediction логується в PostgreSQL з часом, model version, predicted queue, confidence, route і latency.

| Metric | Alert when | Severity |
|---|---|---|
| Error rate `router-api` | > 1 % протягом 10 хв | page |
| p95 latency `/route` | > 300 ms протягом 10 хв | page |
| Stale data: `ingest_month` завантажив місяць, не новіший за попередній run | будь-коли | page |
| Prediction drift: розподіл predicted queues порівняно з train (PSI, Evidently, щодня) | PSI > 0.2 | warning |
| Частка predictions з низьким confidence за 7 днів | > 30 % | warning |
| Macro-F1 на labeled data, щотижня, коли labels надійшли | падає більш ніж на 0.05 | page, рішення про retraining |

Alerts надходять з Grafana до ML owner (мене) на e-mail або в Telegram.

### 6.7 Cost

Місячна вартість cloud-стовпця з 6.2 в AWS, us-east-1, за умови роботи без перерв (730 годин). Ціни зі сторінок AWS; рядки з позначкою «assumption» використовують розміри, які я обрала.

| Component | AWS service | Calculation | USD per month |
|---|---|---|---|
| Kubernetes control plane | EKS | 730 h × $0.10 | 73 |
| Kubernetes nodes | 2 × EC2 t3.medium (assumption: $0.042 per hour) | 2 × 730 × $0.042 | 61 |
| Orchestrator | MWAA, small | 730 h × $0.49 | 358 |
| Experiment tracking і model registry | SageMaker with MLflow, small | 730 h × $0.60 | 438 |
| Database | RDS PostgreSQL db.t4g.micro, 20 GB (assumption) | | 14 |
| Storage | S3, 50 GB (assumption) | 50 × $0.023 + requests | 2 |
| Container registry | ECR, 2 GB | 2 × $0.10 | 0.2 |
| Monitoring | CloudWatch і Model Monitor (assumption: невелике використання) | | 11 |
| Total | | | близько 960 |

83 % вартості — два managed services, що працюють постійно: MWAA і MLflow. Якщо запускати Airflow і MLflow самостійно на EKS nodes, вартість упала б приблизно до $200 на місяць.

LLM (Lab 3), виміряно з runs у MLflow, ціна `gpt-4o-mini` $0.15 за 1M input і $0.60 за 1M output tokens:

| Run | Tokens на request (in / out) | USD на request | USD на місяць при 600 000 скарг |
|---|---|---|---|
| `llm-zero-shot` | 376 / 3 | 0.000058 | близько 35 |
| `rag`, `top_k=3` | 548 / 4 | 0.000084 | близько 50 |

Увесь evaluation цієї лаби (390 викликів) коштував $0.025. Embedding model і pgvector працюють локально на CPU і нічого не коштують. Локальний inference не коштував би грошей за виклик, але потребував би GPU-машини, якої немає (6.3).

### 6.8 Integration points

| Party | Direction | Contract |
|---|---|---|
| CFPB archive (data owner: Consumer Financial Protection Bureau) | in | Zip-файли CSV на consumerfinance.gov, без SLA, нових даних після 2026-08-14 немає. Файли завантажуються один раз, sample зберігається в `data/raw` під DVC (remote у MinIO). Schema change ловить task `validate`, новий продукт без mapping — `quality_check`. |
| `label-feeder` (label source) | in | Видає `{complaint_id, true_queue}` через 15 днів після дати скарги. Lab 4; у Lab 2 label приходить у тому самому файлі. |
| `train.py` → MLflow | out | Tracking server на `http://localhost:5000`; кожен run має params, metrics і tags `data_version` та `git_commit`. |
| MLflow registry → `router-api` | out | Lab 4 завантажує `models:/complaint-router@champion`. |
| Intake system (consumer) | out | Request і response як у F1 і F2. Якщо відповіді немає довше за 1 с або сталася помилка, тікет іде на manual triage. |
| Triage analysts | in і out | Отримують скарги з низьким confidence, надсилають overrides через `POST /feedback`. |

### 6.9 Risks and uncertainties

| Risk | Mitigation |
|---|---|
| Архів заморожений, справді нових даних немає. | Replay архіву помісячно; у Lab 4 додаємо штучний drift поверх реального. |
| Class imbalance і distribution shift: кредитна звітність — 75 % train і близько 4 % з 2026 року. | `class_weight="balanced"`, macro-F1 як метрика, threshold обирається на даних 2026 року. |
| Назви продуктів змінюються з роками. | Явний mapping; quality gate падає на невідомому продукті. |
| Багато дублікатів (41 % з 2023 року). | Deduplication до split. |
| Training-serving skew: API очищає текст інакше, ніж pipeline. | Одна функція очищення в обох місцях; vectorizer зберігається з моделлю. |
| Ресурси ноутбука. | Не більше 300 000 training rows; Minikube лише для serving. |

---

## 7 Appendix

### 7.1 Alternatives

| Alternative | Pros | Cons | Decision |
|---|---|---|---|
| LLM zero-shot classification за описами черг | Training не потрібен, розуміє нові формулювання | Виміряно в Lab 3: macro-F1 0.647 проти 0.730 у `champion` на тих самих рядках, p95 889 ms, плата за кожен виклик, відповіді не цілком детерміновані | Rejected як основна модель: нижча якість і не вкладається в latency budget 300 ms. Лишається baseline. |
| Локальний LLM inference (vLLM або Unsloth) замість API | Тексти не залишають машину, немає плати за виклик | Потрібен Linux з NVIDIA GPU; на CPU лише мала модель, секунди на відповідь, близько 7 GB пам'яті | Rejected: API Azure OpenAI (6.3, 6.7). |
| Fine-tuned transformer (DeBERTa-v3-base, ModernBERT-base) як основна модель з самого початку | Зазвичай найвища якість для text classification, краще розуміє контекст | Потрібен GPU для training (8 GB VRAM), години training, повільніший inference на CPU, складніше відтворити | Deferred: challenger після `tfidf-logreg` (5.3). |
| Random train/test split | Простіше | Модель бачить майбутні дані; якість завищується | Rejected: time-based split (5.4). |
| Streaming з Kafka і Spark | Відповідає потоку в реальному часі | Дані приходять місячними файлами; два важкі сервіси на ноутбуці | Rejected: місячні batches з Airflow. |
| Feature store (Feast) з company-level features | Могли б додати інформацію про компанію | Більше компонентів, point-in-time join, додатковий ризик training-serving skew | Rejected поки що: для початку достатньо тексту. |

### 7.2 Experiment results

З MLflow tracking server, experiment `complaint-router`. Обидва runs: `data_version = 13b5062c6f921975f073ea479134acdb.dir`, `git_commit = 4835b5573fa6489f69af9e940cebcfc842fadab1`, `feature_version = v1`.

Дані: 57 000 рядків у feature table, 1 516 точних дублікатів тексту прибрано до split. Train 2025-01 … 2025-12: 34 688 рядків; validation 2026-01 … 2026-03: 8 903; test 2026-04 … 2026-07: 11 893.

| Run | Run ID | Validation macro-F1 | Test macro-F1 | Test accuracy |
|---|---|---|---|---|
| `keyword-rules` | `5809c28cb7ce46fa940d61f85217a304` | 0.471 | 0.477 | 0.442 |
| `tfidf-logreg` | `392056fd997346efa428f147789b1940` | 0.732 | 0.743 | 0.772 |

`tfidf-logreg`: unigrams і bigrams, `min_df=3`, `max_features=100000`, `C=5.0`, `class_weight="balanced"`, seed 42. Модель обходить rule на 0.266 macro-F1 на test, тобто умова «baseline + 0.15» з розділу 3 виконана. Run `tfidf-logreg` зареєстрований як `complaint-router` v2 з alias `champion`.

Reproduce: `python -m complaint_router.reproduce` дав run `e02deaccb56f44b9899081d8a1e3e0d6` з test macro-F1 0.742464 проти зареєстрованих 0.742464 (tolerance 0.005).

Не виміряно в Lab 2: automation rate (business metric з розділу 3) і p95 latency; обидва потребують `router-api` і threshold, це Lab 4.

Lab 3. Усі чотири runs: `data_version = 13b5062c6f921975f073ea479134acdb.dir`, `git_commit = 67f76e7fc24cdfe465876b17712185da30b3084c`, deployment `gpt-4o-mini`, `temperature=0`.

`llm-zero-shot`, run `d88c899ea3b3403886d61bf5deb168b5`, `prompt_sha256 = fe928d1d0b19…`, 300 випадкових рядків test period: macro-F1 0.647, accuracy 0.627. `champion` на тих самих рядках: macro-F1 0.730. Три прогони того самого коду дали 0.635, 0.657 і 0.647.

Retrieval і `rag`, `prompt_sha256 = 4e8b7fe215f2…`, 30 питань з `eval/questions.jsonl`, corpus 360 документів / 735 chunks, chunk size 800, overlap 100, `all-MiniLM-L6-v2`. Змінюється лише `top_k`:

| `top_k` | Run ID | Hit rate | MRR | Answer accuracy | Tokens in на request | p50, ms | p95, ms |
|---|---|---|---|---|---|---|---|
| 1 | `f3076aaf67374979bd819a6dcaf12952` | 0.533 | 0.533 | 0.833 | 273 | 434 | 893 |
| 3 | `a905ad73915f46458798846a5cf62ba5` | 0.800 | 0.656 | 0.967 | 548 | 392 | 721 |
| 5 | `5ed63bb95756465fb6e1fe37e773626c` | 0.867 | 0.671 | 0.967 | 819 | 428 | 761 |

Обрано `top_k=3`: далі answer accuracy не росте, а prompt довшає. Answer accuracy вища за hit rate, бо chunks у prompt підписані чергами, і сусідні скарги з тієї самої черги теж дають правильну відповідь. Не виміряно: `rag` на рядках test period (лише на evaluation set), інші chunk size та embedding models.

### 7.3 Performance benchmarks

Placeholder, заповнюється в Lab 4.

### 7.4 Milestones

| Lab | What it adds |
|---|---|
| Lab 2 | Raw sample версіонується в DVC, Airflow завантажує кожен місяць у PostgreSQL, quality gate відхиляє поганий batch, а `keyword-rules` і `tfidf-logreg` порівнюються й логуються в MLflow; `tfidf-logreg` зареєстрована як `champion`. |
| Lab 3 | LLM-baseline (`llm-zero-shot`) і retrieval над 360 минулими скаргами в pgvector (`rag`), evaluation set з 30 питань, hit rate, MRR, answer accuracy, вартість і latency в MLflow. |
| Lab 4 | `router-api` працює на Minikube; monitoring з 6.6 працює, і штучний drift викликає alert. |
| Lab 5 | Агент використовує `POST /route` і компонент з Lab 3 як tools. |
