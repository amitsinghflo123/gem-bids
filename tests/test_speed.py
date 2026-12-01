"""Speed-up safety: shared rate limit, parallel fetch, corrigendum priorities."""

import threading
import time

from gem_bids import db
from gem_bids.client import GemError, RateLimiter
from gem_bids.config import Settings
from gem_bids.normalize import normalize
from gem_bids.pipeline import _fetch_parallel


def settings(tmp_path, workers=3, rate=4.0):
    return Settings(data_dir=tmp_path, request_delay=1.5, timeout=5, max_retries=1, user_agent="test",
                    max_days_ahead=1, strip_emails=False, workers=workers, max_requests_per_sec=rate)


def test_limiter_caps_total_speed_across_threads():
    lim = RateLimiter(max_rate=20.0)  # 20/s -> 30 requests need >= ~1.45 s
    start = time.monotonic()
    threads = [threading.Thread(target=lambda: [lim.wait() for _ in range(10)]) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - start >= 1.4


def test_limiter_slows_down_on_errors_and_recovers():
    lim = RateLimiter(max_rate=2.0)
    lim.slow_down()
    assert lim.rate == 1.0
    lim.slow_down()
    lim.slow_down()
    lim.slow_down()
    assert lim.rate == 0.25  # never below the floor
    for _ in range(200):
        lim.ok()
    assert lim.rate == 2.0  # back to the cap, never above


def test_parallel_fetch_returns_every_item_once_and_reports_errors(tmp_path):
    s = settings(tmp_path, workers=3, rate=4.0)
    items = list(range(12))

    def fetch(client, i):
        if i == 5:
            raise GemError("HTTP 500")
        return i * 10

    got = list(_fetch_parallel(s, items, fetch, "test", "x"))
    assert sorted(i for i, _, _ in got) == items
    assert {i: r for i, r, e in got if not e} == {i: i * 10 for i in items if i != 5}
    assert [i for i, _, e in got if e] == [5]


def test_parallel_fetch_runs_in_worker_threads_but_yields_in_main(tmp_path):
    s = settings(tmp_path, workers=3, rate=4.0)
    seen_threads = set()
    main = threading.get_ident()
    for _, _, _ in _fetch_parallel(s, list(range(6)),
                                   lambda c, i: seen_threads.add(threading.get_ident()), "t", "x"):
        assert threading.get_ident() == main  # database work happens here, in the main thread
    assert main not in seen_threads


def test_corrigendum_priorities_and_budget(tmp_path, listing_record):
    con = db.connect(tmp_path / "t.db")
    run = db.start_run(con, "listing")
    ids = []
    for n in range(5):  # five open bids
        rec = dict(listing_record, b_bid_type=[1], b_id=[100 + n], b_bid_number=[f"GEM/2026/B/{100 + n}"],
                   b_id_parent=[], b_bid_number_parent=[], final_end_date_sort=["2026-12-24T09:00:00Z"])
        row = normalize(rec)
        db.upsert_bid(con, row, run)
        ids.append(row["bid_id"])
        # PDF end date: bid 100 shows an extension (PDF earlier than listing), others match
        pdf_end = "2026-07-27T14:00:00+05:30" if n == 0 else "2026-12-24T09:00:00+05:30"
        con.execute("UPDATE documents SET end_at=?, parse_status='ok' WHERE path=?", (pdf_end, row["doc_path"]))
    con.commit()

    todo = db.bids_needing_corrigendum_check(con, recheck_days=3, limit=None, budget=0)
    assert [b["bid_id"] for b in todo] == [100]          # only the visibly extended one
    todo = db.bids_needing_corrigendum_check(con, recheck_days=3, limit=None, budget=2)
    assert [b["bid_id"] for b in todo][0] == 100 and len(todo) == 3   # must first, then 2 from budget
    todo = db.bids_needing_corrigendum_check(con, recheck_days=3, limit=None, budget=None)
    assert len(todo) == 5
