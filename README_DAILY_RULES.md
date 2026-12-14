# GeM Daily Update Rules

How the GeM bid collector keeps its data correct with **one run per day**:
new bids, extended bids, closed bids and cancelled bids.

> **Status:** implemented as `python -m gem_bids daily` ([gem_bids/daily.py](gem_bids/daily.py),
> tests in [tests/test_daily.py](tests/test_daily.py)). It needs a complete base listing
> first (`python -m gem_bids list`). The older `list` / `run` commands still close a bid
> as soon as its end time passes; the daily run re-checks those bids with the ended list.

## How to run

```
python -m gem_bids daily            # the nightly run (on Sundays it reads the full list)
python -m gem_bids daily --full     # read the full ongoing list today (e.g. after a long gap)
python -m gem_bids daily --no-full  # never the full list, also not on Sunday
python -m gem_bids daily --fresh    # start today's run over instead of continuing a stopped one
```

- **Progress:** each step prints a `===== STEP n/4` line (start time, run time, counts so far)
  and a progress bar with pages done / total and the time left for that step.
- **Resume:** if a run stops (Ctrl+C, GeM down, power cut), run the same command again on
  the same day. Finished steps, lists already read and bids already searched are skipped;
  the night's change files still include what the stopped run found. Step 2 continues
  3 pages before where it stopped (the list moves down as new bids arrive).
  A run that reaches the end clears this, so the next run starts a new day's work.
  Progress is kept per date: a run stopped before midnight is not continued after midnight.

- Results: `data/exports/daily_<date>/` with `active_bids.csv` / `.jsonl` (the final
  file), `new_bids.csv`, `extended_bids.csv`, `cancelled_bids.csv`,
  `closed_bids.json` and `summary.json`.
- Exit code: 0 = success, 1 = partial (read `why_partial` in summary.json), 2 = failed.
- Settings (`.env`, optional): `GEM_DAILY_MAX_SEARCHES` (default 3000 bid-number
  searches a night), `GEM_CANCEL_LOOKBACK_DAYS` (default 60).
- Schedule with Windows Task Scheduler: daily at 1:00 AM, program `python`,
  arguments `-m gem_bids daily`, start in the project folder.
- The **first** night reads all cancelled bids of the last 60 days once (about
  30–60 min extra). Later nights only read days whose count changed.

How rule 2 of the safety rules is applied in code: a bid is closed or cancelled only
on positive evidence, either because it is in the ended / cancelled list or because a
search by its own number found it there. A bid missing from a list is never changed
because of that; it is searched one by one. An incomplete list therefore only costs
extra searches, and the run is marked `partial` so the next night repeats those days.

---

## 1. When the run happens

**Every night at 1:00 AM, once.** Expected time is 1.5–2 hours (until about 3:00 AM).

Reasons:

- No GeM bid ends between 10 PM and 9 AM (checked on 21,705 bids). At night the
  lists do not move while we read them.
- During the day bids keep ending and the list shifts while it is being read.
  In a daytime test, 488 of 4,319 bids were skipped this way.

**Order of the steps:**

```
1. CANCELLED  ->  2. NEW  ->  3. CLOSED + EXTENDED (yesterday)  ->  4. EXPORT
```

---

## 2. Bid statuses

| Status      | Meaning                                       | In the final file? |
|-------------|-----------------------------------------------|--------------------|
| `active`    | Bid is open                                   | Yes                |
| `closed`    | In yesterday's Bid/RA Status list (1 day after the end) | No       |
| `closing`   | Old rule only: older runs; closed by the next run | No             |
| `cancelled` | Cancelled by GeM / the buyer                  | No (own file)      |

---

## 3. Safety rules (apply to every step)

| # | Rule | Why |
|---|------|-----|
| 1 | **A failed request is not "bid not found".** Retry it. Never close or cancel a bid because a request failed. | GeM drops 20–33% of requests. |
| 2 | **Bids read must equal GeM's count (`numFound`).** If fewer were read, take no close / cancel decisions from that list tonight. | A partly read list makes live bids look ended. |
| 3 | **Match the exact bid number** (`b_bid_number`). | GeM search also returns similar numbers, e.g. a B bid together with its R. |
| 4 | **If a run fails, the next run starts from the last successful run.** | Missed days are covered automatically. |

---

## 4. The GeM lists used

