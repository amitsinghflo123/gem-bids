"""Daily run (README_DAILY_RULES.md) against a fake GeM with the three lists."""

import csv
import json
from datetime import date, timedelta

import pytest

from gem_bids import daily, db, pipeline
from gem_bids.client import CANCELLED, ENDED, ONGOING, GemClient, GemError
from gem_bids.config import Settings
from gem_bids.normalize import normalize

T = date.today()


def day(offset: int) -> str:
    return (T + timedelta(days=offset)).isoformat()


def at(offset: int, time: str = "15:00:00") -> str:
    return f"{day(offset)}T{time}Z"  # GeM style (the clock time is IST)


class FakeGem:
    """The All Bids page with its three lists. Search is fuzzy like GeM's
    (a B number also finds the R made from it); fail_search makes searching
    that number fail (GeM kept dropping the connection)."""
    find_bid = GemClient.find_bid  # the real exact-match logic

    def __init__(self, ongoing=(), ended=(), cancelled=(), fail_search=()):
        self.lists = {ONGOING: list(ongoing), ENDED: list(ended), CANCELLED: list(cancelled)}
        self.fail_search = set(fail_search)
        self.csrf, self.drops, self.requests = "x", 0, []

    def list_page(self, status, page, end_from="", end_to="", sort="", search=""):
        self.requests.append((status, page, end_from, end_to, search))
        if search in self.fail_search:
            raise GemError("giving up after 15 dropped connections")
        recs = self.lists[status]
        if end_from:
            recs = [r for r in recs if end_from <= r["final_end_date_sort"][0][:10] <= end_to]
        if search:
            recs = [r for r in recs if search in r["b_bid_number"][0] or search in (r["b_bid_number_parent"] or [""])[0]]
        recs = sorted(recs, key=lambda r: r["final_start_date_sort"][0], reverse=sort != "Bid-Start-Date-Oldest")
        return {"numFound": len(recs), "start": (page - 1) * 10, "docs": recs[(page - 1) * 10:page * 10]}


@pytest.fixture
def make(listing_record):
    def rec(n, end, start=None, kind="B", parent=None, cancelled=False):
        return dict(listing_record, id=str(n), b_id=[n], b_bid_number=[f"GEM/2026/{kind}/{n}"],
                    b_bid_type=[2 if kind == "R" else 1], b_status=[3 if cancelled else 1],
                    final_end_date_sort=[end], final_start_date_sort=[start or at(-10, "10:00:00")],
                    b_bid_number_parent=[parent] if parent else [], b_id_parent=[9] if parent else [])
    return rec


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "CANCEL_LOOKBACK_DAYS", 60)  # not the local .env value
    return Settings(data_dir=tmp_path, request_delay=1.5, timeout=5, max_retries=1, user_agent="test",
                    max_days_ahead=3, strip_emails=False)


def in_db(s, *recs_and_status):
    """Bids saved by earlier runs: (record, status)."""
    con = db.connect(s.db_path)
    run = db.start_run(con, "listing")
    for rec, status in recs_and_status:
        db.upsert_bid(con, normalize(rec), run, status)
    con.commit()
    con.close()


def statuses(s):
    con = db.connect(s.db_path)
    out = {r[0].split("/", 2)[2]: (r[1], r[2][:10]) for r in con.execute("SELECT bid_number, status, end_at FROM bids")}
    con.close()
    return out


def run_status(s, run_id):
    con = db.connect(s.db_path)
    st = con.execute("SELECT status FROM sync_runs WHERE id=?", (run_id,)).fetchone()[0]
    con.close()
    return st


