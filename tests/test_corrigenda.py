"""Corrigenda: parsing GeM's list, and the dates / terms that come out of it."""

from pathlib import Path

from gem_bids import db
from gem_bids.corrigendum import parse_corrigenda
from gem_bids.normalize import normalize

FIX = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def test_parse_many_corrigenda():
    cs = parse_corrigenda(load("corrigendum_8012166.html"))  # GEM/2026/B/8012166
    assert len(cs) == 10
    assert [c["change"] for c in cs].count("extension") == 8
    assert [c["change"] for c in cs].count("document") == 2
    newest = cs[0]
    assert newest["change"] == "document"
    assert newest["doc_path"] == "/bidding/bid/showcorrigendumpdf/4681295/9864907"
    latest_ext = next(c for c in cs if c["change"] == "extension")
    assert latest_ext["new_end_at"] == "2026-10-24T09:00:00+05:30"
    assert latest_ext["new_opening_at"] == "2026-10-25T09:00:00+05:30"
    assert any(c["auto_extension"] for c in cs)  # "(Auto Extension)" entry


def test_parse_single_and_none():
    cs = parse_corrigenda(load("corrigendum_7745661.html"))  # GEM/2026/B/7745661
    assert len(cs) == 1 and cs[0]["new_end_at"] == "2026-10-24T09:00:00+05:30"
    assert parse_corrigenda("0") == []  # GeM's answer for "no corrigendum"


def _bid_with_old_pdf(tmp_path, listing_record):
    """A bid whose PDF says 27-07-2026 but the listing says 24-10-2026 (extended)."""
    con = db.connect(tmp_path / "t.db")
    listing_record.update({"b_bid_type": [1], "b_bid_number": ["GEM/2026/B/7745661"],
                           "b_id": [9559862], "b_id_parent": [], "b_bid_number_parent": [],
                           "final_end_date_sort": ["2026-12-24T09:00:00Z"]})
    row = normalize(listing_record)
    db.upsert_bid(con, row, db.start_run(con, "listing"))
    con.execute("UPDATE documents SET download_status='ok', parse_status='ok', "
                "end_at='2026-07-27T14:00:00+05:30', opening_at='2026-07-27T14:30:00+05:30', "
                "buyer_terms='old terms' WHERE path=?", (row["doc_path"],))
    con.commit()
    return con, row


def test_extended_bid_dates_before_and_after_corrigenda(tmp_path, listing_record):
    con, row = _bid_with_old_pdf(tmp_path, listing_record)
    v = con.execute("SELECT * FROM bids_full").fetchone()
    assert v["is_extended"] == 1
    assert v["original_end_at"] == "2026-07-27T14:00:00+05:30"
    assert v["opening_at"] is None            # PDF opening date is stale -> unknown, not wrong
    assert v["corrigendum_count"] is None     # not checked yet

    items = parse_corrigenda(load("corrigendum_7745661.html"))
    items[0]["new_end_at"] = "2026-12-24T09:00:00+05:30"
    items[0]["new_opening_at"] = "2026-12-25T09:00:00+05:30"
    db.save_corrigenda(con, row["bid_id"], items)
    con.commit()
    v = con.execute("SELECT * FROM bids_full").fetchone()
    assert v["opening_at"] == "2026-12-25T09:00:00+05:30"
    assert v["original_opening_at"] == "2026-07-27T14:30:00+05:30"
    assert (v["corrigendum_count"], v["extension_count"]) == (1, 1)


def test_newer_corrigendum_beats_older_listing(tmp_path, listing_record):
    con, row = _bid_with_old_pdf(tmp_path, listing_record)
    con.execute("UPDATE bids SET last_seen_at='2026-10-01T00:00:00+05:30'")
    items = parse_corrigenda(load("corrigendum_7745661.html"))  # modified 2026-10-08
    items[0]["new_end_at"] = "2026-12-30T09:00:00+05:30"
    db.save_corrigenda(con, row["bid_id"], items)
    con.commit()
    assert con.execute("SELECT end_at FROM bids").fetchone()[0] == "2026-12-30T09:00:00+05:30"
    change = con.execute("SELECT field, new_value FROM bid_changes WHERE field LIKE 'end_at (corr%'").fetchone()
    assert tuple(change) == ("end_at (corrigendum)", "2026-12-30T09:00:00+05:30")


def test_latest_terms_come_from_corrigendum_pdf(tmp_path, listing_record):
    con, row = _bid_with_old_pdf(tmp_path, listing_record)
    items = [{"modified_on": "2026-10-16T12:08:46+05:30", "change": "document", "new_end_at": None,
              "new_opening_at": None, "auto_extension": 0, "corrigendum_id": 1,
              "doc_path": "/bidding/bid/showcorrigendumpdf/1/9559862", "text": "Download"}]
    db.save_corrigenda(con, row["bid_id"], items)
    con.execute("UPDATE documents SET parse_status='ok', buyer_terms='new terms' WHERE path=?",
                (items[0]["doc_path"],))
    con.commit()
    v = con.execute("SELECT buyer_terms, original_buyer_terms FROM bids_full").fetchone()
    assert tuple(v) == ("new terms", "old terms")
