import pytest

from hunter import channels, cli, config

BASE = """# keep this comment
[filters]
include = ["бот"]

[sources.tgchannel]
enabled = true
channels = ["old_chan"]

[sources.tgchannel_en]
enabled = false
channels = []

[sources.kwork]
enabled = false
"""


def make(tmp_path):
    p = tmp_path / "hunter.toml"
    p.write_text(BASE, encoding="utf-8")
    return p


@pytest.mark.parametrize(
    "raw, name",
    [
        ("new_chan", "new_chan"),
        ("@new_chan", "new_chan"),
        ("t.me/new_chan", "new_chan"),
        ("https://t.me/s/new_chan", "new_chan"),
        ("https://t.me/new_chan/123", "new_chan"),
        ("https://telegram.me/new_chan?x=1", "new_chan"),
    ],
)
def test_normalize_links(raw, name):
    assert channels.normalize(raw) == name


@pytest.mark.parametrize("raw", ["https://t.me/+invite", "https://t.me/joinchat/abc", "no spaces", "ab"])
def test_normalize_rejects_bad(raw):
    with pytest.raises(ValueError):
        channels.normalize(raw)


def test_add_keeps_other_sections_and_is_idempotent(tmp_path):
    p = make(tmp_path)
    res = channels.edit(str(p), "tgchannel", add=["https://t.me/new_ch1", "@new_ch2"], remove=[])
    assert res["added"] == ["new_ch1", "new_ch2"] and not res["enabled_changed"]
    cfg = config.load(str(p))
    assert cfg["sources"]["tgchannel"]["channels"] == ["old_chan", "new_ch1", "new_ch2"]
    assert "# keep this comment" in p.read_text(encoding="utf-8")
    assert cfg["filters"]["include"] == ["бот"]
    res2 = channels.edit(str(p), "tgchannel", add=["new_ch1"], remove=[])
    assert res2["added"] == []


def test_add_enables_disabled_source(tmp_path):
    p = make(tmp_path)
    res = channels.edit(str(p), "tgchannel_en", add=["eng_chan"], remove=[])
    assert res["added"] == ["eng_chan"] and res["enabled_changed"]
    cfg = config.load(str(p))
    assert cfg["sources"]["tgchannel_en"]["enabled"] is True
    assert cfg["sources"]["tgchannel_en"]["channels"] == ["eng_chan"]


def test_remove_and_missing(tmp_path):
    p = make(tmp_path)
    res = channels.edit(str(p), "tgchannel", add=[], remove=["@old_chan", "@nope_chan"])
    assert res["removed"] == ["old_chan"] and res["missing"] == ["nope_chan"]
    assert config.load(str(p))["sources"]["tgchannel"]["channels"] == []


def test_cli_channels_add_list_remove(tmp_path, capsys):
    p = make(tmp_path)
    assert cli.main(["--config", str(p), "channels", "add", "https://t.me/new_chan"]) == 0
    assert "added: new_chan" in capsys.readouterr().out
    assert cli.main(["--config", str(p), "channels", "list"]) == 0
    out = capsys.readouterr().out
    assert "tgchannel (on): old_chan, new_chan" in out and "tgchannel_en (off)" in out
    assert cli.main(["--config", str(p), "channels", "remove", "@new_chan"]) == 0
    assert "removed: new_chan" in capsys.readouterr().out
