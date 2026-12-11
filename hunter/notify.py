import html

import requests

from hunter.models import Order

API = "https://api.telegram.org/bot{token}/sendMessage"


def budget_text(o: Order) -> str:
    if o.budget_rub is None:
        return "бюджет не указан"
    return f"{o.budget_rub:,}".replace(",", " ") + " ₽"


def format_order(o: Order, limit: int = 300) -> str:
    text = o.text if len(o.text) <= limit else o.text[:limit].rstrip() + "…"
    parts = [f"<b>{html.escape(o.title)}</b>", f"{budget_text(o)} · {html.escape(o.source)}"]
    if text:
        parts.append(html.escape(text))
    parts.append(html.escape(o.url))
    return "\n".join(parts)


def make_sender(token: str, chat_id: str, post=requests.post):
    def send(text: str) -> None:
        try:
            r = post(
                API.format(token=token),
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=15,
            )
        except requests.RequestException as e:
            # requests puts the URL, and so the token, into its messages: do not chain it
            raise RuntimeError(f"telegram request failed: {type(e).__name__}") from None
        if not r.ok:
            raise RuntimeError(f"telegram answered {r.status_code}: {r.text[:200]}")

    return send
