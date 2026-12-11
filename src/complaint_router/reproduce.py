"""Reproduces a registered model version from its data_version and git_commit tags."""

import argparse
import os
import re
import subprocess
import sys

import mlflow
import yaml
from mlflow import MlflowClient

from complaint_router import config

TOLERANCE = 0.005
METRIC = "test_macro_f1"


def sh(*cmd: str) -> str:
    print("$", " ".join(cmd), flush=True)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run(cmd, cwd=config.ROOT, env=env, text=True, stdout=subprocess.PIPE)
    print(out.stdout, flush=True)
    if out.returncode:
        sys.exit(f"command failed: {' '.join(cmd)}")
    return out.stdout


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", help="model version; default: the champion alias")
    args = parser.parse_args()

    mlflow.set_tracking_uri(config.MLFLOW_TRACKING_URI)
    client = MlflowClient()
    mv = (
        client.get_model_version(config.MODEL_NAME, args.version)
        if args.version
        else client.get_model_version_by_alias(config.MODEL_NAME, "champion")
    )
    run = client.get_run(mv.run_id)
    commit, data_version = mv.tags["git_commit"], mv.tags["data_version"]
    expected = run.data.metrics[METRIC]
    print(f"{config.MODEL_NAME} v{mv.version}: run {mv.run_id}")
    print(f"git_commit {commit}, data_version {data_version}")

    if sh("git", "status", "--porcelain", "--untracked-files=no").strip():
        sys.exit("working tree has uncommitted changes; commit or stash them first")
    original = sh("git", "rev-parse", "--abbrev-ref", "HEAD").strip()
    if original == "HEAD":
        original = sh("git", "rev-parse", "HEAD").strip()

    sh("git", "checkout", "--detach", commit)
    try:
        sh("uv", "run", "dvc", "pull", "data/raw.dvc")
        dvc_file = yaml.safe_load((config.DATA_DIR / "raw.dvc").read_text(encoding="utf-8"))
        if dvc_file["outs"][0]["md5"] != data_version:
            sys.exit("data/raw.dvc at this commit does not match the data_version tag")
        p = run.data.params
        sh(
            *("uv", "run", "python", "-m", "complaint_router.pipeline"),
            *("--from-month", p["train_start"], "--to-month", p["test_end"]),
        )
        out = sh("uv", "run", "python", "-m", "complaint_router.train", "--reproduces", mv.run_id)
    finally:
        sh("git", "checkout", original)
        sh("uv", "run", "dvc", "checkout", "data/raw.dvc")

    new_run_id = re.search(r"run_id=(\w+)", out).group(1)
    actual = client.get_run(new_run_id).data.metrics[METRIC]
    diff = abs(actual - expected)
    print(f"{METRIC}: registered {expected:.6f}, reproduced {actual:.6f}, diff {diff:.6f}")
    if diff > TOLERANCE:
        sys.exit(f"FAILED: diff is above the tolerance {TOLERANCE}")
    print(f"OK: within the tolerance {TOLERANCE} (run {new_run_id})")


if __name__ == "__main__":
    main()
