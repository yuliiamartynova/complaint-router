from collections import Counter

from complaint_router.config import load_yaml


class KeywordRules:
    def __init__(self) -> None:
        self.keywords: dict[str, list[str]] = load_yaml("configs/keywords.yaml")
        self.default = next(iter(self.keywords))

    def fit(self, labels) -> "KeywordRules":
        self.default = Counter(labels).most_common(1)[0][0]
        return self

    def predict_one(self, text: str) -> str:
        scores = {q: sum(text.count(k) for k in kws) for q, kws in self.keywords.items()}
        best = max(scores, key=scores.get)
        return best if scores[best] > 0 else self.default

    def predict(self, texts) -> list[str]:
        return [self.predict_one(t) for t in texts]
