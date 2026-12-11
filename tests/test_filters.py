from hunter.filters import match
from hunter.models import Order

CFG = {"include": ["бот", "python"], "exclude": ["1с"], "min_budget": 3000, "unknown_budget": "pass"}


def order(title="Нужен бот", text="", budget=None):
    return Order("flru", "1", title, text, "https://x/1", budget_rub=budget)


def test_include_returns_the_keyword():
    assert match(order("Парсер на Python"), CFG) == "python"


def test_word_start_not_substring():
    assert match(order("Ищу работу", "#работа удалённо"), CFG) is None


def test_word_start_hits_inflected_form():
    assert match(order("Нужны боты для магазина"), CFG) == "бот"


def test_case_insensitive():
    assert match(order("PYTHON разработчик"), CFG) == "python"


def test_exclude_wins_over_include():
    assert match(order("Бот для 1С"), CFG) is None


def test_text_is_searched_too():
    assert match(order("Задача", "нужен telegram бот"), CFG) == "бот"


def test_below_min_budget_dropped():
    assert match(order(budget=2999), CFG) is None
    assert match(order(budget=3000), CFG) == "бот"


def test_unknown_budget_modes():
    assert match(order(budget=None), CFG) == "бот"
    assert match(order(budget=None), {**CFG, "unknown_budget": "drop"}) is None


def test_no_include_word_no_match():
    assert match(order("Логотип"), CFG) is None
