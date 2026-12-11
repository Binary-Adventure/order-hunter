from hunter import store


def test_dedupe(tmp_path):
    conn = store.connect(str(tmp_path / "db" / "h.db"))
    assert not store.is_seen(conn, "flru", "1")
    store.mark_seen(conn, "flru", "1")
    store.mark_seen(conn, "flru", "1")
    assert store.is_seen(conn, "flru", "1")
    assert not store.is_seen(conn, "tg", "1")


def test_cleanup_drops_only_old_rows(tmp_path):
    conn = store.connect(str(tmp_path / "h.db"))
    store.mark_seen(conn, "flru", "new")
    conn.execute(
        "INSERT INTO seen (source, ext_id, first_seen) VALUES ('flru', 'old', '2020-01-01T00:00:00+00:00')"
    )
    store.cleanup(conn)
    assert store.is_seen(conn, "flru", "new")
    assert not store.is_seen(conn, "flru", "old")
