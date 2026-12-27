import pytest

from hunter import config


def write(tmp_path, body: str) -> str:
    p = tmp_path / "hunter.toml"
    p.write_text(body, encoding="utf-8")
    return str(p)


INC = '[filters]\ninclude = ["бот"]\n'


def test_defaults(tmp_path):
    cfg = config.load(write(tmp_path, INC + "[sources.flru]\nenabled = true\n"))
    assert cfg["interval_minutes"] == 10
    assert cfg["db_path"] == "data/hunter.db"
    assert cfg["filters"]["unknown_budget"] == "pass"


def test_empty_include_is_refused(tmp_path):
    with pytest.raises(ValueError, match="include"):
        config.load(write(tmp_path, "[sources.flru]\n"))


def test_bad_unknown_budget(tmp_path):
    with pytest.raises(ValueError, match="unknown_budget"):
        config.load(write(tmp_path, INC.replace("]\n", "]\nunknown_budget = 'maybe'\n", 1)))


def test_interval_floor(tmp_path):
    with pytest.raises(ValueError, match="at least 5"):
        config.load(write(tmp_path, "interval_minutes = 1\n" + INC))


def test_per_source_override_replaces_only_given_keys(tmp_path):
    cfg = config.load(write(tmp_path, INC + '[sources.flru]\nenabled = true\n[sources.flru.filters]\nexclude = ["1с"]\n'))
    f = config.for_source(cfg, "flru")
    assert f["include"] == ["бот"] and f["exclude"] == ["1с"] and f["min_budget"] == 0
    assert config.for_source(cfg, "tgchannel")["exclude"] == []


def test_per_source_unknown_key_rejected(tmp_path):
    with pytest.raises(ValueError, match="unknown keys"):
        config.load(write(tmp_path, INC + "[sources.flru.filters]\nmin_budgett = 5\n"))


def test_min_budget_int_and_table_accepted(tmp_path):
    assert config.load(write(tmp_path, INC + "min_budget = 3000\n"))["filters"]["min_budget"] == 3000
    cfg = config.load(write(tmp_path, INC + "min_budget = {RUB = 3000, USD = 50, EUR = 0}\n"))
    assert cfg["filters"]["min_budget"] == {"RUB": 3000, "USD": 50, "EUR": 0}


@pytest.mark.parametrize(
    "value, match",
    [
        ("-1", r"filters\.min_budget must be"),
        ("'3000'", r"filters\.min_budget must be"),
        ("true", r"filters\.min_budget must be"),
        ("1.5", r"filters\.min_budget must be"),
        ("{GBP = 5}", r"filters\.min_budget: unknown currencies: GBP"),
        ("{USD = -5}", r"filters\.min_budget\.USD"),
        ("{USD = '50'}", r"filters\.min_budget\.USD"),
        ("{USD = true}", r"filters\.min_budget\.USD"),
    ],
)
def test_min_budget_bad_values_rejected(tmp_path, value, match):
    with pytest.raises(ValueError, match=match):
        config.load(write(tmp_path, INC + f"min_budget = {value}\n"))


def test_source_override_min_budget_is_validated_with_its_path(tmp_path):
    body = INC + "min_budget = 100\n[sources.flru.filters]\nmin_budget = {XXX = 1}\n"
    with pytest.raises(ValueError, match=r"sources\.flru\.filters\.min_budget"):
        config.load(write(tmp_path, body))


def test_source_override_replaces_whole_min_budget_table(tmp_path):
    body = INC + "min_budget = {RUB = 3000, USD = 50}\n[sources.flru.filters]\nmin_budget = {EUR = 10}\n"
    cfg = config.load(write(tmp_path, body))
    assert config.for_source(cfg, "flru")["min_budget"] == {"EUR": 10}
    assert config.for_source(cfg, "tgchannel")["min_budget"] == {"RUB": 3000, "USD": 50}


def test_unknown_source(tmp_path):
    with pytest.raises(ValueError, match="nope"):
        config.load(write(tmp_path, INC + "[sources.nope]\nenabled = true\n"))


EN_BLOCK = (
    '[sources.tgchannel_en]\nchannels = ["x"]\n'
    '[sources.tgchannel_en.filters]\ninclude = ["=bot"]\nexclude = ["design"]\n'
    "min_budget = { USD = 50, EUR = 50, RUB = 3000 }\n"
)


def test_tgchannel_en_is_accepted_with_its_own_filters(tmp_path):
    cfg = config.load(write(tmp_path, INC + EN_BLOCK))
    f = config.for_source(cfg, "tgchannel_en")
    assert f["include"] == ["=bot"] and f["exclude"] == ["design"]
    assert f["min_budget"] == {"USD": 50, "EUR": 50, "RUB": 3000}
    assert config.for_source(cfg, "tgchannel")["include"] == ["бот"]


def test_example_config_is_valid():
    sources = config.load("hunter.example.toml")["sources"]
    assert "flru" in sources
    assert sources["tgchannel_en"]["enabled"] is False and sources["tgchannel_en"]["channels"] == []
