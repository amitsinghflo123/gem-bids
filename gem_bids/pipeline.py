"""Sync jobs: listing -> database, documents -> disk + parsed fields, exports."""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import logging
import math
import re
import threading
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pymupdf
from tqdm import tqdm

from . import db, schema
from .client import GemClient, GemError, NotAFileError, RateLimiter
from .config import Settings
from .corrigendum import parse_corrigenda
from .normalize import ValidationError, normalize
from .pdf_parser import EMAIL_RE, column_for, english_text, parse_pdf

log = logging.getLogger(__name__)

# A listing run counts as COMPLETE (allowed to close unseen bids) only if we
# collected at least this share of what GeM reported. The list moves while we
# crawl (bids close / get published), so 100% is not realistic.
COMPLETE_THRESHOLD = 0.99

# Within one end-date day thousands of bids share the same end time, so GeM's
# end-date sort pages through them in an unstable order: some bids repeat on
# several pages and others are never shown (~15% missing on busy days).
# Start times are nearly unique, so sort by them; a day that still comes up
# short is read once more in the opposite order.
DAY_SORTS = ("Bid-Start-Date-Latest", "Bid-Start-Date-Oldest")

# A day whose pages keep failing (GeM drops many connections) does not stop the run:
# it is skipped and read again at the end. Only this many failed days IN A ROW mean
# GeM is really down, and then the run stops.
MAX_FAILED_DAYS_IN_A_ROW = 3


# -------------------------------------------------------------------- listing
def _bar(items, desc: str, unit: str):
    """Progress bar with ETA around a list (hidden automatically when not in a terminal)."""
    return tqdm(items, desc=desc, unit=unit, dynamic_ncols=True, disable=None)


def _fetch_parallel(s: Settings, items: list, fetch, desc: str, unit: str):
    """Run `fetch(client, item)` for every item with GEM_WORKERS threads and yield
    (item, result, error) in the MAIN thread as answers arrive.

    Safety rules:
      * workers only talk to GeM; every file write, database write and PDF parse
        happens in the caller (main thread), exactly like the one-at-a-time version
      * all workers share one RateLimiter: a fixed GEM_MAX_REQUESTS_PER_SEC in
        total; errors are retried with a pause but never lower the speed
      * at most workers * 4 requests are queued, so memory stays small and Ctrl+C
        only cancels a handful of not-yet-started requests (they are redone next run)
    """
    rate = s.max_requests_per_sec
    limiter = RateLimiter(rate, min_rate=rate)  # fixed speed: never slow down on errors
    local = threading.local()

    def call(item):
        client = getattr(local, "client", None)
        if client is None:  # one HTTP session per worker thread
            client = local.client = GemClient(s, limiter)
        try:
            return item, fetch(client, item), None
        except GemError as e:
            return item, None, e

    bar = tqdm(total=len(items), desc=desc, unit=unit, dynamic_ncols=True, disable=None)
    pool = ThreadPoolExecutor(max_workers=s.workers, thread_name_prefix="gem")
    queue = iter(items)
    pending: set = set()
    try:
        while True:
            while len(pending) < s.workers * 4:
                nxt = next(queue, _DONE)
                if nxt is _DONE:
                    break
                pending.add(pool.submit(call, nxt))
            if not pending:
                break
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                bar.update(1)
                yield fut.result()
    finally:
        bar.close()
        for fut in pending:
            fut.cancel()
        pool.shutdown(wait=False, cancel_futures=True)


_DONE = object()


