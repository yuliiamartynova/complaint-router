"""Writes a broken copy of one month to data/bad/ to test the quality gate."""

import argparse

import pandas as pd

from complaint_router.config import DATA_DIR


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("month", help="YYYY-MM")
    args = parser.parse_args()

    name = f"complaints_{args.month}.csv"
    df = pd.read_csv(DATA_DIR / "raw" / name, dtype=str)
    broken = df.sample(frac=0.3, random_state=42).index
    df.loc[broken, "Product"] = "Crypto wallet"
    (DATA_DIR / "bad").mkdir(exist_ok=True)
    df.to_csv(DATA_DIR / "bad" / name, index=False, lineterminator="\n")
    print(f"data/bad/{name}: {len(broken)} of {len(df)} rows got an unknown product")


if __name__ == "__main__":
    main()
