"""Draws the raw sample from the CFPB archive zips: up to ROWS_PER_MONTH narratives per month."""

import argparse
import zipfile
from pathlib import Path

import pandas as pd

from complaint_router.config import DATA_DIR

ROWS_PER_MONTH = 3000
SEED = 42
FIRST_MONTH, LAST_MONTH = "2025-01", "2026-07"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("archive_dir", type=Path, help="folder with CCDB_Export_*.zip")
    args = parser.parse_args()

    out_dir = DATA_DIR / "raw"
    out_dir.mkdir(parents=True, exist_ok=True)
    months: dict[str, list[pd.DataFrame]] = {}
    for zip_path in sorted(args.archive_dir.glob("CCDB_Export_*.zip")):
        with zipfile.ZipFile(zip_path) as zf, zf.open(zf.namelist()[0]) as fh:
            for chunk in pd.read_csv(fh, dtype=str, chunksize=200_000):
                chunk = chunk[chunk["Consumer complaint narrative"].notna()]
                for month, part in chunk.groupby(chunk["Date received"].str[:7]):
                    if FIRST_MONTH <= month <= LAST_MONTH:
                        months.setdefault(month, []).append(part)

    for month in sorted(months):
        df = pd.concat(months[month]).sort_values("Complaint ID", key=lambda s: s.astype(int))
        df = df.drop_duplicates("Consumer complaint narrative")
        df = df.sample(n=min(ROWS_PER_MONTH, len(df)), random_state=SEED)
        df = df.sort_values("Complaint ID", key=lambda s: s.astype(int))
        df.to_csv(out_dir / f"complaints_{month}.csv", index=False, lineterminator="\n")
        print(month, len(df))


if __name__ == "__main__":
    main()
