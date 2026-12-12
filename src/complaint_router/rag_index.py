import psycopg2
from fastembed import TextEmbedding
from psycopg2.extras import execute_values

from complaint_router import config
from complaint_router.llm import CFG, split

R = CFG["retrieval"]


def embed(texts: list[str]) -> list[str]:
    return [str(v.tolist()) for v in TextEmbedding(R["embedding_model"]).embed(texts)]


def chunks(text: str) -> list[str]:
    step = R["chunk_size"] - R["overlap"]
    return [text[i : i + R["chunk_size"]] for i in range(0, max(len(text) - R["overlap"], 1), step)]


def main() -> None:
    docs = split("train").groupby("queue").sample(R["docs_per_queue"], random_state=CFG["seed"])

    rows = [
        (f"{d.complaint_id}-{n}", d.complaint_id, d.queue, chunk)
        for d in docs.itertuples()
        for n, chunk in enumerate(chunks(d.text))
    ]
    vectors = embed([r[3] for r in rows])

    with psycopg2.connect(config.WAREHOUSE_DSN) as conn, conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cur.execute("CREATE SCHEMA IF NOT EXISTS rag")
        cur.execute("DROP TABLE IF EXISTS rag.chunks")
        cur.execute(
            "CREATE TABLE rag.chunks (chunk_id text PRIMARY KEY, complaint_id bigint, "
            "queue text, text text, embedding vector)"
        )
        execute_values(
            cur,
            "INSERT INTO rag.chunks VALUES %s",
            [(*r, v) for r, v in zip(rows, vectors, strict=True)],
        )
    print(f"documents: {len(docs)}, chunks: {len(rows)}")


if __name__ == "__main__":
    main()
