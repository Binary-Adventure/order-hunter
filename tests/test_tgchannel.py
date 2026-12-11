from pathlib import Path

import pytest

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
    assert older.budget_rub == 20000
    assert newer.budget_rub is None  # dollars are not rubles


@pytest.mark.parametrize(
    "text, expected",
    [
        ("20 000₽ в месяц", 20000),
        ("от 15000 руб", 15000),
        ("20 тыс. рублей", 20000),
        ("оплата 5к руб", 5000),
        ("договорная", None),
        ("$550/мес", None),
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


def test_empty_page_gives_no_orders():
    assert parse("<html></html>") == []
