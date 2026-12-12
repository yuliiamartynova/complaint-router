import hashlib
import time

import numpy as np
from openai import AzureOpenAI

from complaint_router import config
from complaint_router.train import data_version, git, load_features

CFG = config.load_yaml("configs/llm.yaml")
QUEUES = list(config.load_yaml("configs/queues.yaml"))


def split(name: str):
    params = config.load_yaml("params.yaml")
    df = load_features(params["feature_version"])
    df = df.sort_values(["event_date", "complaint_id"]).drop_duplicates("text")
    lo, hi = params["split"][name]
    return df[df["month"].between(lo, hi)]


def prompt(name: str) -> tuple[str, str]:
    text = (config.ROOT / "prompts" / name).read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode()).hexdigest()


def lineage(prompt_sha: str) -> dict:
    return {
        "data_version": data_version(),
        "git_commit": git("rev-parse", "HEAD"),
        "prompt_sha256": prompt_sha,
    }


class LLM:
    def __init__(self) -> None:
        self.cfg = CFG["llm"]
        self.client = AzureOpenAI(api_version=self.cfg["api_version"])
        self.calls = []

    def queue(self, content: str) -> str:
        start = time.perf_counter()
        response = self.client.chat.completions.create(
            model=self.cfg["deployment"],
            messages=[{"role": "user", "content": content}],
            temperature=self.cfg["temperature"],
            max_tokens=self.cfg["max_tokens"],
        )
        usage = response.usage
        self.calls.append(
            (time.perf_counter() - start, usage.prompt_tokens, usage.completion_tokens)
        )
        answer = (response.choices[0].message.content or "").upper()
        return next((q for q in QUEUES if q in answer), "UNKNOWN")

    def usage(self) -> dict:
        seconds, tokens_in, tokens_out = (np.array(x) for x in zip(*self.calls, strict=True))
        cost = (
            tokens_in.sum() * self.cfg["usd_per_1m_input"]
            + tokens_out.sum() * self.cfg["usd_per_1m_output"]
        ) / 1e6
        return {
            "calls": len(self.calls),
            "tokens_in": int(tokens_in.sum()),
            "tokens_out": int(tokens_out.sum()),
            "cost_usd": cost,
            "cost_usd_per_call": cost / len(self.calls),
            "latency_p50_ms": float(np.percentile(seconds, 50) * 1000),
            "latency_p95_ms": float(np.percentile(seconds, 95) * 1000),
        }
