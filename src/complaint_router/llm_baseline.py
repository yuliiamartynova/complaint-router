import mlflow

from complaint_router import config
from complaint_router.llm import CFG, LLM, lineage, prompt, split
from complaint_router.train import scores


def main() -> None:
    test = split("test").sample(CFG["baseline"]["sample"], random_state=CFG["seed"])

    template, sha = prompt("classify.txt")
    llm = LLM()
    predicted = [llm.queue(template.format(text=t[: llm.cfg["max_chars"]])) for t in test["text"]]

    mlflow.set_tracking_uri(config.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(config.MODEL_NAME)
    champion = mlflow.sklearn.load_model(f"models:/{config.MODEL_NAME}@champion")
    with mlflow.start_run(run_name="llm-zero-shot", tags=lineage(sha)):
        mlflow.log_params({**llm.cfg, "model_type": "llm-zero-shot", "rows_test": len(test)})
        metrics = {
            **scores(test["queue"], predicted, "test"),
            "champion_same_rows_macro_f1": scores(
                test["queue"], champion.predict(test["text"]), "test"
            )["test_macro_f1"],
            **llm.usage(),
        }
        mlflow.log_metrics(metrics)
    for name, value in metrics.items():
        print(f"{name}: {value:.4f}")


if __name__ == "__main__":
    main()
