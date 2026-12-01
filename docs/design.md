# Complaint Router: design document

## 1 Overview

Фінансові компанії отримують скарги клієнтів у вигляді вільного тексту і мають передати кожну з них продуктовій команді, яка може її вирішити. Ручний triage повільний, а скарга, відправлена не туди, втрачає дні, поки переходить між командами. Complaint Router читає скаргу і повертає одну з дев'яти продуктових черг (queues) з confidence score; predictions з високим confidence маршрутизуються автоматично, решта йде на manual triage. Модель тренується на архіві наративів CFPB Consumer Complaint Database, проходить retraining на кожному новому місячному batch і моніториться на drift. Мета  щоб більшість скарг потрапляла до правильної команди без ручної роботи.

## 2 Motivation

 У production дані постійно змінюються: назви продуктів змінюються з роками, змінюється і розподіл скарг і модель потребує retraining на нових даних, порівняння з поточною моделлю і monitoring під час роботи. Для цього потрібні pipeline, model registry, сервіс і monitoring, а не ноутбук.

Хто використовує predictions:
- Intake system. У курсі це клієнтський скрипт. Вона викликає `router-api` для кожної нової скарги і ставить тікет у повернуту чергу.
- Triage analysts. Вони обробляють скарги з низьким confidence і виправляють неправильні черги.

Як часто. Assumption: навантаження як у CFPB у 2026 році, близько 600 000 скарг на місяць (497 000–672 000 у січні–серпні 2026, пораховано в архіві). Це близько 20 000 на день, або в середньому 0.23 requests per second.

Що відбувається, коли prediction хибний:
- Неправильна черга з високим confidence: тікет потрапляє не до тієї команди, і його перепризначають вручну. Це найдорожча помилка, тому threshold підібрано так, щоб вона була рідкісною (розділ 3).
- Низький confidence: тікет іде на manual triage. Повільніше, але безпечно.
- Сервіс недоступний: intake system відправляє все на manual triage. Нічого не губиться.

## 3 Success metrics

| Layer | Metric | Target | Type |
|---|---|---|---|
| Business | Automation rate: частка скарг, маршрутизованих автоматично, за умови що серед них не більше 5 % помилок | ≥ 70 % (assumption: реальної служби, на якій можна виміряти, немає) | Optimizing: threshold обирається так, щоб максимізувати її при обмеженні 5 % |
| Model | Macro-F1 за 9 чергами на test period | ≥ baseline + 0.15 (assumption, доки Lab 2 не виміряє baseline) | Satisficing: умова для promotion моделі |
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

Out of scope: routing до issue чи sub-issue; prediction відповіді компанії; інтеграція з реальною тікет-системою; streaming ingestion; мови, крім англійської. LLM-компонент (Lab 3) і агент (Lab 5) додаються у своїх лабах.

---

## 5 Methodology

### 5.1 Problem statement

Framing: multi-class text classification з reject option. Input — текст скарги, output — ймовірність для кожної з 9 черг. Якщо ймовірність top-1 черги вища за threshold, використовується вона; інакше скарга йде на manual triage.

9 черг групують значення поля `Product` у CFPB (mapping буде в `configs/queues.yaml`, Lab 2):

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

### 5.2 Data

Source: архів наративів CFPB Consumer Complaint Database на consumerfinance.gov. У ньому скарги, отримані з 1 грудня 2011 до 14 серпня 2026, у 21 zip-файлі CSV (1.37 GB у zip, 9.3 GB розпакованими, 17.5 млн рядків). 3 851 415 рядків мають наратив; решта відкидається. CFPB припинив публікувати наративи 14 серпня 2026, тож архів більше не зростатиме. Це публічні дані уряду США.

Використані поля: `Date received`, `Product` (label), `Consumer complaint narrative` (текст), `Complaint ID`. Не використовуються: `ZIP code` (privacy) і поля, невідомі в момент надходження скарги, наприклад `Issue`, `Company response to consumer` і `Timely response?` (data leakage).

Arrival pattern. Архів відтворюється помісячно (replay): ingestion pipeline використовує змодельовану дату й завантажує календарний місяць, що щойно закінчився.

