import json

import mlflow
import psycopg2

from complaint_router import config
from complaint_router.llm import LLM, lineage, prompt
from complaint_router.rag_index import R, embed


def main() -> None:
    lines = (config.ROOT / "eval" / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    questions = [json.loads(line) for line in lines]
    vectors = embed([q["question"] for q in questions])
    template, sha = prompt("rag.txt")

    mlflow.set_tracking_uri(config.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(config.MODEL_NAME)
    conn = psycopg2.connect(config.WAREHOUSE_DSN)
    cur = conn.cursor()

    for k in R["top_k_values"]:
        llm, hits, reciprocal, correct = LLM(), 0, 0.0, 0
        for q, vector in zip(questions, vectors, strict=True):
            cur.execute(
                "SELECT complaint_id, queue, text FROM rag.chunks "
                "ORDER BY embedding <=> %s::vector LIMIT %s",
                (vector, k),
            )
            found = cur.fetchall()
            ids = [row[0] for row in found]
            if q["complaint_id"] in ids:
                hits += 1
                reciprocal += 1 / (ids.index(q["complaint_id"]) + 1)
            context = "\n\n".join(f"[{queue}] {text}" for _, queue, text in found)
            correct += llm.queue(template.format(context=context, text=q["question"])) == q["queue"]

        metrics = {
            "hit_rate": hits / len(questions),
            "mrr": reciprocal / len(questions),
            "answer_accuracy": correct / len(questions),
            **llm.usage(),
        }
        with mlflow.start_run(run_name=f"rag-top{k}", tags=lineage(sha)):
            mlflow.log_params({**llm.cfg, **R, "top_k": k, "model_type": "rag"})
            mlflow.log_metrics(metrics)
        print(k, {name: round(value, 4) for name, value in metrics.items()})


if __name__ == "__main__":
    main()
