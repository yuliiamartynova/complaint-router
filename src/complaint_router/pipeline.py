import argparse
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values

from complaint_router import config
from complaint_router.cleaning import MIN_NARRATIVE_LEN, build_text, scrub_pii

FEATURE_VERSION = "v1"
REQUIRED_COLUMNS = ["Date received", "Product", "Consumer complaint narrative", "Complaint ID"]
MIN_ROWS = 500
MAX_UNMAPPED_RATE = 0.0
MAX_DROPPED_RATE = 0.05

DDL = """
CREATE SCHEMA IF NOT EXISTS dwh;
CREATE SCHEMA IF NOT EXISTS features;
CREATE TABLE IF NOT EXISTS dwh.complaints (
    complaint_id BIGINT PRIMARY KEY,
    batch_month DATE NOT NULL,
    date_received DATE NOT NULL,
    product TEXT NOT NULL,
    queue TEXT NOT NULL,
    narrative TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS features.complaint_features (
    complaint_id BIGINT NOT NULL,
    feature_version TEXT NOT NULL,
    batch_month DATE NOT NULL,
    event_date DATE NOT NULL,
    text TEXT NOT NULL,
    queue TEXT NOT NULL,
    PRIMARY KEY (complaint_id, feature_version)
);
"""


def _staging(start: date, name: str) -> Path:
    path = config.STAGING_DIR / f"{start:%Y-%m}"
    path.mkdir(parents=True, exist_ok=True)
    return path / name


def extract(start: date, end: date, raw_dir: str = "raw") -> dict:
    source = config.DATA_DIR / raw_dir / f"complaints_{start:%Y-%m}.csv"
    df = pd.read_csv(source, dtype=str)
    if "Date received" in df.columns:
        received = pd.to_datetime(df["Date received"], errors="coerce").dt.date
        df = df[received.isna() | ((received >= start) & (received < end))]
    df.to_csv(_staging(start, "extract.csv"), index=False)
    return {"source": source.name, "rows": len(df)}


def validate(start: date) -> dict:
    df = pd.read_csv(_staging(start, "extract.csv"), dtype=str)
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"schema: missing columns {missing}")
    if df.empty:
        raise ValueError("schema: batch is empty")
    if pd.to_datetime(df["Date received"], errors="coerce").isna().any():
        raise ValueError("schema: unparseable 'Date received'")
    ids = pd.to_numeric(df["Complaint ID"], errors="coerce")
    if ids.isna().any() or ids.duplicated().any():
        raise ValueError("schema: 'Complaint ID' is not a unique integer")
    return {"rows": len(df)}


def transform(start: date) -> dict:
    raw = pd.read_csv(_staging(start, "extract.csv"), dtype=str)
    narrative = raw["Consumer complaint narrative"].fillna("").map(scrub_pii)
    df = pd.DataFrame(
        {
            "complaint_id": raw["Complaint ID"].astype("int64"),
            "date_received": raw["Date received"],
            "product": raw["Product"],
            "queue": raw["Product"].map(config.product_to_queue()),
            "narrative": narrative,
        }
    )
    df = df[df["narrative"].str.len() >= MIN_NARRATIVE_LEN]
    df.to_csv(_staging(start, "clean.csv"), index=False)
    return {"rows_in": len(raw), "rows_out": len(df)}


def quality_check(start: date) -> dict:
    rows_in = len(pd.read_csv(_staging(start, "extract.csv"), dtype=str))
    df = pd.read_csv(_staging(start, "clean.csv"), dtype=str)
    stats = {
        "rows": len(df),
        "unmapped_rate": round(float(df["queue"].isna().mean()), 4) if len(df) else 1.0,
        "dropped_rate": round(1 - len(df) / rows_in, 4),
    }
    failures = []
    if stats["rows"] < MIN_ROWS:
        failures.append(f"row count {stats['rows']} < {MIN_ROWS}")
    if stats["unmapped_rate"] > MAX_UNMAPPED_RATE:
        unknown = sorted(df.loc[df["queue"].isna(), "product"].dropna().unique())
        failures.append(f"unmapped product rate {stats['unmapped_rate']} (products: {unknown})")
    if stats["dropped_rate"] > MAX_DROPPED_RATE:
        failures.append(f"dropped rate {stats['dropped_rate']} > {MAX_DROPPED_RATE}")
    if failures:
        raise ValueError(f"quality gate failed for {start:%Y-%m}: " + "; ".join(failures))
    return stats


def load(start: date) -> dict:
    df = pd.read_csv(_staging(start, "clean.csv"), dtype=str)
    rows = [
        (int(r.complaint_id), start, r.date_received, r.product, r.queue, r.narrative)
        for r in df.itertuples()
    ]
    with psycopg2.connect(config.WAREHOUSE_DSN) as conn, conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("DELETE FROM dwh.complaints WHERE batch_month = %s", (start,))
        execute_values(cur, "INSERT INTO dwh.complaints VALUES %s", rows)
        cur.execute("SELECT count(*) FROM dwh.complaints WHERE batch_month = %s", (start,))
        return {"rows": cur.fetchone()[0]}


def build_features(start: date) -> dict:
    with psycopg2.connect(config.WAREHOUSE_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT complaint_id, date_received, narrative, queue "
            "FROM dwh.complaints WHERE batch_month = %s",
            (start,),
        )
        rows = [
            (complaint_id, FEATURE_VERSION, start, received, build_text(narrative), queue)
            for complaint_id, received, narrative, queue in cur.fetchall()
        ]
        cur.execute(
            "DELETE FROM features.complaint_features "
            "WHERE batch_month = %s AND feature_version = %s",
            (start, FEATURE_VERSION),
        )
        execute_values(cur, "INSERT INTO features.complaint_features VALUES %s", rows)
        return {"rows": len(rows), "feature_version": FEATURE_VERSION}


def run_month(start: date, raw_dir: str = "raw") -> dict:
    end = (pd.Timestamp(start) + pd.offsets.MonthBegin(1)).date()
    extract(start, end, raw_dir)
    validate(start)
    transform(start)
    quality_check(start)
    loaded = load(start)
    build_features(start)
    return loaded


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the pipeline without Airflow")
    parser.add_argument("--from-month", required=True)
    parser.add_argument("--to-month", required=True)
    parser.add_argument("--raw-dir", default="raw")
    args = parser.parse_args()
    for month in pd.period_range(args.from_month, args.to_month, freq="M"):
        start = datetime.strptime(str(month), "%Y-%m").date()
        print(month, run_month(start, args.raw_dir))


if __name__ == "__main__":
    main()
