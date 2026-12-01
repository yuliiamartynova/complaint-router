# Complaint Router

Фінансові компанії отримують скарги клієнтів у вигляді вільного тексту і мають передати кожну з них продуктовій команді, яка може її вирішити. Ручний triage повільний, а скарга, відправлена не туди, втрачає дні. Complaint Router читає скаргу і повертає одну з дев'яти продуктових черг (queues) з confidence score; predictions з високим confidence маршрутизуються автоматично, решта йде на manual triage. Модель тренується на архіві наративів CFPB Consumer Complaint Database (грудень 2011 – серпень 2026), який відтворюється помісячно (replay), щоб імітувати надходження нових даних. Кожен новий місяць версіонується, проходить quality gate і використовується для retraining candidate model, яку порівнюють з поточною моделлю перед promotion людиною, а drift моніториться, щоб проблеми з якістю помічати вчасно.

Design document: [docs/design.md](docs/design.md).

## Quick start

Потрібно: Python 3.12+, [uv](https://docs.astral.sh/uv/), make.

```bash
make setup
make lint
```

`make setup` створює `.venv` з `uv.lock`; `make lint` запускає `ruff check .`. Щоб та сама перевірка запускалася перед кожним commit: `uv run pre-commit install`.

## Maturity scorecard

| Property | Evidence a reviewer checks | Added in |
|---|---|---|
| Repository reproducible from a clean clone | CI зелений; `make setup` і `make lint` працюють на clean clone | Lab 1 |
| Design document exists and is current | [docs/design.md](docs/design.md) відповідає template, кожен розділ заповнений або позначений як assumption | Lab 1 |

## Repository layout

```
.github/workflows/lint.yml   CI: make setup і make lint на кожен push
.pre-commit-config.yaml      ruff check перед commit
docs/design.md               design document з діаграмами
docs/diagrams/               діаграми в draw.io
src/complaint_router/        package, код з'явиться в Lab 2
Makefile                     setup, lint
pyproject.toml               project і dev tools
uv.lock                      locked environment
```

## Data

Архів наративів CFPB Consumer Complaint Database, публічні дані уряду США:
https://www.consumerfinance.gov/foia-requests/foia-electronic-reading-room/cfpb-consumer-complaint-database-narratives-archive/

Дані не зберігаються в git. Команду `dvc pull` буде додано в Lab 2.
