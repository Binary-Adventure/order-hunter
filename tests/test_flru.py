from pathlib import Path

from hunter.sources import flru
from hunter.sources.flru import parse, split_title

FIXTURE = Path(__file__).parent / "fixtures" / "flru.xml"


def feed(*items: str) -> str:
    return "<rss><channel>" + "".join(f"<item>{i}</item>" for i in items) + "</channel></rss>"


def item(title: str, guid: str = "g1", link: str = "https://x/1") -> str:
    return f"<title><![CDATA[{title}]]></title><link>{link}</link><guid>{guid}</guid>"


def test_fixture_parses():
    orders = parse(FIXTURE.read_bytes())
    assert len(orders) == 2
    assert all(o.source == "flru" and o.ext_id.startswith("https://example.com/projects/") for o in orders)
    assert all(o.category and o.published for o in orders)


def test_fixture_budget_and_clean_title():
    no_tail, with_budget = parse(FIXTURE.read_bytes())
    assert no_tail.budget is None
    assert with_budget.budget == 100000 and with_budget.currency == "RUB"
    assert with_budget.title == "Пример: парсер сайта"


def test_budget_with_audience_tail():
    assert split_title("Парсер (Бюджет: 50 000  &#8381;, для всех)") == ("Парсер", 50000)


def test_audience_only_tail_has_no_budget():
    assert split_title("Бот (для всех)") == ("Бот", None)


def test_foreign_currency_is_not_rubles():
    assert split_title("Bot (Бюджет: 100 $)") == ("Bot", None)


def test_paren_inside_real_title_is_kept():
    assert split_title("Прошивка (Embedded, Android, ARM)") == ("Прошивка (Embedded, Android, ARM)", None)


def test_broken_item_is_skipped():
    xml = feed("<title>no link, no guid</title>", item("Ok", guid="g2"))
    assert [o.ext_id for o in parse(xml)] == ["g2"]


def test_bad_date_does_not_break_feed():
    xml = feed(item("Ok") + "<pubDate>not a date</pubDate>")
    assert parse(xml)[0].published is None


def test_category_list_builds_urls_and_fetch_dedupes(monkeypatch):
    assert flru.urls([5, 2]) == [flru.URL + "?category=5", flru.URL + "?category=2"]
    called = []
    xml = FIXTURE.read_bytes()

    class Resp:
        content = xml

        def raise_for_status(self):
            pass

    def get(url, **kw):
        called.append(url)
        return Resp()

    monkeypatch.setattr(flru.requests, "get", get)
    orders = flru.fetch({"category": [5, 2]})
    assert called == [flru.URL + "?category=5", flru.URL + "?category=2"]
    assert len(orders) == 2