Labels and delay. Label — продукт, під яким подали скаргу. У реальному процесі правильна черга стає відомою лише після того, як команда обробила тікет. Assumption: label delay 15 днів після скарги, це вікно відповіді компанії в CFPB. Airflow task `label-feeder` видає кожен label через 15 днів після дати скарги.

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
| History for a held-out period | Близько 11 років наративів. Train: 2023-01 до 2025-12 (2 523 845 наративів). Validation: 2026-01 до 2026-03 (55 991). Test: 2026-04 до 2026-07 (65 402). |
| Labels with a known delay | Label — продукт. Assumption: приходить через 15 днів після скарги. |
| Text surface or corpus | Задача — text classification наративу. Для Lab 3 corpus — статті CFPB «Ask CFPB» і регуляції, що стоять за кожною чергою, з eCFR (Regulations V, F, E, Z, X, DD); усе це публічні тексти. |

### 5.3 Techniques

Baseline: `keyword-rules`. 10–20 keywords на чергу («credit report», «collector», «escrow», ...); перемагає черга з найбільшою кількістю збігів, а якщо збігів немає, береться найчастіша черга. Training не потрібен, і модель має обійти baseline щонайменше на 0.15 macro-F1.

Candidate: `tfidf-logreg`. TF-IDF на unigrams і bigrams, далі logistic regression з `class_weight="balanced"` (class imbalance). Training на CPU займає хвилини, inference — мілісекунди, і модель дає probabilities для threshold.

Features:

| Feature | Training source | Serving source |
|---|---|---|
| `narrative_tfidf` | Наратив з архіву, після того як `clean_month` прибрав персональні дані | Наратив із request, очищений тією самою функцією всередині `router-api` |

Усі features беруться з тексту, а TF-IDF vectorizer зберігається разом з моделлю, тож training і serving використовують одне й те саме перетворення. Raw text приходить з різних місць (файл архіву проти API request); саме тут може виникнути training-serving skew.

Challengers. Наступні моделі пробуються лише як `challenger` через той самий процес порівняння (5.4); архітектура системи при цьому не змінюється, змінюється тільки модель усередині `router-api`.

| Challenger | Що змінюється | Що потрібно | Коли пробувати |
|---|---|---|---|
| TF-IDF з word і char n-grams + calibrated linear SVM | Char n-grams краще працюють з опечатками й формами слів | CPU, хвилини | Перший, майже без додаткової ціни |
| Sentence embeddings (наприклад, MiniLM або BGE) + logistic regression | Готова мовна модель дає embedding тексту і краще розуміє синоніми й перефразування | CPU для inference, embedding model не тренується | Якщо TF-IDF-моделі не досягають цілі macro-F1 |
| Fine-tuned transformer: DeBERTa-v3-base або ModernBERT-base | Модель донавчається на скаргах; ModernBERT читає до 8 000 tokens, тож довгі narratives майже не треба обрізати | GPU з 8 GB VRAM для training (assumption: ноутбук з 8 GB GPU, на поточному GTX 1650 Ti з 4 GB вміщуються лише малі моделі на зразок DistilBERT); ONNX або quantization для serving на CPU | Якщо embeddings не досягають цілі; лише після виміру p95 latency на CPU |

Обмеження для всіх challengers: p95 ≤ 300 ms на CPU, training на 300 000 рядків, а не на всіх 2.5 млн. Fine-tuned transformer тренуватиметься години, а не хвилини, тож для нього вимога «training ≤ 15 хв» у розділі 4 переглядається. Виграш обмежений шумом у labels: продукт обирає сам споживач.

### 5.4 Experimentation and validation

Time-based split, а не random split. Скарги надходять у часі, і їхні формулювання змінюються; random split дав би моделі побачити майбутні дані. Train 2023-01 до 2025-12, validation 2026-01 до 2026-03, test 2026-04 до 2026-07. 41 % наративів з 2023 року — точні дублікати іншого наративу (1 093 632 з 2 645 239), тому дублікати видаляються до split; інакше той самий текст міг би опинитися і в train, і в test.

Class distribution між train і test різний: кредитна звітність — 75 % train і лише близько 4 % validation і test. Тому threshold обирається на validation period, а головна метрика — macro-F1, яка рахує всі черги однаково.

Offline metric: macro-F1 за 9 чергами; також automation rate при ≤ 5 % помилок на test period.

