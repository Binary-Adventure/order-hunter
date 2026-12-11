import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests

from hunter.models import Order

URL = "https://www.fl.ru/rss/all.xml"
# Only these two tails are budget/audience markers; "(Embedded, Android)" is part of a real title.
TAIL = re.compile(r"\s*\((Бюджет:[^()]*|для всех)\)\s*$")
RUB = re.compile(r"Бюджет:\s*([\d\s]+?)\s*₽")


def split_title(raw: str) -> tuple[str, int | None]:
    title = html.unescape(raw).strip()
    m = TAIL.search(title)
    if not m:
        return title, None
    budget = RUB.match(m.group(1))
    return title[: m.start()], int(re.sub(r"\D", "", budget.group(1))) if budget else None


def _date(value: str | None):
    try:
        return parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None


def parse(xml: str | bytes) -> list[Order]:
    orders = []
    for item in ET.fromstring(xml).iter("item"):
        guid, link, raw = (item.findtext(tag) for tag in ("guid", "link", "title"))
        if not (guid and link and raw):
            continue
        title, budget = split_title(raw)
        orders.append(
            Order(
                source="flru",
                ext_id=guid.strip(),
                title=title,
                text=(item.findtext("description") or "").strip(),
                url=link.strip(),
                budget_rub=budget,
                category=item.findtext("category"),
                published=_date(item.findtext("pubDate")),
            )
        )
    return orders


def fetch(cfg: dict) -> list[Order]:
    url = URL + (f"?category={cfg['category']}" if cfg.get("category") else "")
    r = requests.get(url, headers={"User-Agent": "order-hunter/0.1"}, timeout=15)
    r.raise_for_status()
    return parse(r.content)