def sync_listing(s: Settings, days: int | None = None, max_pages: int | None = None,
                 from_day: int = 0, fresh: bool = False, close: bool = True) -> int:
    """Crawl ongoing bids, one bid-end-date day at a time. Returns run id.

    Resumable: a day whose pages were all read within GEM_LISTING_RESUME_HOURS is
    skipped, so after Ctrl+C the next run continues with the remaining days
    (`fresh=True` re-reads everything).
    A day that keeps failing is skipped and read again at the end; if it still
    fails, the run is 'partial' and closes nothing (unseen bids may be on that day).
    max_pages limits the total number of listing pages (for test runs); a
    limited run is never treated as complete, so it never closes any bid.
    from_day skips the first N days (test runs: sample bids that close later).
    close=False: only read and save, never change a status to closed / unlisted
    (the daily run's Sunday sweep: there the ended list decides what is closed).
    """
    con = db.connect(s.db_path)
    client = GemClient(s)
    run_id = db.start_run(con, "listing")
    days = min(days or s.max_days_ahead, 365)
    run_start = db.now_ist()
    resume_since = run_start if fresh else \
        (datetime.now(db.IST) - timedelta(hours=s.listing_resume_hours)).replace(microsecond=0).isoformat()
    done_days = db.completed_days(con, resume_since)
    seen: set[int] = set()
    seen_since = run_start          # bids not seen since then -> closed / unlisted
    new = updated = errors = pages_done = skipped_days = skipped_bids = 0
    expected_total: int | None = None
    status = "failed"
    bar = None
    day_found: dict[str, int] = {}  # GeM's count per day read in this run (counted once)
    failed_days: list[str] = []      # days that still failed after their second try
    slices_total = 0

    def read_day(day: str) -> None:
        """Read every page of one end-date day; raises GemError if GeM keeps failing."""
        nonlocal new, updated, errors, pages_done, slices_total
        day_done, day_ids = False, set()
        for sort in DAY_SORTS:
            page, day_done = 1, False
            while True:
                resp = client.list_bids(page, day, day, sort=sort)
                if resp["docs"]:
                    pages_done += 1  # empty days (Sundays, holidays) don't use up --max-pages
                if day not in day_found:
                    day_found[day] = resp["numFound"]
                    slices_total += resp["numFound"]
                added = 0
                for rec in resp["docs"]:
                    try:
                        row = normalize(rec)
                    except ValidationError as e:
                        errors += 1
                        log.warning("skipped invalid record: %s", e)
                        continue
                    day_ids.add(row["bid_id"])
                    if row["bid_id"] in seen:
                        continue
                    seen.add(row["bid_id"])
                    added += 1
                    result = db.upsert_bid(con, row, run_id)
                    new += result == "new"
                    updated += result == "updated"
                con.commit()
                bar.update(min(added, max(0, bar.total - bar.n)))
                if not resp["docs"] or page * 10 >= resp["numFound"]:
                    day_done = True
                    break
                if max_pages and pages_done >= max_pages:
                    break
                page += 1
            if not day_done or len(day_ids) >= day_found[day]:
                break
            log.info("end date %s: %d of %d bids after one pass, reading it again in another order",
                     day, len(day_ids), day_found[day])
        if day_done:
            db.mark_day_complete(con, day, day_found[day])
            con.commit()

    try:
        expected_total = client.list_bids(1)["numFound"]
        log.info("GeM reports %d ongoing bids/RAs", expected_total)
        target = min(expected_total, max_pages * 10) if max_pages else expected_total
        bar = tqdm(total=target, desc="Listing   ", unit="bid", dynamic_ncols=True, disable=None)
        today = date.today()
        retry_later: list[str] = []
        fails_in_a_row = 0
        for offset in range(from_day, days + 1):
            if max_pages and pages_done >= max_pages:
                break
            if slices_total >= expected_total and offset > 0:
                break  # every bid GeM reported is accounted for
            day = (today + timedelta(days=offset)).isoformat()
            if day in done_days:  # finished in an earlier (paused) run -> skip
                completed_at, found = done_days[day]
                skipped_days += 1
                skipped_bids += found
                slices_total += found
                seen_since = min(seen_since, completed_at)
                bar.update(min(found, max(0, bar.total - bar.n)))
                continue
            bar.set_postfix_str(f"end date {day}")
            try:
                read_day(day)
                fails_in_a_row = 0
            except GemError as e:
                fails_in_a_row += 1
                if fails_in_a_row >= MAX_FAILED_DAYS_IN_A_ROW:
                    raise GemError(f"{fails_in_a_row} end-date days in a row failed, GeM seems down "
                                   f"(last: {e})") from e
                log.warning("end date %s: GeM kept failing (%s) -> skipped for now, read again at the end",
                            day, e)
                retry_later.append(day)
                client.csrf = None  # next request starts a fresh GeM session
        for day in retry_later:  # second chance for days that failed
            if max_pages and pages_done >= max_pages:
                break
            bar.set_postfix_str(f"end date {day} (2nd try)")
            try:
                read_day(day)
                log.info("end date %s: read completely on the second try", day)
            except GemError as e:
                failed_days.append(day)
                client.csrf = None
                log.warning("end date %s: still failing (%s) -> run is partial, nothing will be closed",
                            day, e)
        bar.close()
        if skipped_days:
            log.info("resumed: %d days (%d bids) were already read in the last %d h and were skipped",
                     skipped_days, skipped_bids, s.listing_resume_hours)

        collected = len(seen) + skipped_bids
        # a day that could not be read may hold bids that are still open -> never "complete"
        complete = (not max_pages and not from_day and not failed_days
                    and collected >= COMPLETE_THRESHOLD * expected_total)
        if complete:
            if close:
                closed, unlisted = db.close_unseen(con, run_id, seen_since)
                log.info("complete listing: %d bids closed, %d unlisted (removed before end date)",
                         closed, unlisted)
            status = "success"
        else:
            status = "partial"
            if not max_pages and not from_day:
                log.warning("partial listing: %d of %d bids%s -> statuses of unseen bids left unchanged",
                            collected, expected_total,
                            f", {len(failed_days)} days could not be read ({', '.join(failed_days)})"
                            if failed_days else "")
    except GemError as e:
        log.error("listing sync FAILED: %s", e)
        status = "failed"
    except KeyboardInterrupt:
        status = "partial"
        log.warning("listing paused: finished days are saved, run again to continue")
        raise
    finally:
        if bar is not None:
            bar.close()
        if status == "failed":
            # nothing (or almost nothing) was read, so end dates were not refreshed:
            # closing by the old end date would close bids that were extended
            log.warning("listing failed -> no bids closed by end date this time")
        elif close:
            expired = db.close_expired(con)
            if expired:
                log.info("%d bids passed their end date -> closed", expired)
        db.finish_run(con, run_id, status, expected_total=expected_total, collected=len(seen) + skipped_bids,
                      new_count=new, updated_count=updated, error_count=errors,
                      notes=f"pages={pages_done} skipped_days={skipped_days} failed_days={len(failed_days)} "
                            f"dropped={client.drops}")
        log.info("listing run %d: %s | expected=%s read=%d skipped(resume)=%d new=%d updated=%d invalid=%d "
                 "| GeM dropped %d connections (retried)",
                 run_id, status, expected_total, len(seen), skipped_bids, new, updated, errors, client.drops)
        con.close()
    return run_id


