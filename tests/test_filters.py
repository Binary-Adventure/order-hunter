from hunter.filters import check, match
from hunter.models import Order

CFG = {"include": ["бот", "python"], "exclude": ["1с"], "min_budget": 3000, "unknown_budget": "pass"}


def order(title="Нужен бот", text="", budget=None, currency="RUB"):
    return Order("flru", "1", title, text, "https://x/1", budget=budget, currency=currency)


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


def test_int_min_budget_means_rub_only():
    assert match(order(budget=5, currency="USD"), CFG) == "бот"
    assert check(order(budget=2999), CFG) == (None, "budget")


def test_min_budget_table_per_currency():
    cfg = {**CFG, "min_budget": {"RUB": 3000, "USD": 50}}
    assert check(order(budget=50, currency="USD"), cfg) == ("бот", None)
    assert check(order(budget=49, currency="USD"), cfg) == (None, "budget")
    assert check(order(budget=2999), cfg) == (None, "budget")
    assert check(order(budget=1, currency="EUR"), cfg) == ("бот", None)  # no EUR threshold
    assert check(order(budget=1, currency="GBP"), cfg) == ("бот", None)


def test_unknown_budget_drop_applies_to_any_currency():
    cfg = {**CFG, "min_budget": {"USD": 50}, "unknown_budget": "drop"}
    assert check(order(budget=None, currency="USD"), cfg) == (None, "unknown")


def test_unknown_budget_modes():
    assert match(order(budget=None), CFG) == "бот"
    assert match(order(budget=None), {**CFG, "unknown_budget": "drop"}) is None


def test_no_include_word_no_match():
    assert match(order("Логотип"), CFG) is None


def test_equals_whole_word_marker():
    cfg = {**CFG, "include": ["=вк"], "exclude": []}
    assert match(order("Нужен бот для вк"), cfg) == "=вк"
    assert match(order("Ищу вкусный рецепт"), cfg) is None


def test_equals_bot_matches_the_word_not_bottom():
    cfg = {**CFG, "include": ["=bot"], "exclude": []}
    assert match(order("Need a bot"), cfg) == "=bot"
    assert match(order("Need bot, please"), cfg) == "=bot"
    assert match(order("Bottom layer"), cfg) is None


def test_drop_reasons():
    assert check(order("Бот для 1С"), CFG) == (None, "exclude")
    assert check(order(budget=1000), CFG) == (None, "budget")
    assert check(order(), {**CFG, "unknown_budget": "drop"}) == (None, "unknown")
    assert check(order("Логотип"), CFG) == (None, "include")
    assert check(order("Парсер на Python"), CFG) == ("python", None)
