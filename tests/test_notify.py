import pytest
import requests

from hunter.models import Order
from hunter.notify import budget_text, format_order, make_sender


def order(**kw):
    base = {
        "source": "flru", "ext_id": "1", "title": "Бот", "text": "", "url": "https://x/1",
    }
    return Order(**{**base, **kw})


def test_html_in_user_text_is_escaped():
    out = format_order(order(title="<b>Бот</b> & Co", text="<script>x</script>"))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<b>&lt;b&gt;Бот&lt;/b&gt; &amp; Co</b>" in out


def test_long_text_is_cut_to_300():
    out = format_order(order(text="а" * 1000))
    assert "а" * 300 + "…" in out and "а" * 301 not in out


def test_budget_shown_or_marked_unknown():
    assert "12 000 ₽" in format_order(order(budget=12000))
    assert "бюджет не указан" in format_order(order())


@pytest.mark.parametrize(
    "kw, expected",
    [
        ({"budget": 1200}, "1 200 ₽"),
        ({"budget": 500, "currency": "USD"}, "$500"),
        ({"budget": 12000, "currency": "USD"}, "$12 000"),
        ({"budget": 300, "currency": "EUR"}, "€300"),
        ({"budget": 12000, "currency": "EUR"}, "€12 000"),
        ({"budget": 12000, "currency": "GBP"}, "12000 GBP"),
        ({"budget": None, "currency": "USD"}, "бюджет не указан"),
    ],
)
def test_budget_text_by_currency(kw, expected):
    assert budget_text(order(**kw)) == expected


class Resp:
    def __init__(self, ok, status=200, text=""):
        self.ok, self.status_code, self.text = ok, status, text


def test_send_posts_to_bot_api():
    calls = []
    send = make_sender("TOK", "42", post=lambda url, **kw: calls.append((url, kw)) or Resp(True))
    send("hi")
    url, kw = calls[0]
    assert url.endswith("/botTOK/sendMessage")
    assert kw["json"]["chat_id"] == "42" and kw["json"]["parse_mode"] == "HTML"


def test_http_error_raises():
    send = make_sender("TOK", "42", post=lambda *a, **kw: Resp(False, 403, "blocked"))
    with pytest.raises(RuntimeError, match="403"):
        send("hi")


def test_network_error_does_not_leak_token():
    def post(*a, **kw):
        raise requests.ConnectionError("https://api.telegram.org/botSECRET/sendMessage failed")

    with pytest.raises(RuntimeError) as e:
        make_sender("SECRET", "42", post=post)("hi")
    assert "SECRET" not in str(e.value) and e.value.__cause__ is None
