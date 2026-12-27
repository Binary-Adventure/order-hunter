from pathlib import Path

import pytest

from hunter import cycle
from hunter.sources.kwork import parse

FIXTURE = Path(__file__).parent / "fixtures" / "kwork.html"


def test_fixture_parses():
    a, b = parse(FIXTURE.read_text(encoding="utf-8"))
    assert (a.ext_id, a.title, a.budget) == ("1001", "Пример: Telegram-бот для заметок", 15000)
    assert a.url == "https://kwork.ru/projects/1001/view" and a.category == "41"
    assert b.budget == 3000 and a.currency == "RUB" and a.published.year == 2026


def test_missing_wants_raises_so_the_empty_warning_has_a_cause():
    with pytest.raises(ValueError, match="markup"):
        parse("<html>captcha</html>")


def test_item_without_name_is_skipped_and_missing_price_is_none():
    page = '"wants":[{"id": 1}, {"id": 2, "name": "Бот"}]'
    orders = parse(page)
    assert [(o.ext_id, o.budget) for o in orders] == [("2", None)]


def test_kwork_is_off_without_explicit_enable(monkeypatch):
    monkeypatch.setitem(cycle.SOURCES, "kwork", lambda cfg: pytest.fail("called"))
    assert cycle.collect({"sources": {"kwork": {}}}) == {}
    assert cycle.collect({"sources": {"kwork": {"enabled": False}}}) == {}


def test_kwork_runs_when_enabled(monkeypatch):
    monkeypatch.setitem(cycle.SOURCES, "kwork", lambda cfg: [])
    assert cycle.collect({"sources": {"kwork": {"enabled": True}}}) == {"kwork": []}