# ------------------------------------------------------------------ documents
def _pdf_file(s: Settings, kind: str, doc_id: int) -> Path:
    p = s.pdf_dir / kind / str(doc_id // 10000) / f"{doc_id}.pdf"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def sync_corrigenda(s: Settings, limit: int | None = None) -> int:
    """Read GeM's corrigendum list for open bids (new, changed, or not checked for
    GEM_CORRIGENDUM_RECHECK_DAYS). Corrigendum PDFs are queued for `docs`."""
    con = db.connect(s.db_path)
    run_id = db.start_run(con, "corrigenda")
    todo = db.bids_needing_corrigendum_check(con, s.corrigendum_recheck_days, limit,
                                             s.corrigendum_daily_budget)
    must = sum(1 for b in todo if b["must"])
    log.info("%d bids to check for corrigenda (%d visibly changed, %d from the budget of %d)",
             len(todo), must, len(todo) - must, s.corrigendum_daily_budget)
    with_corr = failed = 0
    status = "failed"
    try:
        fetch = lambda client, b: client.corrigendum_html(b["bid_id"])
        for b, page, err in _fetch_parallel(s, todo, fetch, "Corrigenda", "bid"):
            if err:
                failed += 1  # not marked as checked -> tried again next run
                log.warning("corrigendum check failed %s: %s", b["bid_number"], err)
                continue
            items = parse_corrigenda(page)
            db.save_corrigenda(con, b["bid_id"], items)
            con.commit()
            with_corr += bool(items)
        status = "success" if failed == 0 else "partial"
    except KeyboardInterrupt:
        status = "partial"
        log.warning("paused: corrigenda checked so far are saved, run again to continue")
        raise
    finally:
        db.finish_run(con, run_id, status, expected_total=len(todo), collected=len(todo) - failed,
                      error_count=failed, notes=f"with_corrigenda={with_corr}")
        log.info("corrigenda run %d: %s | checked=%d with_corrigenda=%d failed=%d",
                 run_id, status, len(todo) - failed, with_corr, failed)
        con.close()
    return run_id


def sync_documents(s: Settings, limit: int | None = None) -> int:
    """Download (and immediately parse) bid / RA PDFs that are missing or stale."""
    con = db.connect(s.db_path)
    run_id = db.start_run(con, "documents")
    todo = db.pending_documents(con, limit)
    log.info("%d documents to download", len(todo))
    ok = failed = parse_failed = 0
    status = "failed"
    try:
        fetch = lambda client, d: client.download_pdf(d["path"])
        for d, data, err in _fetch_parallel(s, todo, fetch, "PDFs      ", "pdf"):
            if err:
                failed += 1
                db.save_download_error(con, d["path"], str(err))
                con.commit()
                log.warning("download failed %s: %s", d["path"], err)
                continue
            target = _pdf_file(s, d["kind"], d["gem_doc_id"])
            tmp = target.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(target)  # atomic: never leaves half-written PDFs
            db.save_download(con, d["path"], str(target.relative_to(s.data_dir)),
                             hashlib.sha256(data).hexdigest(), len(data))
            ok += 1
            try:
                db.save_parse(con, d["path"], parse_pdf(data, s.strip_emails))
            except Exception as e:  # a bad PDF must not stop the run
                parse_failed += 1
                db.save_parse(con, d["path"], None, f"{type(e).__name__}: {e}")
                log.warning("parse failed %s: %s", d["path"], e)
            con.commit()
        status = "success" if failed == 0 else "partial"
    except KeyboardInterrupt:
        status = "partial"
        log.warning("interrupted; progress so far is saved, re-run to continue")
        raise
    finally:
        db.finish_run(con, run_id, status, expected_total=len(todo), collected=ok,
                      error_count=failed + parse_failed,
                      notes=f"download_failed={failed} parse_failed={parse_failed}")
        log.info("documents run %d: %s | downloaded=%d failed=%d parse_failed=%d",
                 run_id, status, ok, failed, parse_failed)
        con.close()
    return run_id


EXT = {"application/pdf": ".pdf", "application/zip": ".zip", "application/msword": ".doc",
       "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
       "application/vnd.ms-excel": ".xls",
       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
       "image/jpeg": ".jpg", "image/png": ".png"}


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _docx_text(data: bytes) -> str | None:
    """Plain text of a Word .docx (paragraphs -> lines), or None if it is not one.
    Uses only the standard library: a .docx is a ZIP holding word/document.xml."""
    if not data.startswith(b"PK"):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
    except (zipfile.BadZipFile, KeyError):
        return None
    xml = re.sub(r"</w:p>|<w:br[^>]*/>|<w:tab[^>]*/>", "\n", xml)
    text = html.unescape(re.sub(r"<[^>]+>", "", xml))
    return "\n".join(l.strip() for l in text.splitlines() if l.strip())


def _attachment_text(data: bytes, ctype: str, strip_emails: bool) -> tuple[str, int | None, str, str | None]:
    """-> (content_type, pages, text_status, text) for a downloaded attachment.
    PDF and Word (.docx) text is extracted; scanned PDFs give text_status 'no_text'."""
    pages, text_status, text = None, "not_pdf", None
    docx_text = _docx_text(data)
    if data.startswith(b"%PDF"):
        ctype = "application/pdf"
        try:
            with pymupdf.open(stream=data, filetype="pdf") as d:
                pages = d.page_count
                text = "\n".join(pg.get_text() for pg in d).strip()
            text_status = "ok" if len(text) > 50 else "no_text"
        except Exception as e:
            text_status = f"unreadable: {type(e).__name__}"
    elif docx_text is not None:
        ctype, text = DOCX, docx_text
        text_status = "ok" if len(text) > 50 else "no_text"
    if strip_emails and text:
        text = EMAIL_RE.sub("[email removed]", text)
    return ctype, pages, text_status, text or None


def sync_attachments(s: Settings, limit: int | None = None) -> int:
    """Download files the bid PDFs link to (buyer ATC, specification, BOQ files)
    and extract their text. Scanned (image-only) PDFs are marked 'no_text'."""
    con = db.connect(s.db_path)
    run_id = db.start_run(con, "attachments")
    todo = db.pending_attachments(con, limit)
    log.info("%d attachments to download", len(todo))
    ok = failed = skipped = 0
    status = "failed"
    try:
        fetch = lambda client, a: client.download_file(a["url"])
        for a, got, err in _fetch_parallel(s, todo, fetch, "Attachments", "file"):
            if isinstance(err, NotAFileError):
                skipped += 1
                db.save_attachment_error(con, a["url"], str(err), permanent=True)
                con.commit()
                log.info("not a file, skipped: %s", a["url"][:120])
                continue
            if err:
                failed += 1
                db.save_attachment_error(con, a["url"], str(err))
                con.commit()
                log.warning("attachment failed %s: %s", a["url"][:120], err)
                continue
            data, ctype = got
            ctype, pages, text_status, text = _attachment_text(data, ctype, s.strip_emails)
            ext = EXT.get(ctype) or (Path(urlparse(a["url"]).path).suffix.lower()[:6] or ".bin")
            sha = hashlib.sha256(data).hexdigest()
            target = s.attachment_dir / sha[:2] / f"{sha}{ext}"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                tmp = target.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(target)
            db.save_attachment(con, a["url"], str(target.relative_to(s.data_dir)), ctype, sha,
                               len(data), pages, text_status, text or None)
            con.commit()
            ok += 1
        status = "success" if failed == 0 else "partial"
    finally:
        db.finish_run(con, run_id, status, expected_total=len(todo), collected=ok, error_count=failed,
                      notes=f"not_a_file={skipped}")
        log.info("attachments run %d: %s | downloaded=%d not_a_file=%d failed=%d",
                 run_id, status, ok, skipped, failed)
        con.close()
    return run_id


def reparse(s: Settings, all_docs: bool = False) -> None:
    """Re-run the parser on PDFs already on disk (after improving the parser)."""
    con = db.connect(s.db_path)
    rows = db.documents_to_reparse(con, all_docs)
    log.info("re-parsing %d documents", len(rows))
    bad = 0
    for i, r in enumerate(_bar(rows, "Re-parse  ", "pdf"), 1):
        try:
            data = (s.data_dir / r["file_path"]).read_bytes()
            db.save_parse(con, r["path"], parse_pdf(data, s.strip_emails))
        except Exception as e:
            bad += 1
            db.save_parse(con, r["path"], None, f"{type(e).__name__}: {e}")
        if i % 200 == 0:
            con.commit()
    con.commit()
    log.info("re-parse finished: %d ok, %d failed", len(rows) - bad, bad)

    # attachments already on disk: read their text again from disk (nothing is
    # downloaded). Normally only those without text; with --all every one, so a
    # settings change such as GEM_STRIP_EMAILS also reaches attachment text.
    sql = "SELECT url, file_path, content_type FROM attachments WHERE download_status = 'ok' AND file_path IS NOT NULL"
    if not all_docs:
        sql += " AND (text_status IS NULL OR text_status NOT IN ('ok', 'no_text'))"
    att = con.execute(sql).fetchall()
    fixed = 0
    for a in att:
        path = s.data_dir / a["file_path"]
        if not path.exists():
            continue
        ctype, pages, status, text = _attachment_text(path.read_bytes(), a["content_type"] or "", s.strip_emails)
        con.execute("UPDATE attachments SET content_type=?, page_count=?, text_status=?, full_text=? WHERE url=?",
                    (ctype, pages, status, text, a["url"]))
        fixed += status == "ok"
    con.commit()
    con.close()
    if att:
        log.info("attachments re-read from disk: %d checked, %d now have text", len(att), fixed)


# --------------------------------------------------------------------- export
JSON_COLS = schema.JSON_COLUMNS


def _decode(row: dict) -> dict:
    for k in JSON_COLS:
        if isinstance(row.get(k), str):
            row[k] = json.loads(row[k])
    return row


def export(s: Settings, fmt: str = "jsonl", active_only: bool = True) -> Path:
    """One row per bid (listing + key PDF fields) as JSONL or CSV."""
    con = db.connect(s.db_path)
    where = "WHERE status = 'active'" if active_only else ""
    rows = con.execute(f"SELECT * FROM bids_full {where} ORDER BY end_at").fetchall()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = s.export_dir / f"gem_bids_{'active' if active_only else 'all'}_{stamp}.{fmt}"
    cols = rows[0].keys() if rows else []
    if fmt == "csv":
        with out.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: opens cleanly in Excel
            w = csv.writer(f)
            w.writerow(cols)
            w.writerows([list(r) for r in rows])
    else:
        with out.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(_decode(dict(r)), ensure_ascii=False) + "\n")
    con.close()
    log.info("exported %d bids -> %s", len(rows), out)
    return out