Model comparison: кожен retraining реєструє `challenger`. Його оцінюють разом з поточним `champion` на останньому місяці з labels. Challenger можна промотувати, якщо його macro-F1 нижчий за champion не більше ніж на 0.005, а automation rate не нижчий.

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
- Version point: після ingestion. Кожен raw місячний файл версіонується в DVC.
- Quality gate: після preprocessing. Перевіряє колонки, що кожен продукт має mapping на чергу, що кількість рядків у межах ±50 % від попереднього місяця і що місяць новіший за останній завантажений. Якщо перевірка не пройшла, pipeline зупиняється і дані не потрапляють у training.
- Training path і serving path: feature store немає, тому шляхи розходяться після quality gate. Training читає clean data з MinIO; `router-api` отримує текст у request і очищає його тією самою функцією.

#### Deployment, first draft

![Deployment, first draft](diagrams/3-deployment.png)

### 6.2 Infra

| Component | Local | AWS | GCP | Azure |
|---|---|---|---|---|
| `MinIO`: object storage, buckets `raw`, `clean`, `dvc` (DVC remote), `mlflow` (artifacts) | `pgsty/silo:RELEASE.2026-09-16T00-00-00Z` | Amazon S3 | Cloud Storage | Blob Storage |
| `DVC`: data versioning | DVC 3.67.1 з dvc-s3 3.3.0, remote на MinIO | S3 remote | GCS remote | Azure Blob remote |
| `PostgreSQL`: databases `airflow` і `mlflow` (metadata), `router` (таблиці `prediction_log` і `labels`) | PostgreSQL 16 | Amazon RDS | Cloud SQL | Azure Database for PostgreSQL |
| `Airflow`: DAG `monthly_pipeline` (`ingest_month` → `clean_month` → `quality_gate` → `train`) і щоденна задача `label-feeder` | Apache Airflow 3.3.1, LocalExecutor | Amazon MWAA | Cloud Composer | Azure Data Factory |
| `MLflow`: experiment tracking і model registry; registered model `complaint-router`, aliases `challenger` і `champion` | MLflow 3.16.1 | SageMaker with MLflow | Vertex AI Experiments and Model Registry | Azure ML with MLflow |
| `router-api`: FastAPI service з моделлю `champion`; `/route`, `/feedback`, `/health`, `/metrics` | Docker container, на Minikube з Lab 4 | Amazon EKS | GKE | AKS |
| Container registry для image `router-api:<git sha>` | Вбудований registry Minikube | Amazon ECR | Artifact Registry | Azure Container Registry |
| Kubernetes cluster (Lab 4) | Minikube 1.33.1, Kubernetes 1.30.0, 4 GB | Amazon EKS | GKE | AKS |
| `Evidently`: drift reports | Evidently | SageMaker Model Monitor | Vertex AI Model Monitoring | Azure ML model monitoring |
| `Prometheus` і `Grafana`: service metrics, dashboards, alerts | Prometheus, Grafana | Amazon CloudWatch | Cloud Monitoring | Azure Monitor |

Не використовується: feature store (Feast), бо всі features беруться з тексту скарги. Vector store і LLM service додаються в Lab 3.

Що де зберігається:

| Storage | Що | Хто пише | Хто читає |
|---|---|---|---|
| MinIO `raw` | Місячні CSV з архіву CFPB без змін | `ingest_month` | `clean_month` |
| MinIO `clean` | Parquet після `clean_month` і quality gate | `clean_month` | `train` |
| MinIO `dvc` | DVC remote: версії raw-даних | `ingest_month` (`dvc push`) | `dvc pull` |
| MinIO `mlflow` | Artifacts версії моделі: pipeline (TF-IDF vectorizer + logistic regression), threshold, evaluation report | MLflow (з `train`) | `router-api` |
| PostgreSQL `airflow` | Metadata Airflow: DAG runs, task instances | Airflow | Airflow UI |
| PostgreSQL `mlflow` | Runs, params, metrics, model versions, aliases, tags | MLflow | MLflow UI, `router-api` |
| PostgreSQL `router.prediction_log` | `request_id`, `created_at`, `complaint_id`, `model_version`, `queue`, `confidence`, `route`, `latency_ms`, `text_hash`, `text_len` (без тексту наративу) | `router-api` | Evidently, Grafana |
| PostgreSQL `router.labels` | `complaint_id`, `true_queue`, `source` (`label-feeder` \| `analyst`), `received_at` | `label-feeder`, `POST /feedback` | Evidently (macro-F1), `train` |

