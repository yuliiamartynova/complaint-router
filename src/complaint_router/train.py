import argparse
import os
import subprocess

import mlflow
import pandas as pd
import psycopg2
import yaml
from mlflow import MlflowClient
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.pipeline import Pipeline

from complaint_router import config
from complaint_router.rules import KeywordRules

os.environ.setdefault("MLFLOW_ENABLE_PROXY_MULTIPART_DOWNLOAD", "false")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=config.ROOT, text=True).strip()


def data_version() -> str:
    dvc_file = yaml.safe_load((config.DATA_DIR / "raw.dvc").read_text(encoding="utf-8"))
    return dvc_file["outs"][0]["md5"]


def load_features(feature_version: str) -> pd.DataFrame:
    with psycopg2.connect(config.WAREHOUSE_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT complaint_id, batch_month, event_date, text, queue "
            "FROM features.complaint_features WHERE feature_version = %s",
            (feature_version,),
        )
        columns = [c.name for c in cur.description]
        df = pd.DataFrame(cur.fetchall(), columns=columns)
    df["month"] = pd.to_datetime(df["batch_month"]).dt.strftime("%Y-%m")
    return df


def scores(y_true, y_pred, prefix: str) -> dict:
    return {
        f"{prefix}_macro_f1": f1_score(y_true, y_pred, average="macro"),
        f"{prefix}_accuracy": accuracy_score(y_true, y_pred),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--register", action="store_true")
    parser.add_argument("--reproduces", help="run id this run reproduces")
    args = parser.parse_args()

    params = config.load_yaml("params.yaml")
    split, model_params = params["split"], params["model"]

    df = load_features(params["feature_version"])
    rows_before = len(df)
    df = df.sort_values(["event_date", "complaint_id"]).drop_duplicates("text")
    parts = {name: df[df["month"].between(lo, hi)] for name, (lo, hi) in split.items()}
    train, val, test = parts["train"], parts["validation"], parts["test"]

    lineage = {
        "data_version": data_version(),
        "git_commit": git("rev-parse", "HEAD"),
        "feature_version": params["feature_version"],
    }
    if args.reproduces:
        lineage["reproduces"] = args.reproduces
    logged = {
        **{f"{k}_start": v[0] for k, v in split.items()},
        **{f"{k}_end": v[1] for k, v in split.items()},
        "rows_train": len(train),
        "rows_validation": len(val),
        "rows_test": len(test),
        "duplicates_removed": rows_before - len(df),
    }

    mlflow.set_tracking_uri(config.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(config.MODEL_NAME)

    with mlflow.start_run(run_name="keyword-rules", tags=lineage):
        rule = KeywordRules().fit(train["queue"])
        mlflow.log_params({**logged, "model_type": "keyword-rules", "default": rule.default})
        rule_metrics = {
            **scores(val["queue"], rule.predict(val["text"]), "val"),
            **scores(test["queue"], rule.predict(test["text"]), "test"),
        }
        mlflow.log_metrics(rule_metrics)

    with mlflow.start_run(run_name="tfidf-logreg", tags=lineage) as run:
        model = Pipeline(
            [
                (
                    "tfidf",
                    TfidfVectorizer(
                        ngram_range=(1, model_params["ngram_max"]),
                        min_df=model_params["min_df"],
                        max_features=model_params["max_features"],
                        sublinear_tf=True,
                    ),
                ),
                (
                    "logreg",
                    LogisticRegression(
                        C=model_params["C"],
                        max_iter=model_params["max_iter"],
                        class_weight="balanced",
                        random_state=model_params["seed"],
                    ),
                ),
            ]
        ).fit(train["text"], train["queue"])

        model_metrics = {
            **scores(val["queue"], model.predict(val["text"]), "val"),
            **scores(test["queue"], model.predict(test["text"]), "test"),
        }
        mlflow.log_params({**logged, **model_params, "model_type": "tfidf-logreg"})
        mlflow.log_metrics(model_metrics)
        info = mlflow.sklearn.log_model(
            model,
            name="model",
            registered_model_name=config.MODEL_NAME if args.register else None,
        )
        if args.register:
            client = MlflowClient()
            version = info.registered_model_version
            for key in ("data_version", "git_commit", "feature_version"):
                client.set_model_version_tag(config.MODEL_NAME, version, key, lineage[key])
            client.set_registered_model_alias(config.MODEL_NAME, "champion", version)
            print(f"registered {config.MODEL_NAME} v{version} as champion")

    print(f"run_id={run.info.run_id}")
    print(f"keyword-rules test macro-F1: {rule_metrics['test_macro_f1']:.4f}")
    print(f"tfidf-logreg  test macro-F1: {model_metrics['test_macro_f1']:.4f}")


if __name__ == "__main__":
    main()
