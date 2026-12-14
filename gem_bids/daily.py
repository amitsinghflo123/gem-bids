"""Nightly update of the bid database: one run a day, best at ~1:00 AM.

Implements README_DAILY_RULES.md, in this order:

  1 CANCELLED  1A cancelled list, end date today .. today+365: every page.
               1B cancelled list per end-date day of the last 60 days: only GeM's
                  count is asked; a day is read only when its count changed.
  2 NEW        ongoing list, newest start date first, down to 00:00 of the last
               successful run's day. Sunday: the full ongoing listing instead.
  3 CLOSED     yesterday only (the user's rule, Dec 2026; there is no separate check
               of bids ending today any more):
                 - cancelled list for yesterday -> cancelled (done in step 1B)
                 - Bid/RA Status list for yesterday -> closed (final, no 'closing' wait)
                 - DB bids of yesterday in neither list -> searched by number, Ongoing
                   first: a later end date = extended (new date saved)
               Late extensions after this (rare) are caught by the Sunday full listing.
  4 EXPORT     data/exports/daily_<date>/: the final file (active and still open),
               the night's change files and summary.json.

Safety rules, every step:
  * a failed request is never "not found": the bid stays unchanged (retried next night)
  * a bid is only closed / cancelled on positive evidence: it is IN the ended /
    cancelled list, or a search by its number found it there. Missing from a list
    only ever leads to a search, never to a status change.
  * exact bid-number match (GemClient.find_bid)
  * catch-up: the days to process start at the last SUCCESSFUL daily run
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from tqdm import tqdm

from . import db, pipeline
from .client import CANCELLED, ENDED, ONGOING, GemClient, GemError
from .config import Settings
from .normalize import ValidationError, ist_iso, normalize

log = logging.getLogger(__name__)

CANCEL_AHEAD_DAYS = 365
# at least 1: yesterday's cancelled list is part of step 3's rule
CANCEL_LOOKBACK_DAYS = max(1, int(os.getenv("GEM_CANCEL_LOOKBACK_DAYS", "60")))
MAX_SEARCHES = int(os.getenv("GEM_DAILY_MAX_SEARCHES", "3000"))  # bid-number searches per night
CATCH_UP_DAYS = 7         # missed nights caught up at most; for longer gaps run `daily --full`
MAX_NEW_PAGES = 5000      # safety stop for step 2 (the whole ongoing list is ~4,500 pages)
NEW_RESUME_MARGIN = 3     # step 2 resume: start this many pages before the last saved page
GEM_DOWN_AFTER = 10       # this many failed requests in a row = GeM is down -> stop the run
SORTS = pipeline.DAY_SORTS  # start-date order is stable; end-date order is not

# statuses a bid can have before the ended list / a search decides about it
NOT_CANCELLED = ("active", "closing", "closed", "unlisted")


class _SearchLimit(Exception):
    """MAX_SEARCHES reached: the remaining bids are left for the next night."""


def _one(v):
    return v[0] if isinstance(v, list) and v else v


def _bid_number(rec: dict) -> str | None:
    return _one(rec.get("b_bid_number"))


class DailyRun:
    def __init__(self, s: Settings, client: GemClient | None = None, today: date | None = None,
                 full: bool | None = None, fresh: bool = False):
        self.s = s
        self.con = db.connect(s.db_path)
        self.client = client or GemClient(s)
        self.today = today or date.today()
        self.run_id = db.start_run(self.con, "daily")
        self.started_at = db.now_ist()
        self._t0 = time.monotonic()
        self.searches = self.search_failed = self._fails_in_a_row = 0
        self.lists: list[dict] = []      # every list read: GeM's count vs bids read
        self.partial: list[str] = []     # why this run is not 'success'
        self.alerts: list[dict] = []     # bids a person should look at
        self.outcomes: dict[str, int] = {}
        self.new: set[int] = set()
        self.added: set[int] = set()     # not seen before, found in the ended / cancelled list
        self.extended: dict[int, list[str]] = {}  # bid_id -> [end date before, end date now]
        self.changed = {"cancelled": set(), "closing": set(), "closed": set()}
        self._ended: dict[str, tuple[dict, bool]] = {}  # ended list per day, read once per run
        # resume: what today's earlier, stopped runs already finished
        self.done: set[str] = set()                # finished parts: "1A", "1B", "2", "3 closed <day>"
        self.searched: dict[str, set[str]] = {}    # step -> bid numbers already searched today
        self.keys: dict[str, list] = {}            # part -> [bid numbers of a list already read, complete]
        self.days_1b: set[str] = set()             # 1B end-date days already handled today
        self.new_page = 0                          # step 2: last page fully saved
        self.new_failed: list[int] = []            # step 2: pages that failed
        self.resumed_from: list[int] = []          # earlier run ids of today
        state = None
        if fresh:
            db.clear_daily_state(self.con, self.today.isoformat())
            self.con.commit()
        else:
            state = db.load_daily_state(self.con, self.today.isoformat())
        if state:
            self._restore(state)
        if full is not None:
            self.full = full
        elif not state:
            self.full = self.today.weekday() == 6  # 6 = Sunday

    # ---------------------------------------------------------------- resume
    def _state(self) -> dict:
        return {
            "runs": self.resumed_from + [self.run_id], "first_started_at": self.first_started_at,
            "full": self.full, "done": sorted(self.done),
            "searched": {k: sorted(v) for k, v in self.searched.items()}, "keys": self.keys,
            "days_1b": sorted(self.days_1b), "new_page": self.new_page, "new_failed": self.new_failed,
            "new": sorted(self.new), "added": sorted(self.added),
            "extended": {str(k): v for k, v in self.extended.items()},
            "changed": {k: sorted(v) for k, v in self.changed.items()},
            "outcomes": self.outcomes, "alerts": self.alerts, "partial": self.partial, "lists": self.lists,
            "searches": self.searches, "search_failed": self.search_failed,
        }

    @property
    def first_started_at(self) -> str:
        return getattr(self, "_first_started_at", self.started_at)

    def _restore(self, st: dict) -> None:
        self.resumed_from = st["runs"]
        self._first_started_at = st["first_started_at"]
        self.full = st["full"]
        self.done = set(st["done"])
        self.searched = {k: set(v) for k, v in st["searched"].items()}
        self.keys = st["keys"]
        self.days_1b = set(st["days_1b"])
        self.new_page, self.new_failed = st["new_page"], st["new_failed"]
        self.new, self.added = set(st["new"]), set(st["added"])
        self.extended = {int(k): v for k, v in st["extended"].items()}
        self.changed = {k: set(v) for k, v in st["changed"].items()}
        self.outcomes, self.alerts, self.partial, self.lists = st["outcomes"], st["alerts"], st["partial"], st["lists"]
        self.searches, self.search_failed = st["searches"], st["search_failed"]
        log.info("RESUMING today's daily run (stopped runs %s, first started %s): already done %s%s",
                 ", ".join(map(str, self.resumed_from)), self._first_started_at[11:16],
                 ", ".join(sorted(self.done)) or "nothing yet",
                 f" | step 2 at page {self.new_page}" if self.new_page and "2" not in self.done else "")

    def commit(self) -> None:
        """Save the bids AND what is finished, in one transaction: after a stop (Ctrl+C,
        GeM down, power cut) the next run continues exactly where this one stopped."""
        db.save_daily_state(self.con, self.today.isoformat(), self.run_id, self._state())
        self.con.commit()

    def finish(self, part: str) -> None:
        self.done.add(part)
        self.commit()

    # ------------------------------------------------------------------ plan
    def plan(self) -> None:
        """Which end-date days step 3 handles (normally only yesterday), and where step 2 stops."""
        t = self.today
        last = db.last_success_day(self.con)
        first = date.fromisoformat(last) if last else t - timedelta(days=1)
        if first < t - timedelta(days=CATCH_UP_DAYS):
            self.alert(None, "plan", f"last successful daily run was on {last}: only the last "
                                     f"{CATCH_UP_DAYS} days are caught up, run `daily --full` once")
            first = t - timedelta(days=CATCH_UP_DAYS)
        first = min(first, t - timedelta(days=1))  # a second run on the same day redoes yesterday
        n = (t - first).days
        self.ended_days = [(first + timedelta(days=i)).isoformat() for i in range(n)]
        self.new_since = f"{first.isoformat()}T00:00:00+05:30"
        log.info("daily run %d: closed (Bid/RA Status) %s | new bids since %s%s", self.run_id,
                 ", ".join(self.ended_days), self.new_since[:10],
                 " | Sunday: full ongoing listing" if self.full else "")

    # -------------------------------------------------------------- progress
    def elapsed(self) -> str:
        return str(timedelta(seconds=int(time.monotonic() - self._t0)))

    def step(self, n: int, name: str) -> None:
        """One line at the start of each step: where the run is and what it did so far."""
        log.info("===== STEP %d/4 %s | started %s%s, running for %s | so far: new %d, extended %d, "
                 "cancelled %d, closed %d", n, name, self.started_at[11:16],
                 f" (resumed; first start {self.first_started_at[11:16]})" if self.resumed_from else "",
                 self.elapsed(),
                 len(self.new), len(self.extended), len(self.changed["cancelled"]), len(self.changed["closed"]))

    def bar(self, desc: str, total: int | None = None, unit: str = "page", leave: bool = True) -> tqdm:
        """Progress bar with ETA (hidden automatically when not in a terminal, e.g. Task Scheduler)."""
        return tqdm(total=total, desc=f"{desc:<26}", unit=unit, dynamic_ncols=True, disable=None, leave=leave)

    def post(self, bar: tqdm, text: str = "") -> None:
        drops = getattr(self.client, "drops", 0)
        bar.set_postfix_str(f"{text + ' | ' if text else ''}run time {self.elapsed()} | GeM drops {drops}",
                            refresh=False)

    # --------------------------------------------------------------- helpers
    def alert(self, bid_number: str | None, step: str, problem: str, **extra) -> None:
        a = {"bid_number": bid_number, "step": step, "problem": problem, **extra}
        if a in self.alerts:  # a resumed run repeats e.g. the plan alert
            return
        self.alerts.append(a)
        log.warning("ALERT %s %s: %s", step, bid_number or "", problem)

    def count(self, key: str) -> None:
        self.outcomes[key] = self.outcomes.get(key, 0) + 1

    def _ok(self) -> None:
        self._fails_in_a_row = 0

    def _failed(self, what: str, e: Exception) -> None:
        self._fails_in_a_row += 1
        self.client.csrf = None  # next request starts a fresh GeM session
        log.warning("%s failed: %s", what, e)
        if self._fails_in_a_row >= GEM_DOWN_AFTER:
            raise GemError(f"{self._fails_in_a_row} requests in a row failed, GeM seems down")

    def _page(self, status: str, page: int, day_from: str = "", day_to: str = "",
              sort: str = SORTS[0]) -> dict | None:
        """One list page, or None if GeM kept failing (the client already retried)."""
        try:
            resp = self.client.list_page(status, page, day_from, day_to, sort=sort)
        except GemError as e:
            self._failed(f"{status} page {page} ({day_from}..{day_to})", e)
            return None
        self._ok()
        return resp

    def save(self, rec: dict, status: str | None = None) -> str | None:
        """Save one GeM record with the status its list implies, and note what changed."""
        try:
            row = normalize(rec)
        except ValidationError as e:
            log.warning("skipped invalid record: %s", e)
            return None
        old = self.con.execute("SELECT status, end_at FROM bids WHERE bid_id = ?", (row["bid_id"],)).fetchone()
        result = db.upsert_bid(self.con, row, self.run_id, status)
        now = "cancelled" if row["is_cancelled"] else (status or "active")
        bid_id = row["bid_id"]
        if old is None:
            (self.new if now == "active" else self.added).add(bid_id)
        elif row["end_at"] > old["end_at"]:
            self.extended.setdefault(bid_id, [old["end_at"], row["end_at"]])[1] = row["end_at"]
        if now in self.changed and (old is None or old["status"] != now):
            self.changed[now].add(bid_id)
        if old is not None and now != "cancelled" and old["status"] == "cancelled":
            self.alert(row["bid_number"], "save", f"was cancelled, GeM now lists it as {now}")
        return result

    def read_list(self, status: str, day_from: str, day_to: str, desc: str = "",
                  leave: bool = True) -> tuple[dict[str, dict], bool]:
        """Every bid of one list for an end-date range: {bid_number: record}.

        Read newest start date first; if fewer unique bids than GeM's count came
        back, once more oldest first. Failed pages are retried once per pass.
        complete = unique bids read >= GeM's count.
        desc: label of the progress bar (one bar per list, pages read / total).
        """
        got: dict[str, dict] = {}
        gem_count = None
        bar = None
        desc = desc or f"{status} {day_from}"
        for sort in SORTS:
            first = self._page(status, 1, day_from, day_to, sort) or self._page(status, 1, day_from, day_to, sort)
            if first is None:
                break
            gem_count = first["numFound"] if gem_count is None else gem_count
            pages = max(1, math.ceil(first["numFound"] / 10))
            if bar is None:
                bar = self.bar(desc, pages, leave=leave)
            else:  # second pass in the other order
                bar.reset(total=pages)
                bar.set_description_str(f"{desc + ' (2nd pass)':<26}")
            for rec in first["docs"]:
                got[_bid_number(rec)] = rec
            bar.update(1)
            failed = []
            for p in range(2, pages + 1):
                resp = self._page(status, p, day_from, day_to, sort)
                if resp is None:
                    failed.append(p)
                else:
                    for rec in resp["docs"]:
                        got[_bid_number(rec)] = rec
                self.post(bar, f"bids {len(got)}/{gem_count}" + (f", failed pages {len(failed)}" if failed else ""))
                bar.update(1)
            for i, p in enumerate(failed, 1):
                self.post(bar, f"bids {len(got)}/{gem_count}, retrying failed page {i} of {len(failed)}")
                bar.refresh()
                resp = self._page(status, p, day_from, day_to, sort)
                for rec in (resp or {}).get("docs", []):
                    got[_bid_number(rec)] = rec
            self.post(bar, f"bids {len(got)}/{gem_count}")
            if len(got) >= gem_count:
                break
        if bar is not None:
            bar.close()
        complete = gem_count is not None and len(got) >= gem_count
        self.lists.append({"list": status, "end_date": day_from if day_from == day_to else f"{day_from}..{day_to}",
                           "gem_count": gem_count, "read": len(got), "complete": complete})
        if not complete:
            log.warning("%s %s..%s: read %d of %s bids", status, day_from, day_to, len(got), gem_count)
        return got, complete

    def locate(self, bid_number: str, order: tuple[str, ...]) -> tuple[str | None, dict | None]:
        """Search the lists in `order` for this exact bid number. (None, None) = not
        in any list. Raises GemError when a request failed (never 'not found')."""
        if self.searches >= MAX_SEARCHES:
            raise _SearchLimit
        self.searches += 1
        for status in order:
            rec = self.client.find_bid(bid_number, status)
            if rec is not None:
                return status, rec
        return None, None

    def resolve(self, rows: dict[str, object], order: tuple[str, ...], ended_status: str, step: str) -> None:
        """Search bids one by one and apply what GeM says about each."""
        done = self.searched.setdefault(step, set())
        skipped = sum(bn in done for bn in rows)
        rows = [(bn, r) for bn, r in rows.items() if bn not in done]  # searched by a stopped run today
        if skipped:
            log.info("%s: %d bids were already searched today, %d left", step, skipped, len(rows))
        if not rows:
            return
        bar = self.bar(f"{step}: search", len(rows), unit="bid")
        try:
            self._resolve(rows, order, ended_status, step, bar)
        finally:
            bar.close()

    def _resolve(self, rows: list, order: tuple[str, ...], ended_status: str, step: str, bar: tqdm) -> None:
        done = self.searched[step]
        for i, (bn, row) in enumerate(rows):
            if i and i % 10 == 0:
                self.commit()  # every 10 searches: a stop loses at most 10
            self.post(bar, ", ".join(f"{k.split(': ')[-1]} {v}" for k, v in self.outcomes.items()
                                     if k.startswith(step + ":")))
            bar.update(1)
            try:
                where, rec = self.locate(bn, order)
                self._ok()
            except _SearchLimit:
                self.partial.append(f"{step}: search limit ({MAX_SEARCHES}) reached, "
                                    f"{len(rows) - i} bids left for the next run")
                break
            except GemError as e:
                self.search_failed += 1
                self._failed(f"search {bn}", e)  # bid left unchanged, searched again next night
                continue
            if where == ONGOING:
                self.save(rec)                          # still open: new end date, or same date
                self.count(f"{step}: still open")
            elif where == CANCELLED:
                self.save(rec, "cancelled")
                self.count(f"{step}: cancelled")
            elif where == ENDED:
                self.save(rec, ended_status)
                self.count(f"{step}: ended ({ended_status})")
            else:
                self.count(f"{step}: not found")
                self.alert(bn, step, "not in the ongoing, ended or cancelled list -> left unchanged",
                           status=row["status"], end_at=row["end_at"])
            done.add(bn)  # a FAILED search is not added: a resumed run searches it again
        self.commit()

    def ended_list(self, day: str, desc: str = "") -> tuple[dict, bool]:
        if day not in self._ended:
            self._ended[day] = self.read_list(ENDED, day, day, desc)
        return self._ended[day]

    # ----------------------------------------------------------------- steps
    def step_cancelled(self) -> None:
        """1A: everything cancelled with an end date from today on. 1B: past days whose count changed."""
        self.step(1, "CANCELLED")
        t = self.today
        if "1A" in self.done:
            log.info("1A cancelled (future end date): already done today, skipped")
        else:
            got, _ = self.read_list(CANCELLED, t.isoformat(), (t + timedelta(days=CANCEL_AHEAD_DAYS)).isoformat(),
                                    "1A cancelled, future")
            for rec in got.values():
                self.save(rec, "cancelled")
            self.finish("1A")
        if "1B" in self.done:
            log.info("1B cancelled (last %d days): already done today, skipped", CANCEL_LOOKBACK_DAYS)
            return
        reread = 0
        days = [(t - timedelta(days=back)).isoformat() for back in range(CANCEL_LOOKBACK_DAYS, 0, -1)]
        days_bar = self.bar(f"1B cancelled, {CANCEL_LOOKBACK_DAYS} days", len(days), unit="day")
        days_bar.update(sum(d in self.days_1b for d in days))  # handled by a stopped run today
        for day in days:
            if day in self.days_1b:
                continue
            days_bar.update(1)
            self.post(days_bar, f"end date {day}, re-read {reread} days, cancelled {len(self.changed['cancelled'])}")
            resp = self._page(CANCELLED, 1, day, day) or self._page(CANCELLED, 1, day, day)
            if resp is None:
                continue  # no count saved -> asked again next night
            complete = True
            if resp["numFound"] != db.cancel_count(self.con, day):
                reread += 1
                got, complete = self.read_list(CANCELLED, day, day, f"   end date {day}", leave=False)
                for rec in got.values():
                    self.save(rec, "cancelled")
                if complete:
                    db.save_cancel_count(self.con, day, resp["numFound"])
            if complete:  # an incomplete day is read again by a resumed run
                self.days_1b.add(day)
            self.commit()
        days_bar.close()
        self.finish("1B")
        log.info("1 CANCELLED: %d newly cancelled (%d past days re-read)", len(self.changed["cancelled"]), reread)

    def step_new(self) -> None:
        """2: newest start date first, until the start date is before self.new_since."""
        self.step(2, "NEW" + (" (Sunday: full ongoing list)" if self.full else ""))
        if "2" in self.done:
            log.info("2 new: already done today, skipped")
            return
        if self.full:
            self._full_listing()  # sync_listing resumes by itself (days read in the last 12 hours)
            self.finish("2")
            return
        # The stop point is a start date, not a page number, so the total is estimated from
        # how far back the start dates have reached (now -> new_since) and corrected on every page.
        since = datetime.fromisoformat(self.new_since)
        now = datetime.fromisoformat(db.now_ist())
        bar = self.bar("2 new bids", unit="page")
        failed, page = self.new_failed, 1
        if self.new_page:
            # resume a few pages early: new bids push the list down, so a page read before
            # is now a little further down; re-reading 3 pages costs seconds, skipping costs bids
            page = max(1, self.new_page - NEW_RESUME_MARGIN)
            log.info("2 new: continuing at page %d (stopped run saved up to page %d)", page, self.new_page)
            bar.update(page - 1)
        while page <= MAX_NEW_PAGES:
            resp = self._page(ONGOING, page, sort="Bid-Start-Date-Latest")
            bar.update(1)
            if resp is None:
                if page not in failed:
                    failed.append(page)
                page += 1
                continue
            starts = []
            for rec in resp["docs"]:
                self.save(rec)
                start = ist_iso(_one(rec.get("final_start_date_sort")))
                if start:
                    starts.append(start)
            self.new_page = max(self.new_page, page)
            self.commit()
            if starts:
                reached = datetime.fromisoformat(min(starts))
                done = (now - reached) / (now - since) if now > since else 0
                if 0.02 < done < 1:
                    bar.total = max(page + 1, round(page / done))
                self.post(bar, f"start dates reached {min(starts)[:16].replace('T', ' ')}, "
                               f"stop at {self.new_since[:16].replace('T', ' ')} | new {len(self.new)}")
            too_old = bool(starts) and min(starts) < self.new_since
            if not resp["docs"] or too_old or page * 10 >= resp["numFound"]:
                break
            page += 1
        else:
            self.alert(None, "2 new", f"stopped at the safety limit of {MAX_NEW_PAGES} pages")
        bar.total = bar.n
        bar.close()
        for p in list(failed):  # the list barely moves at night, so the page is nearly the same
            resp = self._page(ONGOING, p, sort="Bid-Start-Date-Latest")
            if resp is None:
                self.partial.append(f"2 new: page {p} could not be read")
                continue
            for rec in resp["docs"]:
                self.save(rec)
            failed.remove(p)
            self.commit()
        self.finish("2")
        log.info("2 NEW: %d new bids (%d pages read)", len(self.new), page)

    def _full_listing(self) -> None:
        """Sunday: the whole ongoing listing (sync_listing), without closing anything."""
        run_id = pipeline.sync_listing(self.s, close=False)
        r = self.con.execute("SELECT status, started_at FROM sync_runs WHERE id = ?", (run_id,)).fetchone()
        if r["status"] != "success":
            self.partial.append(f"2 new (Sunday full listing): run {run_id} was {r['status']}")
        for b in self.con.execute("SELECT bid_id FROM bids WHERE first_seen_at >= ? AND status = 'active'",
                                  (r["started_at"],)):
            self.new.add(b["bid_id"])
        for c in self.con.execute("SELECT bid_id, old_value, new_value FROM bid_changes WHERE run_id = ? "
                                  "AND field = 'end_at' AND new_value > old_value", (run_id,)):
            self.extended.setdefault(c["bid_id"], [c["old_value"], c["new_value"]])[1] = c["new_value"]
        log.info("2 NEW (full listing): %d new bids", len(self.new))

    def _ended_step(self, day: str, status: str, step: str) -> None:
        """Step 3 for one day: Bid/RA Status list -> `status`; DB bids of that day missing
        from it -> searched by number (Ongoing first: a later end date = extended)."""
        part = f"{step} {day}"
        if part in self.done:
            log.info("%s: already done today, skipped", part)
            return
        if part in self.keys:  # list read and saved by a stopped run today
            got, complete = set(self.keys[part][0]), self.keys[part][1]
            log.info("%s: ended list was already read (%d bids), skipped", part, len(got))
        else:
            recs, complete = self.ended_list(day, f"{step[0]} ended list {day}")
            if not complete:
                self.partial.append(f"{step} {day}: ended list incomplete")
            for bn, rec in recs.items():
                old = db.bid_by_number(self.con, bn)
                if old is not None and old["status"] == "cancelled":
                    continue  # GeM's cancelled list decides about cancelled bids
                self.save(rec, status)
            got = set(recs)
            self.keys[part] = [sorted(got), complete]
            self.commit()
        missing = {bn: r for bn, r in db.bids_ending_on(self.con, day, NOT_CANCELLED).items() if bn not in got}
        self.resolve(missing, (ONGOING, CANCELLED, ENDED), status, step)
        self.keys.pop(part, None)  # the bid numbers are only needed until the part is done
        self.finish(part)

    def step_closed(self) -> None:
        """3: yesterday's Bid/RA Status list -> closed; the rest of yesterday's bids -> searched."""
        self.step(3, "CLOSED + EXTENDED (yesterday)")
        # bids an older run left as 'closing' (they were in the Status list): closed now
        old = db.close_closing(self.con, self.run_id)
        if old:
            self.changed["closed"].update(old)
            self.commit()
            log.info("3 closed: %d bids still 'closing' from earlier runs -> closed", len(old))
        for day in self.ended_days:
            self._ended_step(day, "closed", "3 closed")
        log.info("3 CLOSED: %d bids closed, %d extended", len(self.changed["closed"]), len(self.extended))

    # ---------------------------------------------------------------- export
    def export(self, status: str) -> Path:
        out = self.s.export_dir / f"daily_{self.today.isoformat()}"
        out.mkdir(parents=True, exist_ok=True)
        now = db.now_ist()
        active = self.con.execute("SELECT * FROM bids_full WHERE status = 'active' AND end_at > ? "
                                  "ORDER BY end_at", (now,)).fetchall()
        _write_csv(out / "active_bids.csv", active)
        with (out / "active_bids.jsonl").open("w", encoding="utf-8") as f:
            for r in active:
                f.write(json.dumps(pipeline._decode(dict(r)), ensure_ascii=False) + "\n")
        _write_csv(out / "new_bids.csv", self._rows(self.new))
        _write_csv(out / "cancelled_bids.csv", self._rows(self.changed["cancelled"]))
        _write_closed_bids(out / "closed_bids.json", self._rows(self.changed["closed"]))
        (out / "closed_bids.csv").unlink(missing_ok=True)  # older export in a resumed run
        (out / "closing_bids.csv").unlink(missing_ok=True)  # old rule's file, no longer made
        ext = []
        for r in self._rows(self.extended):
            old, new = self.extended[r["bid_id"]]
            ext.append({"bid_number": r["bid_number"], "record_type": r["record_type"], "title": r["title"],
                        "ministry": r["ministry"], "department": r["department"], "status": r["status"],
                        "old_end_at": old, "new_end_at": new, "doc_url": r["doc_url"]})
        _write_csv(out / "extended_bids.csv", ext)
        summary = {
            "run_id": self.run_id, "resumed_from_runs": self.resumed_from,
            "first_started_at": self.first_started_at, "date": self.today.isoformat(), "status": status,
            "started_at": self.started_at, "finished_at": db.now_ist(),
            "days": {"closed": self.ended_days, "new_since": self.new_since, "sunday_full_listing": self.full},
            "counts": {"active_now": len(active), "new": len(self.new), "extended": len(self.extended),
                       "cancelled": len(self.changed["cancelled"]), "closed": len(self.changed["closed"]),
                       "added_from_ended_or_cancelled_list": len(self.added)},
            "search_outcomes": self.outcomes,
            "lists_read": self.lists,
            "requests": {"searches": self.searches, "searches_failed": self.search_failed,
                         "gem_dropped_connections": self.client.drops},
            "why_partial": self.partial,
            "alerts": self.alerts,
        }
        (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
        return out

    def _rows(self, ids) -> list:
        ids = list(ids)
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += self.con.execute(f"SELECT * FROM bids_full WHERE bid_id IN ({', '.join('?' * len(chunk))}) "
                                     f"ORDER BY end_at", chunk).fetchall()
        return rows


def _write_closed_bids(path: Path, rows: list) -> None:
    """Write a JSON array with one short summary per line."""
    fields = ("bid_number", "status", "end_at", "original_end_at", "is_extended", "title")
    tmp = path.with_suffix(".json.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write("[")
            for i, row in enumerate(rows):
                f.write(",\n  " if i else "\n  ")
                json.dump({k: row[k] for k in fields}, f, ensure_ascii=False, allow_nan=False)
            f.write("\n]\n" if rows else "]\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_csv(path: Path, rows: list) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: opens cleanly in Excel
        if not rows:
            return
        keys = list(rows[0].keys())
        w = csv.writer(f)
        w.writerow(keys)
        w.writerows([[r[k] for k in keys] for r in rows])


def run_daily(s: Settings, today: date | None = None, full: bool | None = None,
              client: GemClient | None = None, fresh: bool = False) -> int:
    """The nightly run (steps 1-4). Returns the run id; status success | partial | failed.

    Resumable: a run that stops (Ctrl+C, GeM down, power cut) saves what it finished;
    the next run on the same day continues from there. fresh=True starts over.
    """
    d = DailyRun(s, client, today, full, fresh)
    status, out, stop, completed = "failed", None, None, False
    try:
        d.plan()
        d.step_cancelled()
        d.step_new()
        d.step_closed()
        completed = True
        status = "partial" if d.partial else "success"
    except GemError as e:
        log.error("daily run FAILED: %s", e)
        stop = f"failed: {e}"
    except KeyboardInterrupt:
        status = "partial"
        stop = "stopped by the user"
        raise
    finally:
        if completed:  # every step ran: the next run starts a new day's work
            db.clear_daily_state(d.con, d.today.isoformat())
            d.con.commit()
        else:  # keep what is finished (without the stop reason): the next run continues from here
            d.commit()
            log.warning("progress saved (done: %s). Run `python -m gem_bids daily` again to continue; "
                        "`daily --fresh` starts over.", ", ".join(sorted(d.done)) or "nothing yet")
        if stop:
            d.partial.append(stop)
        d.partial = list(dict.fromkeys(d.partial))
        if hasattr(d, "ended_days"):
            d.step(4, "EXPORT")
            out = d.export(status)
        db.finish_run(d.con, d.run_id, status, new_count=len(d.new), updated_count=len(d.extended),
                      error_count=d.search_failed + len(d.alerts),
                      notes=json.dumps({"why_partial": d.partial, "export": str(out) if out else None}))
        log.info("daily run %d: %s in %s (started %s) | new=%d extended=%d cancelled=%d closed=%d "
                 "| searches=%d (failed %d) | alerts=%d | GeM dropped %d connections (retried)%s",
                 d.run_id, status, d.elapsed(), d.started_at[11:16], len(d.new), len(d.extended),
                 len(d.changed["cancelled"]), len(d.changed["closed"]), d.searches, d.search_failed,
                 len(d.alerts), d.client.drops, f"\n  files: {out}" if out else "")
        for reason in d.partial:
            log.warning("partial: %s", reason)
        d.con.close()
    return d.run_id