def _dates_note(listing: dict) -> str | None:
    """Plain-language explanation when the PDF's dates are not the current ones."""
    if listing.get("is_extended"):
        n = listing.get("extension_count")
        how = f" by {n} corrigend{'um' if n == 1 else 'a'}" if n else " (corrigenda not read yet)"
        return (f"Bid extended{how}: the bid PDF still shows the original end date "
                f"{listing.get('original_end_at')}; the current end date is {listing.get('end_at')}"
                + (f" and opening {listing.get('opening_at')}." if listing.get("opening_at") else "."))
    return None


def _flatten(section: str, kv: dict, group: str = ""):
    """Yield (section, group, label, value); spec groups are one level deeper."""
    for label, value in kv.items():
        if isinstance(value, dict):
            yield from _flatten(section, value, label)
        else:
            yield section, group, label, value


def export_structured(s: Settings, active_only: bool = True) -> Path:
    """Everything, structure-wise, into data/exports/structured_<time>/:

    bids.jsonl           one nested object per bid: listing data + each PDF's
                         sections, paragraphs, tables, links and attachments
    pdf_fields_long.csv  one row per PDF field: bid, document, section, group, label, value
    bids/<bid>.json      the same record per bid, one readable file each,
                         named by bid number: bids/GEM_2026_B_7934877.json
    pdf_text_long.csv    one row per paragraph: terms & conditions, notes, disclaimers
    pdf_tables_long.csv  one row per table cell (consignees / delivery places, schedules)
    attachments.csv      one row per linked file (buyer ATC, spec, BOQ) with its text
    """
    con = db.connect(s.db_path)
    where = "WHERE status = 'active'" if active_only else ""
    bids = con.execute(f"SELECT * FROM bids_full {where} ORDER BY end_at").fetchall()
    out = s.export_dir / f"structured_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    doc_cols = ("path, kind, url, file_path, download_status, parse_status, page_count, doc_number, "
                "doc_dated, fields_json, tables_json, texts_json, links_json")
    # The PDF's raw text stays in the database (used by `coverage` and `reparse`)
    # but is never exported: it only repeats sections / texts / tables.
    paths = {r["bid_id"]: (r["doc_path"], r["parent_doc_path"])
             for r in con.execute("SELECT bid_id, doc_path, parent_doc_path FROM bids")}

    def load(v):
        return json.loads(v) if v else None

    def load_doc(path: str | None) -> dict | None:
        if not path:
            return None
        d = con.execute(f"SELECT {doc_cols} FROM documents WHERE path = ?", (path,)).fetchone()
        if d is None:
            return None
        atts = con.execute(
            "SELECT url, link_text, download_status, file_path, content_type, page_count, text_status, "
            "full_text AS text FROM attachments WHERE document_path = ?", (path,)).fetchall()
        return {
            "document_number": d["doc_number"], "dated": d["doc_dated"], "kind": d["kind"],
            "url": d["url"], "file": d["file_path"], "download_status": d["download_status"],
            "parse_status": d["parse_status"], "pages": d["page_count"],
            "sections": load(d["fields_json"]), "texts": load(d["texts_json"]),
            "tables": load(d["tables_json"]), "links": load(d["links_json"]),
            "attachments": [dict(a) for a in atts],  # "text" = content of the linked file
        }

    n = {"fields": 0, "paras": 0, "cells": 0, "atts": 0}
    names = {"f": "pdf_fields_long.csv", "x": "pdf_text_long.csv", "t": "pdf_tables_long.csv",
             "a": "attachments.csv"}
    files = {k: (out / name).open("w", newline="", encoding="utf-8-sig") for k, name in names.items()}
    try:
        wf, wx, wt, wa = (csv.writer(files[k]) for k in "fxta")
        wf.writerow(["bid_number", "document", "document_number", "section", "group", "label", "value"])
        wx.writerow(["bid_number", "document", "document_number", "section", "paragraph_no", "text"])
        wt.writerow(["bid_number", "document", "document_number", "table_no", "table_section",
                     "row_no", "column", "value"])
        wa.writerow(["bid_number", "document", "link_text", "url", "download_status", "file",
                     "content_type", "pages", "text_status", "text"])
        per_bid = out / "bids"
        per_bid.mkdir(exist_ok=True)
        with (out / "bids.jsonl").open("w", encoding="utf-8") as fj:
            for b in bids:
                own_path, parent_path = paths.get(b["bid_id"], (None, None))
                docs = {"document": load_doc(own_path), "parent_bid_document": load_doc(parent_path)}
                listing = _decode({k: b[k] for k in b.keys() if k not in ("doc_file", "parent_doc_file")})
                corr = [dict(c) for c in con.execute(
                    "SELECT modified_on, change, new_end_at, new_opening_at, auto_extension, doc_path, text "
                    "FROM corrigenda WHERE bid_id = ? ORDER BY modified_on DESC", (b["bid_id"],))]
                for c in corr:  # amendment PDFs: parsed like the bid document
                    c["document"] = load_doc(c.pop("doc_path"))
                record = {"listing": listing, "dates_note": _dates_note(listing), **docs, "corrigenda": corr}
                fj.write(json.dumps(record, ensure_ascii=False) + "\n")
                # the same record as its own readable file: bids/GEM_2026_B_7934877.json
                one = per_bid / (b["bid_number"].replace("/", "_") + ".json")
                one.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

                for role, d in docs.items():
                    if not d:
                        continue
                    num = d["document_number"]
                    for section, kv in (d["sections"] or {}).items():
                        for sec, grp, label, value in _flatten(section, kv):
                            wf.writerow([b["bid_number"], role, num, sec, grp, label, value])
                            n["fields"] += 1
                    for section, paras in (d["texts"] or {}).items():
                        for i, para in enumerate(paras, 1):
                            wx.writerow([b["bid_number"], role, num, section, i, para])
                            n["paras"] += 1
                    for ti, t in enumerate(d["tables"] or [], 1):
                        for ri, row in enumerate(t["rows"], 1):
                            for col, value in zip(t["headers"], row):
                                if value:
                                    wt.writerow([b["bid_number"], role, num, ti, t["section"], ri, col, value])
                                    n["cells"] += 1
                    for a in d["attachments"]:
                        wa.writerow([b["bid_number"], role, a["link_text"], a["url"], a["download_status"],
                                     a["file_path"], a["content_type"], a["page_count"], a["text_status"],
                                     a["text"]])
                        n["atts"] += 1
    finally:
        for f in files.values():
            f.close()
    con.close()
    log.info("structured export: %d bids, %d fields, %d paragraphs, %d table cells, %d attachments -> %s",
             len(bids), n["fields"], n["paras"], n["cells"], n["atts"], out)
    return out


