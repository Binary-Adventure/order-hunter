from hunter import store


def test_dedupe(tmp_path):
    conn = store.connect(str(tmp_path / "db" / "h.db"))
    assert not store.is_seen(conn, "flru", "1")
    store.mark_seen(conn, "flru", "1")
    store.mark_seen(conn, "flru", "1")
    assert store.is_seen(conn, "flru", "1")
    assert not store.is_seen(conn, "tg", "1")


def test_has_rows_prefix_is_case_insensitive_literal_and_per_source(tmp_path):
    conn = store.connect(str(tmp_path / "h.db"))
    store.mark_seen(conn, "tgchannel", "Chan_A/1")
    store.mark_seen(conn, "tgchannel", "bXc/1")
    store.mark_seen(conn, "other", "zed/1")
    assert store.has_rows(conn, "tgchannel")
    assert store.has_rows(conn, "tgchannel", "chan_a/")
    assert store.has_rows(conn, "tgchannel", "CHAN_A/")
    assert not store.has_rows(conn, "tgchannel", "chan/")
    assert not store.has_rows(conn, "tgchannel", "zed/")
    assert not store.has_rows(conn, "tgchannel", "b_c/")  # "_" is not a wildcard
    assert store.has_rows(conn, "tgchannel", "bxc/")


def test_cleanup_drops_only_old_rows(tmp_path):
    conn = store.connect(str(tmp_path / "h.db"))
    store.mark_seen(conn, "flru", "new")
    conn.execute(
        "INSERT INTO seen (source, ext_id, first_seen) VALUES ('flru', 'old', '2020-01-01T00:00:00+00:00')"
    )
    store.cleanup(conn)
    assert store.is_seen(conn, "flru", "new")
    assert not store.is_seen(conn, "flru", "old")
