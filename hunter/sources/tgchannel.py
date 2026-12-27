import html
import logging
import re
from datetime import datetime

import requests

from hunter.models import Order

log = logging.getLogger("hunter")

URL = "https://t.me/s/{channel}"
POST = re.compile(r'data-post="([\w]+/\d+)"(.*?)(?=data-post="|\Z)', re.S)
TEXT = re.compile(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
TIME = re.compile(r'<time datetime="([^"]+)"')
HASHTAGS = re.compile(r"(#\w+\s*)+")
# "20 000₽", "от 15000 руб", "20 тыс. рублей", "$500", "300 eur"; best effort, earliest amount wins.
# Group 1 is the number, group 2 the x1000 multiplier. The lookbehind and lookahead refuse decimals ("1.5k").
_NUM = r"(\d{1,3}(?:[ \u00a0]\d{3})+|\d+)"
_MULT = r"(?:(тыс\.?|[кk](?!\w)))?"


def _suffix(words: str) -> re.Pattern:
    return re.compile(r"(?<![\d.,])" + _NUM + r"\s*" + _MULT + r"\s*(?:" + words + ")", re.I)


def _prefix(symbol: str) -> re.Pattern:
    # no space before the multiplier here: "$500 к вечеру" is not 500 000
    return re.compile(symbol + r"\s*" + _NUM + r"(?!\d|[.,]\d)" + _MULT, re.I)


BUDGETS = [
    ("RUB", _suffix(r"₽|руб|р\b")),
    ("USD", _suffix(r"\$|usd\b|dollars?\b")),
    ("USD", _prefix(r"\$")),
    ("EUR", _suffix(r"€|eur(?:os?)?\b")),
    ("EUR", _prefix(r"€")),
]


def parse_budget(text: str) -> tuple[int, str] | None:
    """(amount, currency) of the earliest amount in the text; no conversion between currencies."""
    found = [(m, cur) for cur, rx in BUDGETS if (m := rx.search(text))]
    if not found:
        return None
    m, cur = min(found, key=lambda f: f[0].start())
    n = int(re.sub(r"\D", "", m.group(1)))
    return (n * 1000 if m.group(2) else n), cur


def _clean(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace("\u200b", "").strip()


def parse(page: str, source: str = "tgchannel") -> list[Order]:
    """Orders of one channel page, newest first (the page lists oldest first)."""
    orders = []
    for ext_id, body in POST.findall(page):
        m = TEXT.search(body)
        text = _clean(m.group(1)) if m else ""
        if not text:
            continue
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        # headers like "#вакансия #работа #удаленка" carry no title: take the first line with real words
        i = next((n for n, ln in enumerate(lines) if not HASHTAGS.fullmatch(ln)), 0)
        title, rest = lines[i], "\n".join(lines[:i] + lines[i + 1 :])
        t = TIME.search(body)
        money = parse_budget(text)
        orders.append(
            Order(
                source=source,
                ext_id=ext_id,
                title=title.strip(),
                text=rest.strip(),
                url=f"https://t.me/{ext_id}",
                budget=money[0] if money else None,
                currency=money[1] if money else "RUB",
                category=None,
                published=datetime.fromisoformat(t.group(1)) if t else None,
            )
        )
    return orders[::-1]


def fetch_channel(channel: str, source: str = "tgchannel") -> list[Order]:
    r = requests.get(URL.format(channel=channel), headers={"User-Agent": "order-hunter/0.1"}, timeout=15)
    r.raise_for_status()
    return parse(r.text, source)


def fetch_parts(cfg: dict, source: str = "tgchannel") -> dict[str, list[Order]]:
    """One page per channel; a failing channel is empty on its own so health is per channel."""
    parts: dict[str, list[Order]] = {}
    for channel in cfg.get("channels", []):
        key = f"{source}:{channel}"
        try:
            parts[key] = fetch_channel(channel, source)
        except Exception:
            log.exception("%s failed, skipped", key)
            parts[key] = []
    return parts


def fetch(cfg: dict, source: str = "tgchannel") -> list[Order]:
    return [o for orders in fetch_parts(cfg, source).values() for o in orders]