All are the public "All Bids" page (`POST /all-bids-data`, 10 bids per page).

| List | `bidStatusType` | Used for |
|------|-----------------|----------|
| Ongoing | `ongoing_bids` | NEW, search by bid number (extended) |
| Bid/RA Status (ended bids) | `bidrastatus` | CLOSED |
| Cancelled | `cancelled_bids` | CANCELLED |

Filters available: **end date** (`byEndDate`) and **sort** (`Bid-Start-Date-Latest`,
`Bid-End-Date-Oldest`, ...). There is **no start-date filter**.

**Key fact (tested):** a bid is in exactly one of these lists at a time. If it is in
the Status list, it has ended. If a bid that should have ended is missing from the
Status list, it was extended or cancelled.

---

## 5. The rules

### Rule 1: CANCELLED (runs first)

**1A. Cancelled before the end date**

1. Open the **Cancelled** list with end date from **today to today + 365 days**.
2. Read all pages (about 91).
3. Bid is in the DB → set `cancelled` and add it to `cancelled_bids`.
4. Bid is not in the DB → still save it as `cancelled`, so the count is correct.
5. If a page fails, continue with the other pages and retry the failed page at the end.

**1B. Cancelled after the end date (during technical evaluation)**

1. For each end date in the **last 60 days**, ask GeM only for the **count**
   of cancelled bids (60 small requests).
2. Compare each count with last night's count.
3. Read the pages only for dates whose count **went up**.
4. Mark the new ones `cancelled`.

**How it works:** most cancellations happen weeks after the bid closes, while the
buyer evaluates the offers. In the test there were **907** cancelled bids with a
future end date but **6,407** with an end date in the past 30 days (about 200 a day).
Comparing counts means only the changed days are read, not 700+ pages.

**Why first:** so the later steps never treat a cancelled bid as extended or closed.

**Time:** 10–15 min

---

### Rule 2: NEW

1. Open the **Ongoing** list, sort **`Bid-Start-Date-Latest`** (newest first).
2. Read from page 1.
3. Bid not in the DB → save as **new**, status `active`.
4. Bid has a parent (`b_bid_number_parent`, an R bid made from a B bid) →
   tag it **RA** and link it to the parent.
5. Bid already in the DB → skip.
6. **Stop** at the first page where the start date is earlier than
   **00:00 of the last successful run's day** (normally: yesterday 00:00).

**How it works:**

- GeM has no start-date filter, but the list is sorted by start date, so we read
  down until the dates get too old.
- Every bid stays open at least 24 hours (shortest are RAs, 24–48 hours), so a
  daily run always sees every new bid while it is open.
- The hour 00:00–01:00 is read on two nights. This catches bids that GeM shows
  10–20 minutes late (29 such bids in the test).
- RAs with a future start date (764 in the test) are at the top of the list, so
  they are included automatically.

**Time:** 25–40 min (about 5,300 bids, 530–560 pages a day)

---

### Where extensions are caught

The user removed the separate check of bids ending **today** (12 Dec 2026). Extensions
are now caught one day after the old end date:

- **Rule 3 (yesterday):** a bid of yesterday that is missing from the Status list is
  searched; a later end date in Ongoing = extended. This covers extensions made before
  and after the end.
- **Rule 2 (new bids):** a known bid on a page that is read gets its new end date too.
- **Sunday backup:** the full Ongoing list (about 4,450 pages) instead of Rule 2.
  This catches rare late extensions and anything missed in the week.

**Trade-off:** a bid extended before its end keeps its old end date in the final file
until the next night's run.

**Evidence:** about 47% of extensions are added automatically after the bid ends, and
99% of them within 24 hours. In the 2 Dec test, 339 of 340 bids missing from the
Status list were extended and 1 was cancelled, with 0 unexplained.

---

### Rule 3: CLOSED + EXTENDED (bids that ended yesterday)

The rule set by the user (12 Dec 2026). Example: today is 12 Dec, so the end date is 11 Dec.

1. **Cancelled Bids/RA** list, end date = yesterday (about 145 bids on 11 Dec):
   **`cancelled`**. This is read in Rule 1B, which always includes yesterday.
2. **Bid/RA Status** list, end date = yesterday (about 3,871 bids, 388 pages on 11 Dec):
   **`closed`**, final. There is no `closing` wait any more.
3. Every DB bid of yesterday that is in **neither** list is searched by its number,
   **Ongoing first**:

| Search result | Action |
|---------------|--------|
| In Ongoing with a later end date | **Extended**: save the new date, add to `extended_bids`, keep `active` |
| In the Cancelled list | **Cancelled** |
| In the Status list | **`closed`** (it was only skipped while reading) |
| Not found anywhere | Unchanged, plus an alert for a manual check |
| The search failed (GeM dropped it) | Unchanged; searched again next night |

A bid in the Status list but not in the DB is added as `closed` (it was missed before).

**Expected numbers (11 Dec):** about 5,000 DB bids − 3,871 closed − 145 cancelled =
**about 1,000–1,200 searches**, most of them extended (2 Dec test: 339 of 340 bids
missing from the Status list were extended).

**Trade-off:** a bid extended *after* it was closed (rare: some bids leave the Status
list a day later) stays `closed` until the **Sunday full listing** finds it in Ongoing
and reopens it as `active`. Bids left as `closing` by older runs are closed once.

**Time:** list about 20–45 min, searches about 1–3 hours (depends on GeM's drops)

---

### Rule 4: EXPORT

1. **Final file (main data for the LEAP website):** only bids with status `active`
   **and** an end date still in the future.
2. Files for the night's changes:
   - `new_bids`: added tonight
   - `extended_bids`: old end date → new end date
   - `cancelled_bids`: cancelled tonight
   - `closed_bids.json` contains a JSON array with one bid per line. Each bid has
     six fields (`bid_number`, `status`, `end_at`, `original_end_at`, `is_extended`,
     `title`). If no bids closed, the file contains `[]`.
3. **Run summary:** counts per status, pages read vs GeM's count, failed requests, alerts.

**How it works:** the final file holds only bids that can still be bid on, and the
change files show exactly what changed. The summary shows whether the night's run
can be trusted.

**Time:** about 1 min

---

## 6. Time summary

| Step | Time |
|------|------|
| 1. CANCELLED | 10–15 min |
| 2. NEW | 25–40 min |
| 3. CLOSED + EXTENDED (yesterday) | about 1–3 hours (1,000+ searches) |
| 4. EXPORT | about 1 min |
| **Mon–Sat total** | **about 1.5–2 hours** |
| **Sunday** (full list replaces Rule 2) | **about 3–4 hours** |

For comparison: reading the full list every day took about 6 hours.

## 7. When each change is detected

| Change | Detected | Can it be missed? |
|--------|----------|-------------------|
| New bid | Next night (max 24 h) | No |
| Extended before the end | Next night after the old end date | No |
| Extended after the end | Next night | Only if it happens after the bid was closed: then the Sunday full listing |
| Closed | 1 day after the end | No |
| Cancelled (any time) | Next night | No |

---

## 8. Evidence (read-only tests on the GeM website, 3 Dec 2026)

| Test | Result |
|------|--------|
| Status list for 2 Dec complete? | GeM count 2,710, read 2,710 unique, all with end date 2 Dec |
| 1,622 DB bids due on 2 Dec: where did they go? | 1,282 in the Status list; of the 340 missing, 339 extended and 1 cancelled, 0 unexplained |
| Bid in both Status and Ongoing lists? | 0 of 25 extended bids and 0 of 40 Status-list bids |
| Bids ending today, missing from the Ongoing list | 19: 9 extended, 1 cancelled, 9 skipped by daytime list shift (found by search) |
| NEW list read twice, 1 hour apart | 29 bids shown 10–20 min late; covered by the overlap in Rule 2 |
| Cancelled bids by end date | 907 future end date, 6,407 end date in the last 30 days |
| Bid durations | No bid shorter than 24 hours |
| Bid end times | No bid ends between 10 PM and 9 AM |
| Failed / dropped requests | 21% (night) to 33% (midday) |

**Not tested yet:** the count method in Rule 1B and the Sunday backup. Check both
against GeM during the first nights after the code is built.

---

## 9. Before these rules can run

1. **Complete the base data once** with `python -m gem_bids list` (about 2–3 hours,
   at night). The daily rules assume the DB already holds all ongoing bids.
2. **Set `GEM_MAX_RETRIES=8` in `.env`**, so one page that keeps failing does not
   stop the whole run.
3. **Build `python -m gem_bids daily`** and schedule it with Windows Task Scheduler
   at 1:00 AM.
