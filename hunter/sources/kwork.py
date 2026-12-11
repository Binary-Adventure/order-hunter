import json
from datetime import datetime

import requests

from hunter.models import Order

URL = "https://kwork.ru/projects"


def parse(page: str) -> list[Order]:
    i = page.find('"wants":')
    if i < 0:
        raise ValueError("no \"wants\" list in the page, Kwork changed its markup")
    wants, _ = json.JSONDecoder().raw_decode(page, i + len('"wants":'))
    orders = []
    for w in wants:
        if not (w.get("id") and w.get("name")):
            continue
        price = w.get("priceLimit")
        orders.append(
            Order(
                source="kwork",
                ext_id=str(w["id"]),
                title=w["name"].strip(),
                text=(w.get("description") or "").strip(),
                url=f"{URL}/{w['id']}/view",
                budget_rub=int(float(price)) if price else None,
                category=str(w["category_id"]) if w.get("category_id") else None,
                published=datetime.fromisoformat(w["date_create"]) if w.get("date_create") else None,
            )
        )
    return orders


def fetch(cfg: dict) -> list[Order]:
    params = {"c": cfg["category"]} if cfg.get("category") else None
    r = requests.get(URL, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    r.raise_for_status()
    return parse(r.text)
