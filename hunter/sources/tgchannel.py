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
# "20 000₽", "от 15000 руб", "20 тыс. рублей"; best effort, first amount in the post wins
BUDGET = re.compile(r"(\d[\d\s\u00a0]*?)\s*(тыс\.?|к|k)?\s*(?:₽|руб|р\b)", re.I)


def parse_budget(text: str) -> int | None:
    m = BUDGET.search(text)
    if not m:
        return None
    n = int(re.sub(r"\D", "", m.group(1)))
    return n * 1000 if m.group(2) else n


def _clean(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace("\u200b", "").strip()


def parse(page: str) -> list[Order]:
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
        orders.append(
            Order(
                source="tgchannel",
                ext_id=ext_id,
                title=title.strip(),
                text=rest.strip(),
                url=f"https://t.me/{ext_id}",
                budget_rub=parse_budget(text),
                category=None,
                published=datetime.fromisoformat(t.group(1)) if t else None,
            )
        )
    return orders[::-1]


def fetch(cfg: dict) -> list[Order]:
    orders = []
    for channel in cfg.get("channels", []):
        try:
            r = requests.get(URL.format(channel=channel), headers={"User-Agent": "order-hunter/0.1"}, timeout=15)
            r.raise_for_status()
            orders += parse(r.text)
        except Exception:
            log.exception("channel %s failed, skipped", channel)
    return orders