Model lineage. `ingest_month` робить `dvc add` і отримує `data_version` (хеш raw-даних). `train` записує в MLflow для кожної версії `complaint-router` tags `data_version`, `git_commit`, `train_period`, `threshold` і `macro_f1`. Разом з `uv.lock` цього достатньо, щоб перебудувати будь-яку модель (Reproducibility, розділ 4).

### 6.3 Performance

Тільки online inference. Intake system черга потрібна в момент надходження скарги, тому `router-api` обробляє одну скаргу на request. Batch inference не потрібен, бо жодному consumer не потрібні predictions одразу за цілий місяць.

| Path | Budget |
|---|---|
| `POST /route` | p95 ≤ 300 ms. Inference TF-IDF з logistic regression займає кілька мілісекунд на CPU (assumption, виміряємо в Lab 4). |
| Throughput | 10 requests per second з однією replica. |
| Retraining | ≤ 15 хв на CPU, не більше 300 000 training rows (sample з 2.5 млн). |

### 6.4 Security

- Secrets (паролі MinIO і PostgreSQL, API key, токен бота для alerts) лежать у локальному файлі `.env`, який git ігнорує; `.env.example` містить назви без значень. У Lab 4 вони стануть Kubernetes Secrets.
- `POST /route` і `POST /feedback` вимагають API key. UI Airflow, MLflow і Grafana доступні лише на localhost.

### 6.5 Data privacy

- CFPB публікував наративи лише за згодою споживача й замінював імена та номери рахунків на `XXXX`. У даних усе ще є ZIP codes і можуть бути персональні деталі, які CFPB пропустив.
- `ZIP code` відкидається, e-mail і телефони видаляються з тексту, а prediction log не зберігає текст наративу.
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

### 6.8 Integration points

| Party | Direction | Contract |
|---|---|---|
| CFPB archive (data owner: Consumer Financial Protection Bureau) | in | Zip-файли CSV на consumerfinance.gov, без SLA, нових даних після 2026-08-14 немає. Файли завантажуються один раз і зберігаються в MinIO і DVC. Schema change ловить quality gate. |
| `label-feeder` (label source) | in | Видає `{complaint_id, true_queue}` через 15 днів після дати скарги. |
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
| LLM zero-shot classification за описами черг | Training не потрібен, розуміє нові формулювання | Секунди на request, плата за кожен виклик, результати не reproducible | Rejected: не вкладається в latency budget 300 ms. |
| Fine-tuned transformer (DeBERTa-v3-base, ModernBERT-base) як основна модель з самого початку | Зазвичай найвища якість для text classification, краще розуміє контекст | Потрібен GPU для training (8 GB VRAM), години training, повільніший inference на CPU, складніше відтворити | Deferred: challenger після `tfidf-logreg` (5.3). |
| Random train/test split | Простіше | Модель бачить майбутні дані; якість завищується | Rejected: time-based split (5.4). |
| Streaming з Kafka і Spark | Відповідає потоку в реальному часі | Дані приходять місячними файлами; два важкі сервіси на ноутбуці | Rejected: місячні batches з Airflow. |
| Feature store (Feast) з company-level features | Могли б додати інформацію про компанію | Більше компонентів, point-in-time join, додатковий ризик training-serving skew | Rejected поки що: для початку достатньо тексту. |

### 7.2 Experiment results

Placeholder, заповнюється в Lab 2.

### 7.3 Performance benchmarks

Placeholder, заповнюється в Lab 4.

### 7.4 Milestones

| Lab | What it adds |
|---|---|
| Lab 2 | Airflow завантажує кожен місяць у MinIO з DVC versions, quality gate відхиляє поганий batch, а `keyword-rules` і `tfidf-logreg` тренуються й реєструються в MLflow. |
| Lab 3 | LLM-компонент, який знаходить потрібну статтю CFPB або регуляцію для скарги й пише коротку нотатку, з evaluation set. |
| Lab 4 | `router-api` працює на Minikube; monitoring з 6.6 працює, і штучний drift викликає alert. |
| Lab 5 | Агент використовує `POST /route` і компонент з Lab 3 як tools. |
