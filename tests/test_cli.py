import pytest

from hunter import cli, cycle
from hunter.models import Order

ORDER = Order("flru", "1", "Парсер сайта", "", "https://x/1", budget_rub=12000)
OTHER = Order("flru", "2", "Логотип", "", "https://x/2", budget_rub=12000)


def conf(tmp_path, extra: str = "") -> str:
    p = tmp_path / "hunter.toml"
    p.write_text(
        f'db_path = "{(tmp_path / "data" / "h.db").as_posix()}"\n'
        '[filters]\ninclude = ["парс"]\n'
        f"[sources.flru]\n{extra}",
        encoding="utf-8",
    )
    return str(p)


def test_dry_run_prints_matches_with_reason_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(cycle.SOURCES, "flru", lambda cfg: [ORDER, OTHER])
    assert cli.main(["--config", conf(tmp_path), "once", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "12 000 ₽ | Парсер сайта" in out and "совпало: парс" in out
    assert "Логотип" not in out and "1 of 2 orders match" in out
    assert not (tmp_path / "data").exists()


def test_failing_source_does_not_stop_the_run(tmp_path, monkeypatch, capsys):
    def boom(cfg):
        raise RuntimeError("markup changed")

    monkeypatch.setitem(cycle.SOURCES, "flru", boom)
    assert cli.main(["--config", conf(tmp_path), "once", "--dry-run"]) == 0
    assert "0 of 0 orders" in capsys.readouterr().out


def test_disabled_source_is_not_called(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(cycle.SOURCES, "flru", lambda cfg: pytest.fail("called"))
    cli.main(["--config", conf(tmp_path, "enabled = false\n"), "once", "--dry-run"])
    assert "0 of 0 orders" in capsys.readouterr().out


def test_once_sends_matches_and_remembers_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "t")
    monkeypatch.setenv("CHAT_ID", "1")
    sent = []
    monkeypatch.setattr(cli, "make_sender", lambda token, chat: sent.append)
    monkeypatch.setattr(cycle, "SOURCES", {"flru": lambda cfg: feed})
    cfg = conf(tmp_path)
    feed = [OTHER]
    cli.main(["--config", cfg, "once"])  # first run: silent baseline
    feed = [ORDER, OTHER]
    cli.main(["--config", cfg, "once"])
    cli.main(["--config", cfg, "once"])
    assert len(sent) == 1 and "Парсер сайта" in sent[0]


def test_sending_without_credentials_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("CHAT_ID", raising=False)
    with pytest.raises(SystemExit):
        cli.main(["--config", conf(tmp_path), "once"])
    assert not (tmp_path / "data").exists()
