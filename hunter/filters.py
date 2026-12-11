import re

from hunter.models import Order


def _find(words: list[str], text: str) -> str | None:
    for w in words:
        # word start only: "бот" must not hit "работа"; \w is Unicode-aware in str patterns
        if re.search(r"(?<!\w)" + re.escape(w), text, re.IGNORECASE):
            return w
    return None


def match(order: Order, cfg: dict) -> str | None:
    """Return the include keyword that matched, or None if the order is filtered out."""
    text = f"{order.title}\n{order.text}"
    if _find(cfg["exclude"], text):
        return None
    if order.budget_rub is None:
        if cfg["unknown_budget"] == "drop":
            return None
    elif order.budget_rub < cfg["min_budget"]:
        return None
    return _find(cfg["include"], text)
