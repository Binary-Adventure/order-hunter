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


def test_unknown_source(tmp_path):
    with pytest.raises(ValueError, match="nope"):
        config.load(write(tmp_path, INC + "[sources.nope]\nenabled = true\n"))


def test_example_config_is_valid():
    assert "flru" in config.load("hunter.example.toml")["sources"]