# ------------------------------------------------------------ schema tools
def describe_columns() -> str:
    """The predefined columns (gem_bids/schema.py), grouped, for reading."""
    lines, group = [], None
    for c in schema.COLUMNS:
        if c.group != group:
            group = c.group
            lines.append(f"\n[{group}]")
        src = "computed in code" if c.type == "computed" else " | ".join(c.labels)
        where = f"  (section: {c.section})" if c.section else ""
        lines.append(f"  {c.name:<28} {c.type:<11} {c.description}")
        lines.append(f"  {'':<28} {'':<11} <- {src}{where}")
    return "\n".join(lines)


WORD_RE = re.compile(r"[A-Za-z]{3,}")
NOISE_LINE_RE = re.compile(r"^(\d+\s*/\s*\d+|.*(Bid|RA)\s*Number\s*:.*|Dated\s*:.*|.*Thank You.*|"
                           r"Powered by TCPDF.*)$", re.I)


def extraction_coverage(s: Settings, threshold: float = 0.95) -> Path:
    """How much of each PDF's English text ended up in the structured output.

    A PDF line counts as captured when >= 80% of its words (3+ letters) appear in
    the document's sections, paragraphs or tables. Writes one row per document
    with the share captured and up to 5 lines that were not.
    """
    con = db.connect(s.db_path)
    out = s.export_dir / "extraction_coverage.csv"
    rows_out, low = [], 0
    for d in con.execute("SELECT path, doc_number, page_count, full_text, fields_json, texts_json, tables_json "
                         "FROM documents WHERE parse_status = 'ok'"):
        captured = " ".join(x or "" for x in (d["fields_json"], d["texts_json"], d["tables_json"]))
        have = {w.lower() for w in WORD_RE.findall(captured)}
        total = hit = 0
        missing: list[str] = []
        for line in (d["full_text"] or "").splitlines():
            eng = english_text(line)
            words = [w.lower() for w in WORD_RE.findall(eng)]
            if len(words) < 2 or NOISE_LINE_RE.match(eng) or "[email removed]" in eng:
                continue
            total += 1
            if sum(w in have for w in words) >= 0.8 * len(words):
                hit += 1
            elif len(missing) < 5:
                missing.append(eng[:150])
        share = hit / total if total else 1.0
        low += share < threshold
        rows_out.append([d["doc_number"], d["path"], d["page_count"], total, hit, round(share * 100, 1),
                         " | ".join(missing)])
    con.close()
    rows_out.sort(key=lambda r: r[5])
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["document_number", "document", "pages", "text_lines", "captured_lines",
                    "captured_pct", "examples_not_captured"])
        w.writerows(rows_out)
    avg = sum(r[5] for r in rows_out) / len(rows_out) if rows_out else 0
    log.info("coverage: %d documents, average %.1f%% of text lines captured, %d below %.0f%% -> %s",
             len(rows_out), avg, low, threshold * 100, out)
    return out


