import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(os.environ.get("ROUTER_HOME", Path(__file__).resolve().parents[2]))
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
STAGING_DIR = DATA_DIR / "staging"
WAREHOUSE_DSN = os.environ.get(
    "WAREHOUSE_DSN",
    f"postgresql://postgres:{os.environ.get('POSTGRES_PASSWORD', '')}@localhost:5432/router",
)
MLFLOW_TRACKING_URI = os.environ.get("MLFLOW_TRACKING_URI", "http://localhost:5000")
MODEL_NAME = "complaint-router"


def load_yaml(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def product_to_queue() -> dict[str, str]:
    queues = load_yaml("configs/queues.yaml")
    return {product: queue for queue, products in queues.items() for product in products}
