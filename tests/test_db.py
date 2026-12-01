"""Database rules: no duplicates, change history, safe closing of bids."""

from gem_bids import db
from gem_bids.normalize import normalize


def test_upsert_is_idempotent_and_tracks_extension(tmp_path, listing_record):
    con = db.connect(tmp_path / "t.db")
    run = db.start_run(con, "listing")
    row = normalize(listing_record)
    assert db.upsert_bid(con, row, run) == "new"
    assert db.upsert_bid(con, row, run) == "same"
    assert con.execute("SELECT COUNT(*) FROM bids").fetchone()[0] == 1
    # both PDFs (RA + parent bid) queued once
    assert con.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2

    con.execute("UPDATE documents SET download_status='ok' WHERE path=?", (row["doc_path"],))
    listing_record["final_end_date_sort"] = ["2026-10-25T12:00:00Z"]  # bid extended
    assert db.upsert_bid(con, normalize(listing_record), run) == "updated"
    change = con.execute("SELECT field, old_value, new_value FROM bid_changes").fetchone()
    assert tuple(change) == ("end_at", "2026-10-21T12:09:38+05:30", "2026-10-25T12:00:00+05:30")
    status = con.execute("SELECT download_status FROM documents WHERE path=?", (row["doc_path"],)).fetchone()[0]
    assert status == "stale"  # will be downloaded again


def test_close_unseen_only_affects_missing_bids(tmp_path, listing_record):
    con = db.connect(tmp_path / "t.db")
    run1 = db.start_run(con, "listing")
    listing_record["final_end_date_sort"] = ["2020-01-01T10:00:00Z"]  # already ended
    db.upsert_bid(con, normalize(listing_record), run1)
    con.commit()
    run2 = db.start_run(con, "listing")
    # seen before the (resumed) listing started -> not listed any more
    assert db.close_unseen(con, run2, seen_since="2000-01-01T00:00:00+05:30") == (0, 0)
    closed, unlisted = db.close_unseen(con, run2, seen_since="2999-01-01T00:00:00+05:30")
    assert (closed, unlisted) == (1, 0)
    assert con.execute("SELECT status FROM bids").fetchone()[0] == "closed"


def test_listing_progress_is_remembered_for_resume(tmp_path):
    con = db.connect(tmp_path / "t.db")
    db.mark_day_complete(con, "2026-10-24", 4314)
    con.commit()
    done = db.completed_days(con, since="2000-01-01T00:00:00+05:30")
    assert done["2026-10-24"][1] == 4314
    assert db.completed_days(con, since="2999-01-01T00:00:00+05:30") == {}  # older than the window


def test_details_status_explains_nulls(tmp_path, listing_record):
    con = db.connect(tmp_path / "t.db")
    run = db.start_run(con, "listing")
    db.upsert_bid(con, normalize(listing_record), run)
    con.commit()
    assert con.execute("SELECT details_status FROM bids_full").fetchone()[0] == "pdf_pending"
