"""Listing run when GeM keeps failing on some pages (no network: fake GeM)."""

from datetime import date, timedelta

from gem_bids import db, pipeline
from gem_bids.client import GemError
from gem_bids.config import Settings
from gem_bids.normalize import normalize

DAY = [(date.today() + timedelta(days=n)).isoformat() for n in range(4)]  # DAY[0] = today


class FakeGem:
    """Ongoing listing with the given bids per end-date day.
    fail={day: n}: the first n requests for that day fail (-1 = always),
    as if GeM dropped the connection 15 times in a row."""

    def __init__(self, bids_per_day, fail=None, fail_first=False):
        self.days = bids_per_day
        self.fail = dict(fail or {})
        self.fail_first = fail_first
        self.csrf = "x"
        self.drops = 0

    def list_bids(self, page, end_from="", end_to="", sort=""):
        if not end_from:
            if self.fail_first:
                raise GemError("giving up after 15 dropped connections")
            return {"numFound": sum(len(v) for v in self.days.values()), "start": 0, "docs": []}
        if self.fail.get(end_from, 0):
            if self.fail[end_from] > 0:
                self.fail[end_from] -= 1
            raise GemError("giving up after 15 dropped connections")
        recs = self.days.get(end_from, [])
        return {"numFound": len(recs), "start": (page - 1) * 10, "docs": recs[(page - 1) * 10:page * 10]}


def record(listing_record, n, day):
    return dict(listing_record, id=str(n), b_id=[n], b_bid_number=[f"GEM/2026/B/{n}"], b_bid_type=[1],
                b_id_parent=[], b_bid_number_parent=[], final_end_date_sort=[f"{day}T15:00:00Z"])


def setup(tmp_path, monkeypatch, listing_record, **fail):
    s = Settings(data_dir=tmp_path, request_delay=1.5, timeout=5, max_retries=1, user_agent="test",
                 max_days_ahead=3, strip_emails=False)
    bids = {DAY[1]: [record(listing_record, 100 + i, DAY[1]) for i in range(12)],   # 2 pages
            DAY[2]: [record(listing_record, 200 + i, DAY[2]) for i in range(5)],
            DAY[3]: [record(listing_record, 300 + i, DAY[3]) for i in range(3)]}
    fake = FakeGem(bids, **fail)
    monkeypatch.setattr(pipeline, "GemClient", lambda settings: fake)
    return s


def add_known_bid(s, listing_record, n, day_or_end):
    """A bid saved by an earlier run (status active)."""
    con = db.connect(s.db_path)
    rec = record(listing_record, n, DAY[1])
    rec["final_end_date_sort"] = [day_or_end]
    db.upsert_bid(con, normalize(rec), db.start_run(con, "listing"))
    con.commit()
    con.close()


def result(s, run_id, *bid_ids):
    con = db.connect(s.db_path)
    status = con.execute("SELECT status FROM sync_runs WHERE id=?", (run_id,)).fetchone()[0]
    bids = {r[0]: r[1] for r in con.execute("SELECT bid_id, status FROM bids")}
    con.close()
    return status, [bids.get(b) for b in bid_ids], len(bids)


def test_day_that_fails_once_is_read_again_at_the_end(tmp_path, monkeypatch, listing_record):
    s = setup(tmp_path, monkeypatch, listing_record, fail={DAY[1]: 1})
    run_id = pipeline.sync_listing(s)
    status, (b100, b111), total = result(s, run_id, 100, 111)
    assert status == "success" and b100 == b111 == "active" and total == 20


def test_day_that_keeps_failing_makes_the_run_partial_and_closes_nothing(tmp_path, monkeypatch, listing_record):
    s = setup(tmp_path, monkeypatch, listing_record, fail={DAY[1]: -1})
    add_known_bid(s, listing_record, 999, f"{DAY[1]}T15:00:00Z")  # still open, on the day GeM won't show
    run_id = pipeline.sync_listing(s)
    status, (b999, b200, b300), _ = result(s, run_id, 999, 200, 300)
    assert status == "partial"
    assert b999 == "active"                   # not closed just because we could not see it
    assert b200 == b300 == "active"           # the other days were still read


def test_failed_run_does_not_close_bids_by_end_date(tmp_path, monkeypatch, listing_record):
    s = setup(tmp_path, monkeypatch, listing_record, fail_first=True)
    add_known_bid(s, listing_record, 999, "2026-10-21T12:00:00Z")  # old end date, maybe extended since
    run_id = pipeline.sync_listing(s)
    status, (b999,), _ = result(s, run_id, 999)
    assert status == "failed" and b999 == "active"


def test_successful_run_still_closes_bids_past_their_end_date(tmp_path, monkeypatch, listing_record):
    s = setup(tmp_path, monkeypatch, listing_record)
    add_known_bid(s, listing_record, 999, "2026-10-21T12:00:00Z")
    run_id = pipeline.sync_listing(s)
    status, (b999,), _ = result(s, run_id, 999)
    assert status == "success" and b999 == "closed"


def test_three_failed_days_in_a_row_stop_the_run(tmp_path, monkeypatch, listing_record):
    s = setup(tmp_path, monkeypatch, listing_record, fail={DAY[1]: -1, DAY[2]: -1, DAY[3]: -1})
    run_id = pipeline.sync_listing(s)
    status, _, _ = result(s, run_id)
    assert status == "failed"
