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
    cfg, conn, feed, sent, send = env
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
    cfg, conn, feed, sent, _ = env
    feed["orders"] = [o(1)]
    run(env)
    feed["orders"] = [o(2, "Логотип"), o(1)]
    assert run(env) == 0 and store.is_seen(conn, "flru", "2")


def test_empty_source_warns_once_on_third_run_in_a_row(env, monkeypatch):
    cfg, conn, feed, sent, send = env
    state = {}
    for _ in range(5):
        cycle.run_cycle(cfg, conn, send, state, sleep=lambda s: None)
    assert len(sent) == 1 and "пусто 3 раза" in sent[0]


def test_failing_source_counts_as_empty_and_other_sources_still_run(env, monkeypatch):
    cfg, conn, feed, sent, send = env
    monkeypatch.setitem(cycle.SOURCES, "tg", lambda c: [o(9)])
    monkeypatch.setitem(cycle.SOURCES, "flru", lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    cfg["sources"]["tg"] = {}
    state = {}
    cycle.run_cycle(cfg, conn, send, state, backfill=1, sleep=lambda s: None)
    assert state["flru"] == 1 and len(sent) == 1 and "бот 9" in sent[0]
