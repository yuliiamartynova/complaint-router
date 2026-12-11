import re

EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
MASK = re.compile(r"\b[xX]{2,}(?:[/-][xX]{2,})*\b")
SPACES = re.compile(r"\s+")

MIN_NARRATIVE_LEN = 20


def scrub_pii(text: str) -> str:
    text = EMAIL.sub(" ", text)
    text = PHONE.sub(" ", text)
    return SPACES.sub(" ", text).strip()


def build_text(narrative: str) -> str:
    """Model input. Used by the pipeline and by router-api, so both paths match."""
    text = MASK.sub(" ", scrub_pii(narrative).lower())
    return SPACES.sub(" ", text).strip()