def label_coverage(s: Settings) -> Path:
    """Every label seen in parsed PDFs, how many documents have it, and which
    predefined column it maps to (empty = not mapped yet -> add it to schema.py)."""
    con = db.connect(s.db_path)
    seen: dict[tuple[str, str], dict] = {}
    for (fj,) in con.execute("SELECT fields_json FROM documents WHERE parse_status = 'ok'"):
        for section, kv in (json.loads(fj) if fj else {}).items():
            for label, value in kv.items():
                if isinstance(value, dict):
                    continue  # specification groups: product specific, kept in sections
                sec = section if section in ("Bid Details", "EMD Detail", "ePBG Detail", "RA Details",
                                             "MII Purchase Preference", "MSE Purchase Preference") else "(item / other)"
                row = seen.setdefault((sec, label), {"docs": 0, "example": value, "section_real": section})
                row["docs"] += 1
    con.close()
    out = s.export_dir / "label_coverage.csv"
    rows = sorted(seen.items(), key=lambda kv: -kv[1]["docs"])
    mapped = 0
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["section", "label", "documents", "mapped_to_column", "example_value"])
        for (sec, label), r in rows:
            col = column_for(r["section_real"], label)
            mapped += bool(col)
            w.writerow([sec, label, r["docs"], col.name if col else "", str(r["example"])[:200]])
    log.info("%d distinct labels, %d mapped to a column, %d not mapped -> %s",
             len(rows), mapped, len(rows) - mapped, out)
    return out


