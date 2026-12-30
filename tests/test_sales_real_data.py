"""Golden replay against the real legacy sources; skipped where they are absent.

The real hunter.db, kwork-archive.json, the _tools/orders feeds and funnel.md
live in this workspace only (a plain repo checkout has none of them and
data/ is gitignored), so the module skips in CI and runs locally.
"""

import hashlib
from pathlib import Path

import pytest

from sales_os import db, importer, policy, queries

ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = ROOT / "policies" / "sales-2026-12-30.toml"
REAL_SOURCES = {
    "hunter_db": ROOT / "data" / "hunter.db",
    "kwork_archive": ROOT / "data" / "kwork-archive.json",
    "extra_feed": ROOT.parent / "_tools" / "orders" / "extra-feed.json",
    "flru_feed": ROOT.parent / "_tools" / "orders" / "flru-feed.json",
    "extra_orders": ROOT.parent / "_tools" / "orders" / "extra-orders.json",
    "orders_json": ROOT.parent / "_tools" / "orders" / "orders.json",
    "funnel": ROOT.parent / ".memory" / "projects" / "freelance" / "funnel.md",
}
# the goldens below need these four; the rest are imported when present
_REQUIRED = ("kwork_archive", "orders_json", "extra_feed", "funnel")

pytestmark = pytest.mark.skipif(
    not all(REAL_SOURCES[name].exists() for name in _REQUIRED),
    reason="real legacy sources (kwork archive, _tools/orders feeds, funnel.md) are workspace-only",
)


def _sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _listing(conn, source, external_id):
    return conn.execute(
        "SELECT * FROM listing WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def _responses(conn, listing_id):
    return conn.execute("SELECT * FROM response WHERE listing_id = ?", (listing_id,)).fetchall()


def test_real_legacy_sources_replay_the_golden_set(tmp_path):
    conn = db.connect(str(tmp_path / "real-sales.db"))
    db.apply_migrations(conn)
    sources = {name: str(path) for name, path in REAL_SOURCES.items() if path.exists()}
    before = {name: _sha256(path) for name, path in sources.items()}
    importer.import_all(conn, policy.load_policy(str(POLICY_PATH)), **sources)
    report = queries.report(conn)

    # 3281186: sent -> lost, and it stays in the sent-offer history forever
    lost = _listing(conn, "kwork", "3281186")
    assert lost is not None
    responses = _responses(conn, lost["id"])
    assert [r["status"] for r in responses] == ["lost"]
    assert responses[0]["is_offer"] == 1
    event_types = {e["type"] for e in queries.show_listing(
        conn, source="kwork", external_id="3281186")["events"]}
    assert {"sent", "lost"} <= event_types
    assert "3281186" in report["sent_offer_ids"]

    # FL 5533780 + Kwork 3281181: the same order on two platforms, linked, both alive
    fl = _listing(conn, "flru", "5533780")
    kw = _listing(conn, "kwork", "3281181")
    assert fl is not None and kw is not None
    pair = {("flru", "5533780"), ("kwork", "3281181")}
    links = [l for l in report["links"]
             if {(l["a_source"], l["a_external"]), (l["b_source"], l["b_external"])} == pair]
    assert links
    assert links[0]["kind"] == "cross_post"
    assert links[0]["confidence"] == "probable"

    # 3281219: exactly one accidental Connect response, never an offer
    incident = _listing(conn, "kwork", "3281219")
    responses = _responses(conn, incident["id"])
    assert [(r["channel"], r["status"], r["is_offer"]) for r in responses] == [("connect", "sent", 0)]
    assert "3281219" not in report["sent_offer_ids"]

    # 3281213: the extra-fit Salebot offer sent 30.12 17:25
    salebot = _listing(conn, "kwork", "3281213")
    assert salebot["vertical"] == "salebot"
    assert salebot["extra_fit"] == 1
    assert [r["sent_at"] for r in _responses(conn, salebot["id"])] == ["2026-12-30T17:25:00Z"]
    assert "3281213" in report["sent_offer_ids"]

    # 1010363660: the owner-missed tutoring order is preserved from the extra feed
    missed = _listing(conn, "freelance_tg", "1010363660")
    assert missed is not None
    assert missed["vertical"] in ("tutoring", "content_creator")
    assert missed["extra_fit"] == 1

    # old skips the new policy wants are flagged for manual review
    assert report["reassessment_candidates"]

    # the import is strictly read-only: every source stays byte-identical
    assert {name: _sha256(path) for name, path in sources.items()} == before
