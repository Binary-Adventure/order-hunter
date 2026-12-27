from pathlib import Path

import pytest

from hunter.sources import SOURCES, tgchannel
from hunter.sources.tgchannel import parse, parse_budget

FIXTURE = Path(__file__).parent / "fixtures" / "tgchannel.html"


def test_fixture_posts_newest_first_and_media_only_post_skipped():
    orders = parse(FIXTURE.read_text(encoding="utf-8"))
    assert [o.ext_id for o in orders] == ["example_channel/102", "example_channel/101"]
    assert orders[0].url == "https://t.me/example_channel/102"
    assert orders[0].published.isoformat() == "2026-12-08T13:15:11+00:00"


def test_fixture_title_text_and_tags_stripped():
    o = parse(FIXTURE.read_text(encoding="utf-8"))[1]
    assert o.title == "Пример: помощник по документам"
    assert "<" not in o.text and "Задача:" in o.text and "\u200b" not in o.title


def test_fixture_budget():
    newer, older = parse(FIXTURE.read_text(encoding="utf-8"))
    assert (older.budget, older.currency) == (20000, "RUB")
    assert (newer.budget, newer.currency) == (550, "USD")


def test_page_without_amount_is_unknown_rub():
    o = parse('<div data-post="c/1"><div class="tgme_widget_message_text" dir="auto">Нужен бот</div></div>')[0]
    assert (o.budget, o.currency) == (None, "RUB")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("20 000₽ в месяц", (20000, "RUB")),
        ("от 15000 руб", (15000, "RUB")),
        ("20 тыс. рублей", (20000, "RUB")),
        ("оплата 5к руб", (5000, "RUB")),
        ("договорная", None),
        ("$550/мес", (550, "USD")),
        ("$500", (500, "USD")),
        ("500$", (500, "USD")),
        ("500 usd", (500, "USD")),
        ("500 dollars", (500, "USD")),
        ("$12 000", (12000, "USD")),
        ("5k usd", (5000, "USD")),
        ("€300", (300, "EUR")),
        ("300€", (300, "EUR")),
        ("300 eur", (300, "EUR")),
        ("300 euros", (300, "EUR")),
        ("2 тыс. eur", (2000, "EUR")),
        ("200 ₽ / $500", (200, "RUB")),
        ("$500 or 300 ₽", (500, "USD")),
        ("1.5k usd", None),
    ],
)
def test_budget_forms(text, expected):
    assert parse_budget(text) == expected


def test_hashtag_only_first_line_is_not_the_title():
    page = (
        '<div data-post="c/1"><div class="tgme_widget_message_text" dir="auto">'
        "#вакансия #работа #удаленка<br/><br/><b>Python-разработчик</b><br/>Парсер сайта</div>"
        '<time datetime="2026-12-10T10:00:00+00:00"></time></div>'
    )
    o = parse(page)[0]
    assert o.title == "Python-разработчик"
    assert "#вакансия" in o.text and "Парсер сайта" in o.text


def test_parse_source_sets_order_source():
    page = FIXTURE.read_text(encoding="utf-8")
    assert {o.source for o in parse(page, source="tgchannel_en")} == {"tgchannel_en"}
    assert {o.source for o in parse(page)} == {"tgchannel"}


def test_fetch_parts_keys_use_the_source(monkeypatch):
    monkeypatch.setattr(tgchannel, "fetch_channel", lambda channel, source="tgchannel": [])
    assert tgchannel.fetch_parts({"channels": ["a"]}, source="tgchannel_en") == {"tgchannel_en:a": []}
    assert list(tgchannel.fetch_parts({"channels": ["a"]})) == ["tgchannel:a"]


def test_failing_channel_is_empty_and_the_others_survive(monkeypatch):
    def fake(channel, source="tgchannel"):
        if channel == "bad":
            raise RuntimeError("boom")
        return parse(FIXTURE.read_text(encoding="utf-8"), source)

    monkeypatch.setattr(tgchannel, "fetch_channel", fake)
    parts = tgchannel.fetch_parts({"channels": ["bad", "ok"]}, source="tgchannel_en")
    assert parts["tgchannel_en:bad"] == [] and len(parts["tgchannel_en:ok"]) == 2


def test_registered_en_source_fetches_with_its_own_name(monkeypatch):
    monkeypatch.setattr(
        tgchannel, "fetch_channel", lambda channel, source="tgchannel": parse(FIXTURE.read_text(encoding="utf-8"), source)
    )
    orders = SOURCES["tgchannel_en"]({"channels": ["a"]})
    assert len(orders) == 2 and {o.source for o in orders} == {"tgchannel_en"}


def test_empty_page_gives_no_orders():
    assert parse("<html></html>") == []