# ---------------------------------------------------------------------- stats
def stats(s: Settings) -> str:
    con = db.connect(s.db_path)
    q = lambda sql: con.execute(sql).fetchall()
    lines = ["Bids by status:"]
    lines += [f"  {r[0]:<10} {r[1]:>7}" for r in q("SELECT status, COUNT(*) FROM bids GROUP BY status")]
    lines.append("Documents by download status:")
    lines += [f"  {r[0]:<10} {r[1]:>7}" for r in
              q("SELECT download_status, COUNT(*) FROM documents GROUP BY download_status")]
    lines.append("Documents by parse status:")
    lines += [f"  {str(r[0]):<10} {r[1]:>7}" for r in
              q("SELECT parse_status, COUNT(*) FROM documents WHERE download_status='ok' GROUP BY parse_status")]
    lines.append("Attachments (ATC / spec / BOQ files):")
    lines += [f"  {r[0]:<10} {r[1]:>7}" for r in
              q("SELECT download_status, COUNT(*) FROM attachments GROUP BY download_status")]
    size = q("SELECT COALESCE(SUM(size_bytes),0) FROM documents")[0][0]
    size += q("SELECT COALESCE(SUM(size_bytes),0) FROM attachments")[0][0]
    lines.append(f"Storage (PDFs + attachments): {size / 1e6:,.1f} MB")
    lines.append("Last runs:")
    for r in q("SELECT id, kind, status, started_at, finished_at, expected_total, collected, "
               "new_count, updated_count, error_count FROM sync_runs ORDER BY id DESC LIMIT 8"):
        lines.append(f"  #{r[0]} {r[1]:<9} {r[2]:<8} {r[3]} expected={r[5]} got={r[6]} "
                     f"new={r[7]} upd={r[8]} err={r[9]}")
    con.close()
    return "\n".join(lines)
