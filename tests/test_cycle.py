import pytest

from hunter import cycle, store
from hunter.models import Order

FILTERS = {"include": ["бот"], "exclude": [], "min_budget": 0, "unknown_budget": "pass"}


def o(n, title="Нужен бот"):
    return Order("flru", str(n), f"{title} {n}", "", f"https://x/{n}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    feed = {"orders": []}
    monkeypatch.setitem(cycle.SOURCES, "flru", lambda cfg: list(feed["orders"]))
    cfg = {"sources": {"flru": {}}, "filters": FILTERS}
    conn = store.connect(str(tmp_path / "h.db"))
    sent = []
    return cfg, conn, feed, sent, sent.append


def run(env, **kw):
    cfg, conn, _feed, _sent, send = env
    return cycle.run_cycle(cfg, conn, send, env_state(env), sleep=lambda s: None, **kw)


_states = {}


def env_state(env):
    return _states.setdefault(id(env[1]), {})


def test_first_run_is_silent_then_only_new_orders_are_sent(env):
    _, _, feed, sent, _ = env
    feed["orders"] = [o(2), o(1)]
    assert run(env) == 0 and sent == []
    feed["orders"] = [o(3), o(2), o(1)]
    assert run(env) == 1 and "бот 3" in sent[0]
    assert run(env) == 0


def test_backfill_sends_last_n_matches_oldest_first(env):
    _, _, feed, sent, _ = env
    feed["orders"] = [o(3), o(2), o(1)]
    assert run(env, backfill=2) == 2
    assert "бот 2" in sent[0] and "бот 3" in sent[1]
    assert run(env) == 0


def test_failed_send_keeps_order_unseen(env):
    cfg, conn, feed, sent, _ = env
    feed["orders"] = [o(1)]
    run(env)
    feed["orders"] = [o(2), o(1)]

    def boom(text):
        raise RuntimeError("telegram answered 502")

    assert cycle.run_cycle(cfg, conn, boom, {}, sleep=lambda s: None) == 0
    assert not store.is_seen(conn, "flru", "2")
    assert run(env) == 1 and "бот 2" in sent[0]


def test_cap_per_run_leaves_the_rest_for_next_run(env, monkeypatch):
    _, _, feed, sent, _ = env
    monkeypatch.setattr(cycle, "MAX_PER_RUN", 2)
    feed["orders"] = [o(1)]
    run(env)
    feed["orders"] = [o(i) for i in (5, 4, 3, 2, 1)]
    assert run(env) == 2 and "бот 2" in sent[0] and "бот 3" in sent[1]
    assert run(env) == 2 and "бот 4" in sent[2] and "бот 5" in sent[3]
    assert run(env) == 0


def test_non_matching_orders_are_marked_seen_without_sending(env):
    _cfg, conn, feed, _sent, _ = env
    feed["orders"] = [o(1)]
    run(env)
    feed["orders"] = [o(2, "Логотип"), o(1)]
    assert run(env) == 0 and store.is_seen(conn, "flru", "2")


def test_empty_source_warns_once_on_third_run_in_a_row(env, monkeypatch):
    cfg, conn, _feed, sent, send = env
    state = {}
    for _ in range(5):
        cycle.run_cycle(cfg, conn, send, state, sleep=lambda s: None)
    assert len(sent) == 1 and "пусто 3 раза" in sent[0]


def test_warning_is_retried_after_failed_send(env):
    cfg, conn, _feed, _sent, _ = env
    calls = []

    def send(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("timeout")

    state = {}
    for _ in range(5):
        cycle.run_cycle(cfg, conn, send, state, sleep=lambda s: None)
    assert len(calls) == 2 and "пусто 3 раза" in calls[1]


def test_cycle_logs_drop_reasons(env, caplog):
    import logging
    cfg, _, feed, _, _ = env
    cfg["filters"] = {**FILTERS, "exclude": ["1с"], "min_budget": 3000}
    feed["orders"] = [
        Order("flru", "1", "Бот для 1с", "", "https://x/1"),
        Order("flru", "2", "Бот дешевый", "", "https://x/2", budget=1000),
        Order("flru", "3", "Логотип", "", "https://x/3"),
        Order("flru", "4", "Нужен бот", "", "https://x/4"),
    ]
    caplog.set_level(logging.INFO, logger="hunter")
    assert run(env, backfill=1) == 1
    line = next((r.message for r in caplog.records if "flru: fetched" in r.message), "")
    assert "new 4, hits 1, sent 1" in line
    assert "dropped exclude=1 budget=1 unknown=0 include=1" in line


def test_tgchannel_health_is_per_channel(tmp_path, monkeypatch):
    cfg = {"sources": {"tgchannel": {"channels": ["a", "b"]}}, "filters": FILTERS}
    conn = store.connect(str(tmp_path / "h.db"))
    monkeypatch.setattr(
        cycle.tgchannel, "fetch_parts",
        lambda scfg, source="tgchannel": {
            "tgchannel:a": [Order("tgchannel", "1", "Нужен бот", "", "https://x/1")],
            "tgchannel:b": [],
        },
    )
    state, sent = {}, []
    for _ in range(3):
        cycle.run_cycle(cfg, conn, sent.append, state, sleep=lambda s: None)
    assert state["tgchannel:a"] == 0 and state["tgchannel:b"] == 3
    assert len(sent) == 1 and "tgchannel:b" in sent[0]


def test_tgchannel_first_run_is_per_channel(tmp_path, monkeypatch):
    cfg = {"sources": {"tgchannel": {"channels": ["a", "b_c"]}}, "filters": FILTERS}
    conn = store.connect(str(tmp_path / "h.db"))
    store.mark_seen(conn, "tgchannel", "a/1")

    def tg(ext_id, title):
        return Order("tgchannel", ext_id, f"Нужен бот {title}", "", f"https://t.me/{ext_id}")

    feed = {
        "tgchannel:a": [tg("a/2", "a2"), tg("a/1", "a1")],
        "tgchannel:b_c": [tg(f"b_c/{i}", f"bc{i}") for i in (5, 4, 3, 2, 1)],
    }
    monkeypatch.setattr(cycle.tgchannel, "fetch_parts", lambda scfg, source="tgchannel": feed)
    sent, state = [], {}
    assert cycle.run_cycle(cfg, conn, sent.append, state, backfill=0, sleep=lambda s: None) == 1
    assert "a2" in sent[0]
    assert all(store.is_seen(conn, "tgchannel", f"b_c/{i}") for i in range(1, 6))

    feed["tgchannel:b_c"] = [tg("b_c/6", "bc6")] + feed["tgchannel:b_c"]
    assert cycle.run_cycle(cfg, conn, sent.append, state, backfill=0, sleep=lambda s: None) == 1
    assert "bc6" in sent[1]


def _fake_channel(monkeypatch):
    monkeypatch.setattr(
        cycle.tgchannel, "fetch_channel",
        lambda channel, source="tgchannel": [Order(source, f"{channel}/1", "Нужен бот", "", f"https://t.me/{channel}/1")],
    )


def test_tgchannel_en_is_off_unless_enabled(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cycle.tgchannel, "fetch_parts", lambda scfg, source="tgchannel": calls.append(source) or {}
    )
    cfg = {"sources": {"tgchannel_en": {"channels": ["a"]}}, "filters": FILTERS}
    assert cycle.collect_parts(cfg) == {} and calls == []
    cfg["sources"]["tgchannel_en"]["enabled"] = True
    assert cycle.collect_parts(cfg) == {"tgchannel_en": {}} and calls == ["tgchannel_en"]


def test_collect_parts_keys_carry_the_source_name(monkeypatch):
    _fake_channel(monkeypatch)
    cfg = {
        "sources": {"tgchannel": {"channels": ["a"]}, "tgchannel_en": {"enabled": True, "channels": ["a"]}},
        "filters": FILTERS,
    }
    parts = cycle.collect_parts(cfg)
    assert list(parts["tgchannel"]) == ["tgchannel:a"]
    assert list(parts["tgchannel_en"]) == ["tgchannel_en:a"]
    assert parts["tgchannel_en"]["tgchannel_en:a"][0].source == "tgchannel_en"


def test_tg_sources_keep_separate_seen_rows(tmp_path, monkeypatch):
    _fake_channel(monkeypatch)
    cfg = {
        "sources": {"tgchannel": {"channels": ["a"]}, "tgchannel_en": {"enabled": True, "channels": ["a"]}},
        "filters": FILTERS,
    }
    conn = store.connect(str(tmp_path / "h.db"))
    store.mark_seen(conn, "tgchannel", "a/1")
    assert not store.is_seen(conn, "tgchannel_en", "a/1")
    sent = []
    # tgchannel already knows a/1; tgchannel_en has no rows, so its channel is on a first run and stays silent
    assert cycle.run_cycle(cfg, conn, sent.append, {}, backfill=0, sleep=lambda s: None) == 0
    assert store.is_seen(conn, "tgchannel_en", "a/1")
    # the same ext_id is a hit for tgchannel_en when backfill lets the first run through
    conn2 = store.connect(str(tmp_path / "h2.db"))
    store.mark_seen(conn2, "tgchannel", "a/1")
    assert cycle.run_cycle(cfg, conn2, sent.append, {}, backfill=1, sleep=lambda s: None) == 1
    assert "tgchannel_en" in sent[0]


def test_per_source_filter_override_applies_in_cycle(env):
    cfg, _, feed, sent, _ = env
    cfg["sources"]["flru"]["filters"] = {"include": ["парс"]}
    feed["orders"] = [
        Order("flru", "1", "Нужен бот", "", "https://x/1"),
        Order("flru", "2", "Нужен парсер", "", "https://x/2"),
    ]
    assert run(env, backfill=1) == 1
    assert "парсер" in sent[0]


def test_failing_source_counts_as_empty_and_other_sources_still_run(env, monkeypatch):
    cfg, conn, _feed, sent, send = env
    monkeypatch.setitem(cycle.SOURCES, "tg", lambda c: [o(9)])
    monkeypatch.setitem(cycle.SOURCES, "flru", lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    cfg["sources"]["tg"] = {}
    state = {}
    cycle.run_cycle(cfg, conn, send, state, backfill=1, sleep=lambda s: None)
    assert state["flru"] == 1 and len(sent) == 1 and "бот 9" in sent[0]