def read_csv(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_one_night_applies_every_rule(s, make):
    in_db(s,
          (make(1001, at(-1)), "active"),     # ended yesterday, in the ended list    -> closed
          (make(1002, at(-1)), "active"),     # ended yesterday, auto-extended         -> active, extended
          (make(1003, at(-1)), "active"),     # in no list at all                      -> unchanged + alert
          (make(1004, at(-2)), "closing"),    # left 'closing' by an older run        -> closed
          (make(1005, at(-2)), "closing"),    # left 'closing', extended late -> closed (Sunday reopens it)
          (make(1006, at(0, "18:00:00")), "active"),  # ends today, still in today's list -> unchanged
          (make(1007, at(0)), "active"),      # ends today, extended before the end -> next night (no today check)
          (make(1008, at(10)), "active"),     # cancelled before its end date          -> cancelled (1A)
          (make(1009, at(-20)), "closed"),    # cancelled during evaluation            -> cancelled (1B)
          (make(1010, at(0)), "active"))      # ends today, cancelled                  -> cancelled (search)
    old = [make(4000 + i, at(5), start=at(-5, "10:00:00")) for i in range(25)]  # older than the NEW window
    in_db(s, *[(r, "active") for r in old])                                       # known from the base listing
    gem = FakeGem(
        ongoing=[make(1002, at(3)), make(1005, at(7)), make(1006, at(0, "18:00:00")), make(1007, at(2)),
                 make(2001, at(5), start=at(0, "00:10:00")),                                   # new bid
                 make(2002, at(2), start=at(1, "12:00:00"), kind="R", parent="GEM/2026/B/1001"),  # new RA
                 *old],
        ended=[make(1001, at(-1)), make(1004, at(-2)), make(3001, at(-1))],                    # 3001: missed before
        cancelled=[make(1008, at(10), cancelled=True), make(1009, at(-20), cancelled=True),
                   make(1010, at(0), cancelled=True), make(3002, at(30), cancelled=True)])  # 3002: not in DB

    run_id = daily.run_daily(s, client=gem, full=False)

    st = statuses(s)
    assert st["B/1001"] == ("closed", day(-1))
    assert st["B/1002"] == ("active", day(3))
    assert st["B/1003"] == ("active", day(-1))        # failed to find != closed
    assert st["B/1004"] == ("closed", day(-2))
    assert st["B/1005"] == ("closed", day(-2))
    assert st["B/1006"] == ("active", day(0))
    assert st["B/1007"] == ("active", day(0))       # caught tomorrow, when it is "yesterday"
    assert st["B/1008"][0] == st["B/1009"][0] == st["B/1010"][0] == "cancelled"
    assert st["B/2001"][0] == "active" and st["R/2002"][0] == "active"
    assert st["B/3001"] == ("closed", day(-1))        # added from the ended list
    assert st["B/3002"][0] == "cancelled"             # saved for the count
    # NEW stopped after the first page that reached bids older than yesterday 00:00
    assert [r for r in gem.requests if r[0] == ONGOING and not r[2] and not r[4]] == [(ONGOING, 1, "", "", "")]
    assert run_status(s, run_id) == "success"

    out = s.export_dir / f"daily_{day(0)}"
    active = {r["bid_number"] for r in read_csv(out / "active_bids.csv")}
    assert {"GEM/2026/B/1002", "GEM/2026/B/2001", "GEM/2026/R/2002"} <= active
    assert not active & {"GEM/2026/B/1001", "GEM/2026/B/1003", "GEM/2026/B/1004", "GEM/2026/B/1008"}
    ra = next(r for r in read_csv(out / "new_bids.csv") if r["bid_number"] == "GEM/2026/R/2002")
    assert ra["record_type"] == "RA" and ra["parent_bid_number"] == "GEM/2026/B/1001"
    ext = {r["bid_number"]: r for r in read_csv(out / "extended_bids.csv")}
    assert set(ext) == {"GEM/2026/B/1002"}
    assert ext["GEM/2026/B/1002"]["old_end_at"][:10] == day(-1) and ext["GEM/2026/B/1002"]["new_end_at"][:10] == day(3)
    closed = json.loads((out / "closed_bids.json").read_text(encoding="utf-8"))
    assert {r["bid_number"] for r in closed} == {
        "GEM/2026/B/1001", "GEM/2026/B/3001", "GEM/2026/B/1004", "GEM/2026/B/1005"}
    assert all(r["status"] == "closed" for r in closed)
    assert all(set(r) == {"bid_number", "status", "end_at", "original_end_at", "is_extended", "title"}
               for r in closed)
    assert not (out / "closed_bids.csv").exists()
    assert not (out / "closing_bids.csv").exists()
    assert {r["bid_number"] for r in read_csv(out / "cancelled_bids.csv")} == {
        "GEM/2026/B/1008", "GEM/2026/B/1009", "GEM/2026/B/1010", "GEM/2026/B/3002"}
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"]["new"] == 2 and summary["counts"]["extended"] == 1
    assert len(closed) == summary["counts"]["closed"]
    assert [a["bid_number"] for a in summary["alerts"]] == ["GEM/2026/B/1003"]
    assert all(lst["complete"] for lst in summary["lists_read"])


def test_closed_json_keeps_each_summary_on_one_line(tmp_path):
    path = tmp_path / "closed_bids.json"
    bid = {"bid_number": "GEM/2026/B/1001", "status": "closed", "end_at": at(-1),
           "original_end_at": at(-3), "is_extended": 1, "title": 'Repair, "A"\nसेवा'}
    ra = dict(bid, bid_number="GEM/2026/R/1002", original_end_at=None, is_extended=None)
    daily._write_closed_bids(path, [dict(bid, buyer_terms="Long terms"), ra])
    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == [bid, ra]
    assert [json.loads(line.rstrip(",")) for line in text.splitlines()[1:-1]] == [bid, ra]


def test_closed_json_is_empty_array_when_no_bids_closed(s):
    out = s.export_dir / f"daily_{day(0)}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "closed_bids.csv").write_text("previous format", encoding="utf-8")
    daily.run_daily(s, client=FakeGem(), full=False)
    assert json.loads((out / "closed_bids.json").read_text(encoding="utf-8")) == []
    assert not (out / "closed_bids.csv").exists()


def test_yesterday_rule_cancelled_then_status_list_then_search_ongoing(s, make):
    """The user's rule for yesterday's bids:
    1 in the Cancelled list -> cancelled, 2 in the Bid/RA Status list -> closed (no waiting),
    3 the rest -> searched in Ongoing: found with a later end date -> extended, new date saved."""
    in_db(s,
          (make(1101, at(-1)), "active"),   # rule 1: cancelled list
          (make(1102, at(-1)), "active"),   # rule 2: Bid/RA Status list
          (make(1103, at(-1)), "active"),   # rule 3: in neither list, Ongoing with a new date
          (make(1104, at(-2)), "closed"))   # day before yesterday: not read again
    new = [make(5000 + i, at(5), start=at(0, "00:10:00")) for i in range(10)]
    known = [make(6000 + i, at(5), start=at(-5)) for i in range(10)]
    in_db(s, *[(r, "active") for r in known])
    gem = FakeGem(ongoing=[*new, *known, make(1103, at(4))], ended=[make(1102, at(-1)), make(1104, at(-2))],
                  cancelled=[make(1101, at(-1), cancelled=True)])
    run_id = daily.run_daily(s, client=gem, full=False)

    st = statuses(s)
    assert st["B/1101"][0] == "cancelled"
    assert st["B/1102"] == ("closed", day(-1))
    assert st["B/1103"] == ("active", day(4))
    assert st["B/1104"] == ("closed", day(-2))
    searched = {r[4] for r in gem.requests if r[4]}
    assert searched == {"GEM/2026/B/1103"}                           # only the bid in neither list
    assert [r for r in gem.requests if r[0] == ENDED and not r[4]][0][2] == day(-1)
    assert not [r for r in gem.requests if r[0] == ENDED and r[2] == day(-2)]  # no 2nd-day check
    out = s.export_dir / f"daily_{day(0)}"
    ext = {r["bid_number"]: r for r in read_csv(out / "extended_bids.csv")}
    assert ext["GEM/2026/B/1103"]["new_end_at"][:10] == day(4)
    assert run_status(s, run_id) == "success"


def test_past_cancelled_days_are_only_read_again_when_their_count_changes(s, make):
    gem = FakeGem(cancelled=[make(1009, at(-20), cancelled=True)])
    daily.run_daily(s, client=gem, full=False)
    gem.requests.clear()
    daily.run_daily(s, client=gem, full=False)                     # same count -> only the count is asked
    assert [r for r in gem.requests if r[0] == CANCELLED and r[2] == day(-20)] == \
        [(CANCELLED, 1, day(-20), day(-20), "")]
    gem.lists[CANCELLED].append(make(1011, at(-20), cancelled=True))  # one more cancelled that day
    daily.run_daily(s, client=gem, full=False)
    assert statuses(s)["B/1011"][0] == "cancelled"


def test_failed_search_leaves_the_bid_unchanged(s, make):
    in_db(s, (make(1003, at(-1)), "active"))
    gem = FakeGem(fail_search={"GEM/2026/B/1003"})
    run_id = daily.run_daily(s, client=gem, full=False)
    assert statuses(s)["B/1003"] == ("active", day(-1))
    summary = json.loads((s.export_dir / f"daily_{day(0)}" / "summary.json").read_text(encoding="utf-8"))
    assert summary["requests"]["searches_failed"] == 1 and summary["alerts"] == []  # not "not found"
    assert run_status(s, run_id) == "success"


def test_exact_number_match_ignores_the_ra_made_from_a_bid(s, make):
    # GeM's search for B/1002 also returns R/5002 (made from it); only the exact number counts
    in_db(s, (make(1002, at(-1)), "active"))
    gem = FakeGem(ongoing=[make(5002, at(4), kind="R", parent="GEM/2026/B/1002")],
                  ended=[make(1002, at(-1))])
    daily.run_daily(s, client=gem, full=False)
    assert statuses(s)["B/1002"] == ("closed", day(-1))


def test_cancelled_bid_stays_cancelled_when_it_is_also_in_the_ended_list(s, make):
    in_db(s, (make(1001, at(-1), cancelled=True), "cancelled"))
    gem = FakeGem(ended=[make(1001, at(-1))])
    daily.run_daily(s, client=gem, full=False)
    assert statuses(s)["B/1001"][0] == "cancelled"


def test_missed_nights_are_caught_up_from_the_last_successful_run(s):
    con = db.connect(s.db_path)
    con.execute("INSERT INTO sync_runs(kind, started_at, status) VALUES ('daily', ?, 'success')",
                (f"{day(-3)}T01:00:00+05:30",))
    con.commit()
    con.close()
    d = daily.DailyRun(s, client=FakeGem(), full=False)
    d.plan()
    assert d.ended_days == [day(-3), day(-2), day(-1)]
    assert d.new_since == f"{day(-3)}T00:00:00+05:30"
    d.con.close()


def test_first_night_handles_yesterday_and_the_day_before(s):
    d = daily.DailyRun(s, client=FakeGem(), full=False)
    d.plan()
    assert d.ended_days == [day(-1)]
    d.con.close()


def test_sunday_reads_the_full_list_without_closing(s, monkeypatch):
    calls = []

    def fake_listing(settings, close=True):
        calls.append(close)
        con = db.connect(settings.db_path)
        run = db.start_run(con, "listing")
        db.finish_run(con, run, "success")
        con.close()
        return run

    monkeypatch.setattr(pipeline, "sync_listing", fake_listing)
    sunday = T + timedelta(days=(6 - T.weekday()) % 7)
    d = daily.DailyRun(s, client=FakeGem(), today=sunday)
    assert d.full
    d.plan()
    d.step_new()
    assert calls == [False]
    d.con.close()


class StopGem(FakeGem):
    """Ctrl+C while searching one bid number."""
    stop_at = "GEM/2026/B/1003"

    def list_page(self, status, page, end_from="", end_to="", sort="", search=""):
        if search == self.stop_at:
            raise KeyboardInterrupt
        return super().list_page(status, page, end_from, end_to, sort, search)


def resume_world(make):
    lists = dict(ongoing=[make(1002, at(3)), make(2001, at(5), start=at(0, "00:10:00"))],
                 ended=[make(1001, at(-1))], cancelled=[make(1008, at(10), cancelled=True)])
    db_rows = [(make(1001, at(-1)), "active"), (make(1002, at(-1)), "active"),
               (make(1003, at(-1)), "active"), (make(1008, at(10)), "active")]
    return lists, db_rows


def test_stopped_run_continues_where_it_stopped(s, make):
    lists, rows = resume_world(make)
    in_db(s, *rows)
    with pytest.raises(KeyboardInterrupt):  # stopped in step 4, while searching B/1003
        daily.run_daily(s, client=StopGem(**lists), full=False)

    gem = FakeGem(**lists)
    run_id = daily.run_daily(s, client=gem, full=False)

    # nothing finished before the stop is asked again
    assert not [r for r in gem.requests if r[0] == CANCELLED and not r[4]]            # 1A + 1B done
    assert not [r for r in gem.requests if r[0] == ONGOING and not r[4]]              # 2 + 3 done
    assert not [r for r in gem.requests if r[0] == ENDED and r[2] == day(-1)]         # 4: list was read
    assert {r[4] for r in gem.requests if r[4]} == {"GEM/2026/B/1003"}                # only the unsearched bid
    assert run_status(s, run_id) == "success"
    # the night's change files hold what BOTH runs found
    out = s.export_dir / f"daily_{day(0)}"
    assert {r["bid_number"] for r in read_csv(out / "cancelled_bids.csv")} == {"GEM/2026/B/1008"}
    assert {r["bid_number"] for r in read_csv(out / "new_bids.csv")} == {"GEM/2026/B/2001"}
    assert {r["bid_number"] for r in read_csv(out / "extended_bids.csv")} == {"GEM/2026/B/1002"}
    closed = json.loads((out / "closed_bids.json").read_text(encoding="utf-8"))
    assert [r["bid_number"] for r in closed] == ["GEM/2026/B/1001"]
    assert not (out / "closed_bids.csv").exists()
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["resumed_from_runs"] and summary["why_partial"] == []
    con = db.connect(s.db_path)
    assert con.execute("SELECT COUNT(*) FROM daily_state").fetchone()[0] == 0  # finished -> cleared
    con.close()


def test_finished_run_is_not_resumed_and_fresh_starts_over(s, make):
    lists, rows = resume_world(make)
    in_db(s, *rows)
    daily.run_daily(s, client=FakeGem(**lists), full=False)
    gem = FakeGem(**lists)
    daily.run_daily(s, client=gem, full=False)        # second run on the same day: all steps again
    assert (CANCELLED, 1, day(0), day(365), "") in gem.requests

    with pytest.raises(KeyboardInterrupt):
        daily.run_daily(s, client=StopGem(**lists), full=False)
    gem = FakeGem(**lists)
    daily.run_daily(s, client=gem, full=False, fresh=True)
    assert (CANCELLED, 1, day(0), day(365), "") in gem.requests


def test_gem_down_fails_the_run_and_changes_nothing(s, make):
    in_db(s, (make(1001, at(-1)), "active"))

    class DownGem(FakeGem):
        def list_page(self, *a, **k):
            raise GemError("giving up after 15 dropped connections")

    run_id = daily.run_daily(s, client=DownGem(), full=False)
    assert run_status(s, run_id) == "failed"
    assert statuses(s)["B/1001"] == ("active", day(-1))
