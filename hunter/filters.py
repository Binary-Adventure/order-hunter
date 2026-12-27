import re

from hunter.models import Order


def _find(words: list[str], text: str) -> str | None:
    for w in words:
        # word start only: "бот" must not hit "работа"; "=" makes it the whole word
        whole = w.startswith("=")
        token = w[1:] if whole else w
        if not token:
            continue
        pattern = r"(?<!\w)" + re.escape(token) + (r"(?!\w)" if whole else "")
        if re.search(pattern, text, re.IGNORECASE):
            return w
    return None


def check(order: Order, cfg: dict) -> tuple[str | None, str | None]:
    """Return (matched include keyword, None) or (None, drop reason)."""
    text = f"{order.title}\n{order.text}"
    if _find(cfg["exclude"], text):
        return None, "exclude"
    min_budget = cfg["min_budget"]
    thresholds = {"RUB": min_budget} if isinstance(min_budget, int) else min_budget  # int is the legacy RUB-only form
    if order.budget is None:
        if cfg["unknown_budget"] == "drop":
            return None, "unknown"
    else:
        # a currency without a threshold is not checked: amounts of different currencies are not comparable
        threshold = thresholds.get(order.currency)
        if threshold is not None and order.budget < threshold:
            return None, "budget"
    keyword = _find(cfg["include"], text)
    return (keyword, None) if keyword else (None, "include")


def match(order: Order, cfg: dict) -> str | None:
    """Return the include keyword that matched, or None if the order is filtered out."""
    return check(order, cfg)[0]
