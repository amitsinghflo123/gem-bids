"""SQLite storage. Plain SQL kept portable so it can move to PostgreSQL/MySQL."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import schema

IST = timezone(timedelta(hours=5, minutes=30))
PARSER_VERSION = 6  # bump when the parser changes; `reparse` then refreshes old rows

# documents columns added after the first release (the predefined data columns
# come from schema.COLUMNS and are added automatically)
NEW_DOC_COLS = {
    "texts_json": "TEXT",                 # {heading: [paragraphs]} terms, notes, disclaimers
    "links_json": "TEXT",                 # [{page, text, url}] hyperlinks in the PDF
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,              -- listing | documents | reparse
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL,              -- running | success | partial | failed
    expected_total  INTEGER,                    -- what GeM says exists
    collected       INTEGER DEFAULT 0,          -- what we actually got
    new_count       INTEGER DEFAULT 0,
    updated_count   INTEGER DEFAULT 0,
    error_count     INTEGER DEFAULT 0,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS bids (
    bid_id             INTEGER PRIMARY KEY,     -- GeM internal id (b_id)
    bid_number         TEXT NOT NULL UNIQUE,    -- GEM/2026/B/8007993 or GEM/2026/R/754470
    record_type        TEXT NOT NULL,           -- BID | RA
    gem_bid_type       INTEGER,
    item_type          TEXT,                    -- product | service (NULL = GeM did not say)
    parent_bid_id      INTEGER,
    parent_bid_number  TEXT,
    title              TEXT,
    boq_title          TEXT,
    category_id        TEXT,
    quantity           INTEGER,
    ministry           TEXT,
    department         TEXT,
    start_at           TEXT,                    -- ISO 8601, +05:30
    end_at             TEXT NOT NULL,
    status             TEXT NOT NULL,           -- active | closing | closed | cancelled | unlisted
    gem_status_code    INTEGER,
    is_cancelled       INTEGER DEFAULT 0,
    is_high_value      INTEGER DEFAULT 0,
    is_rate_contract   INTEGER DEFAULT 0,
    is_global_tender   INTEGER DEFAULT 0,
    is_limited_tender  INTEGER DEFAULT 0,
    is_single_packet   INTEGER DEFAULT 0,
    is_custom_item     INTEGER DEFAULT 0,
    eval_type          INTEGER,
    doc_url            TEXT,                    -- official GeM link for users
    doc_path           TEXT,                    -- -> documents.path (own PDF)
    parent_doc_path    TEXT,                    -- -> documents.path (parent bid PDF, for RAs)
    raw_json           TEXT,
    content_hash       TEXT,
    first_seen_at      TEXT NOT NULL,
    last_seen_at       TEXT NOT NULL,
    last_seen_run_id   INTEGER,
    closed_at          TEXT,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_bids_status_end ON bids(status, end_at);
CREATE INDEX IF NOT EXISTS ix_bids_ministry   ON bids(ministry);
CREATE INDEX IF NOT EXISTS ix_bids_category   ON bids(category_id);
CREATE INDEX IF NOT EXISTS ix_bids_parent     ON bids(parent_bid_id);
CREATE INDEX IF NOT EXISTS ix_bids_doc        ON bids(doc_path);
CREATE INDEX IF NOT EXISTS ix_bids_parent_doc ON bids(parent_doc_path);

CREATE TABLE IF NOT EXISTS bid_changes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bid_id      INTEGER NOT NULL,
    run_id      INTEGER,
    changed_at  TEXT NOT NULL,
    field       TEXT NOT NULL,                  -- end_at | status | content
    old_value   TEXT,
    new_value   TEXT
);
CREATE INDEX IF NOT EXISTS ix_changes_bid ON bid_changes(bid_id);

CREATE TABLE IF NOT EXISTS documents (
    path                TEXT PRIMARY KEY,       -- '/showbidDocument/10013378'
    kind                TEXT NOT NULL,          -- bid | ra | direct_ra
    gem_doc_id          INTEGER NOT NULL,
    url                 TEXT NOT NULL,
    download_status     TEXT NOT NULL DEFAULT 'pending',  -- pending | ok | failed | stale
    attempts            INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    file_path           TEXT,
    sha256              TEXT,
    size_bytes          INTEGER,
    downloaded_at       TEXT,
    parse_status        TEXT,                   -- ok | failed
    parser_version      INTEGER,
    parsed_at           TEXT,
    page_count          INTEGER,
    full_text           TEXT,
    fields_json         TEXT,                   -- {section: {label: value}} as printed in the PDF
    tables_json         TEXT,                   -- consignees, schedules, specs...
    -- promoted fields (NULL = not present in the document)
    doc_number          TEXT,
    doc_dated           TEXT,
    end_at              TEXT,
    opening_at          TEXT,
    ra_start_at         TEXT,
    offer_validity_days REAL,
    organisation        TEXT,
    office_name         TEXT,
    item_category       TEXT,
    total_quantity      REAL,
    contract_period     TEXT,
    estimated_value_inr REAL,
    min_turnover_lakh   REAL,
    oem_turnover_lakh   REAL,
    experience_years    REAL,
    past_performance_pct REAL,
    mse_relaxation      TEXT,
    startup_relaxation  TEXT,
    documents_required  TEXT,
    bid_type            TEXT,
    evaluation_method   TEXT,
    bid_to_ra           INTEGER,
    emd_required        INTEGER,
    emd_amount_inr      REAL,
    epbg_required       INTEGER,
    epbg_percent        REAL,
    mii_preference      INTEGER,
    mse_preference      INTEGER,
    consignee_locations TEXT                    -- JSON list of places
);
CREATE INDEX IF NOT EXISTS ix_docs_status ON documents(download_status);

-- Files a bid PDF links to: buyer ATC documents, specification / BOQ uploads.
CREATE TABLE IF NOT EXISTS attachments (
    url              TEXT PRIMARY KEY,
    document_path    TEXT NOT NULL,             -- the bid PDF that links to it
    link_text        TEXT,
    download_status  TEXT NOT NULL DEFAULT 'pending',  -- pending | ok | failed | not_file
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    file_path        TEXT,
    content_type     TEXT,
    sha256           TEXT,
    size_bytes       INTEGER,
    downloaded_at    TEXT,
    page_count       INTEGER,
    text_status      TEXT,                      -- ok | no_text (scanned image) | not_pdf
    full_text        TEXT
);
CREATE INDEX IF NOT EXISTS ix_att_doc ON attachments(document_path);

-- Listing progress per bid-end-date day, so a paused listing resumes where it stopped.
CREATE TABLE IF NOT EXISTS listing_days (
    day           TEXT PRIMARY KEY,             -- bid end date 'YYYY-MM-DD'
    completed_at  TEXT NOT NULL,                -- when every page of that day was read
    found         INTEGER NOT NULL              -- bids GeM listed for that day
);

-- Daily run, cancel step 1B: GeM's count of cancelled bids per past end-date day.
-- A day is only read again when its count changes.
CREATE TABLE IF NOT EXISTS cancel_counts (
    day           TEXT PRIMARY KEY,             -- bid end date 'YYYY-MM-DD'
    found         INTEGER NOT NULL,             -- cancelled bids GeM listed for that day
    checked_at    TEXT NOT NULL
);

-- Daily run resume: what today's daily run has finished so far (steps, pages, searches)
-- and the night's change lists. A stopped run continues from here; the row is
-- deleted when all steps have run.
CREATE TABLE IF NOT EXISTS daily_state (
    day           TEXT PRIMARY KEY,             -- the run's date 'YYYY-MM-DD'
    run_id        INTEGER NOT NULL,             -- the run that saved it last
    state         TEXT NOT NULL,                -- JSON
    updated_at    TEXT NOT NULL
);

-- GeM corrigenda (official amendments) per bid, as listed by "View Corrigendum".
-- The bid PDF is never re-issued, so extended dates and replaced terms live here.
CREATE TABLE IF NOT EXISTS corrigenda (
    bid_id          INTEGER NOT NULL,
    modified_on     TEXT NOT NULL,              -- when GeM recorded the change (IST)
    change          TEXT NOT NULL,              -- extension | document | other
    new_end_at      TEXT,                       -- "Bid extended to"
    new_opening_at  TEXT,                       -- "Bid Opening Date"
    auto_extension  INTEGER DEFAULT 0,          -- 1 = GeM's automatic extension (too few bids)
    doc_path        TEXT,                       -- corrigendum PDF -> documents.path
    corrigendum_id  INTEGER,
    text            TEXT,
    PRIMARY KEY (bid_id, modified_on, change)
);
"""

# Links that are the same for every bid (GeM policy PDFs, GTC) or are web pages,
# not bid-specific files -> kept as links only, never downloaded.
GENERIC_LINK_PARTS = ("downloadOmppdfile", "/gtc/", "showCatalogue",
                      "/bidsla/",          # standard Service Level Agreement web page
                      "showbidDocument", "showradocumentPdf")  # other bid PDFs: handled as documents


def is_bid_attachment(url: str) -> bool:
    return "gem.gov.in" in url and not any(part in url for part in GENERIC_LINK_PARTS)

def build_view() -> str:
    """bids_full = listing columns + every predefined document column (schema.py).

    For an RA, document details come from its RA document, falling back to the
    parent bid document.
    """
    doc_cols = []
    for col in schema.COLUMNS:
        if not col.in_view:
            continue
        if col.name in schema.JSON_COLUMNS:
            doc_cols.append(f"COALESCE(NULLIF(d.{col.name}, '[]'), p.{col.name}) AS {col.name}")
        elif col.name == "doc_dated":
            doc_cols.append("COALESCE(d.doc_dated, p.doc_dated) AS document_dated")
        elif col.name == "doc_number":
            continue
        elif col.name == "buyer_terms":
            # the newest corrigendum PDF that states terms supersedes the bid document
            doc_cols.append("COALESCE((SELECT cd.buyer_terms FROM corrigenda c "
                            "JOIN documents cd ON cd.path = c.doc_path "
                            "WHERE c.bid_id = b.bid_id AND cd.buyer_terms IS NOT NULL "
                            "ORDER BY c.modified_on DESC LIMIT 1), d.buyer_terms, p.buyer_terms) AS buyer_terms")
            doc_cols.append("COALESCE(d.buyer_terms, p.buyer_terms) AS original_buyer_terms")
        else:
            doc_cols.append(f"COALESCE(d.{col.name}, p.{col.name}) AS {col.name}")
    doc_sql = ",\n    ".join(doc_cols)
    return f"""
DROP VIEW IF EXISTS bids_full;
CREATE VIEW bids_full AS
SELECT
    b.bid_id, b.bid_number, b.record_type, b.item_type, b.parent_bid_number,
    -- what a NULL detail column means:
    --   parsed       -> the field is genuinely not in the document
    --   pdf_pending  -> unknown yet (PDF not downloaded / parsed)
    --   pdf_failed / parse_failed -> unknown, collection problem
    --   no_pdf       -> GeM offers no PDF for this record (schedule-wise RA)
    CASE
        WHEN d.parse_status = 'ok' OR p.parse_status = 'ok' THEN 'parsed'
        WHEN b.doc_path IS NULL AND b.parent_doc_path IS NULL THEN 'no_pdf'
        WHEN d.download_status = 'failed' OR p.download_status = 'failed' THEN 'pdf_failed'
        WHEN d.parse_status = 'failed' OR p.parse_status = 'failed' THEN 'parse_failed'
        ELSE 'pdf_pending'
    END AS details_status,
    b.title, b.boq_title, b.category_id, b.quantity,
    b.ministry, b.department,
    b.start_at,
    -- DATES. The bid PDF is never re-issued: after an extension it still shows the
    -- original dates. end_at (GeM listing) and the corrigenda are the current ones.
    b.end_at,                                        -- current end date (GeM listing)
    d.end_at AS original_end_at,                     -- as printed in the bid PDF
    CASE WHEN d.end_at IS NULL THEN NULL
         WHEN substr(b.end_at, 1, 16) > substr(d.end_at, 1, 16) THEN 1 ELSE 0 END AS is_extended,
    CASE WHEN b.record_type = 'BID' THEN COALESCE(
        (SELECT c.new_opening_at FROM corrigenda c WHERE c.bid_id = b.bid_id
           AND c.new_opening_at IS NOT NULL ORDER BY c.modified_on DESC LIMIT 1),
        -- extended but corrigenda not read yet: the PDF's opening date is stale -> unknown
        CASE WHEN substr(b.end_at, 1, 16) > substr(d.end_at, 1, 16) THEN NULL ELSE d.opening_at END)
    END AS opening_at,                               -- current opening date
    CASE WHEN b.record_type = 'BID' THEN d.opening_at END AS original_opening_at,
    CASE WHEN b.record_type = 'RA' THEN d.ra_start_at END AS ra_start_at,
    -- NULL = not checked yet; 0 = checked, none
    CASE WHEN b.corrigendum_checked_at IS NULL THEN NULL ELSE COALESCE(cs.n, 0) END AS corrigendum_count,
    CASE WHEN b.corrigendum_checked_at IS NULL THEN NULL ELSE COALESCE(cs.n_ext, 0) END AS extension_count,
    cs.last_mod AS last_corrigendum_at,
    b.corrigendum_checked_at,
    b.status,
    b.is_high_value, b.is_rate_contract, b.is_global_tender, b.is_limited_tender,
    {doc_sql},
    b.doc_url,
    CASE WHEN b.parent_doc_path IS NOT NULL
         THEN 'https://bidplus.gem.gov.in' || b.parent_doc_path END AS parent_doc_url,
    d.file_path AS doc_file, p.file_path AS parent_doc_file,
    b.first_seen_at, b.last_seen_at, b.updated_at
FROM bids b
LEFT JOIN documents d ON d.path = b.doc_path
LEFT JOIN documents p ON p.path = b.parent_doc_path
LEFT JOIN (SELECT bid_id, COUNT(*) AS n, SUM(change = 'extension') AS n_ext, MAX(modified_on) AS last_mod
           FROM corrigenda GROUP BY bid_id) cs ON cs.bid_id = b.bid_id;
"""


BID_COLS = [
    "bid_id", "bid_number", "record_type", "gem_bid_type", "item_type", "parent_bid_id", "parent_bid_number",
    "title", "boq_title", "category_id", "quantity", "ministry", "department", "start_at", "end_at",
    "gem_status_code", "is_cancelled", "is_high_value", "is_rate_contract", "is_global_tender",
    "is_limited_tender", "is_single_packet", "is_custom_item", "eval_type", "doc_url", "doc_path",
    "parent_doc_path", "raw_json", "content_hash",
]

PROMOTED_COLS = [c.name for c in schema.COLUMNS]  # predefined columns, see schema.py

DOC_KIND = {"showbidDocument": "bid", "showradocumentPdf": "ra", "showdirectradocumentPdf": "direct_ra"}


def now_ist() -> str:
    return datetime.now(IST).replace(microsecond=0).isoformat()


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    con.executescript(build_view())
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    have = {r[1] for r in con.execute("PRAGMA table_info(bids)")}
    if "item_type" not in have:
        con.execute("ALTER TABLE bids ADD COLUMN item_type TEXT")
    if "corrigendum_checked_at" not in have:
        con.execute("ALTER TABLE bids ADD COLUMN corrigendum_checked_at TEXT")
    have = {r[1] for r in con.execute("PRAGMA table_info(documents)")}
    wanted = dict(NEW_DOC_COLS)
    wanted.update({c.name: schema.sql_type(c) for c in schema.COLUMNS})
    for col, typ in wanted.items():
        if col not in have:
            con.execute(f"ALTER TABLE documents ADD COLUMN {col} {typ}")
    con.commit()


# ------------------------------------------------------------------ sync runs
def start_run(con: sqlite3.Connection, kind: str) -> int:
    cur = con.execute(
        "INSERT INTO sync_runs(kind, started_at, status) VALUES (?, ?, 'running')", (kind, now_ist())
    )
    con.commit()
    return cur.lastrowid


def finish_run(con: sqlite3.Connection, run_id: int, status: str, **counts: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in counts)
    con.execute(
        f"UPDATE sync_runs SET status = ?, finished_at = ?{', ' + sets if sets else ''} WHERE id = ?",
        (status, now_ist(), *counts.values(), run_id),
    )
    con.commit()


# ----------------------------------------------------------------------- bids
def upsert_bid(con: sqlite3.Connection, row: dict, run_id: int, status: str | None = None) -> str:
    """Insert or update one bid. Returns 'new', 'updated' or 'same'.

    status: the list the record was read from decides the status. Default 'active'
    (ongoing list); the daily run passes 'closing' / 'closed' for the ended list and
    'cancelled' for the cancelled list. A record GeM flags as cancelled is always
    'cancelled'.
    """
    ts = now_ist()
    status = "cancelled" if row["is_cancelled"] else (status or "active")
    old = con.execute(
        "SELECT end_at, status, content_hash FROM bids WHERE bid_id = ?", (row["bid_id"],)
    ).fetchone()

    if old is None:
        cols = BID_COLS + ["status", "first_seen_at", "last_seen_at", "last_seen_run_id", "updated_at",
                           "closed_at"]
        vals = [row[c] for c in BID_COLS] + [status, ts, ts, run_id, ts, ts if status == "closed" else None]
        con.execute(f"INSERT INTO bids({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
        _ensure_documents(con, row)
        return "new"

    changes = []
    if old["end_at"] != row["end_at"]:
        changes.append(("end_at", old["end_at"], row["end_at"]))
    if old["status"] != status:
        changes.append(("status", old["status"], status))
    if old["content_hash"] != row["content_hash"] and not changes:
        changes.append(("content", old["content_hash"], row["content_hash"]))
    for field, a, b in changes:
        con.execute(
            "INSERT INTO bid_changes(bid_id, run_id, changed_at, field, old_value, new_value) VALUES (?,?,?,?,?,?)",
            (row["bid_id"], run_id, ts, field, a, b),
        )

    sets = ", ".join(f"{c} = ?" for c in BID_COLS if c != "bid_id")
    con.execute(
        f"UPDATE bids SET {sets}, status = ?, last_seen_at = ?, last_seen_run_id = ?, "
        f"closed_at = CASE WHEN ? = 'closed' THEN COALESCE(closed_at, ?) END"
        f"{', updated_at = ?' if changes else ''} WHERE bid_id = ?",
        [row[c] for c in BID_COLS if c != "bid_id"] + [status, ts, run_id, status, ts]
        + ([ts] if changes else []) + [row["bid_id"]],
    )
    _ensure_documents(con, row)
    if any(f == "end_at" for f, _, _ in changes) and row["doc_path"]:
        # bid was extended / amended -> its document probably changed too
        con.execute(
            "UPDATE documents SET download_status = 'stale' WHERE path = ? AND download_status = 'ok'",
            (row["doc_path"],),
        )
    return "updated" if changes else "same"


def _ensure_documents(con: sqlite3.Connection, row: dict) -> None:
    for path in (row["doc_path"], row["parent_doc_path"]):
        if not path:
            continue
        _, name, doc_id = path.split("/")
        con.execute(
            "INSERT OR IGNORE INTO documents(path, kind, gem_doc_id, url) VALUES (?, ?, ?, ?)",
            (path, DOC_KIND.get(name, name), int(doc_id), "https://bidplus.gem.gov.in" + path),
        )


def close_unseen(con: sqlite3.Connection, run_id: int, seen_since: str) -> tuple[int, int]:
    """After a COMPLETE listing (possibly resumed over several runs): bids not seen
    since `seen_since` are closed (end passed) or 'unlisted' (removed before their
    end date, e.g. withdrawn).
    Only 'active' bids: cancelled bids are never in the ongoing list (they come from
    GeM's cancelled list), and 'closing' bids are confirmed by the daily run."""
    ts = now_ist()
    rows = con.execute(
        "SELECT bid_id, status, end_at FROM bids WHERE status = 'active' "
        "AND last_seen_at < ?", (seen_since,)
    ).fetchall()
    closed = unlisted = 0
    for r in rows:
        new = "closed" if r["end_at"] <= ts else "unlisted"
        closed += new == "closed"
        unlisted += new == "unlisted"
        con.execute("UPDATE bids SET status = ?, closed_at = ?, updated_at = ? WHERE bid_id = ?",
                    (new, ts, ts, r["bid_id"]))
        con.execute(
            "INSERT INTO bid_changes(bid_id, run_id, changed_at, field, old_value, new_value) VALUES (?,?,?,?,?,?)",
            (r["bid_id"], run_id, ts, "status", r["status"], new),
        )
    con.commit()
    return closed, unlisted


def close_expired(con: sqlite3.Connection) -> int:
    """Time-based safety net: anything past its end date is not active, even
    if no complete listing run has happened since."""
    ts = now_ist()
    cur = con.execute(
        "UPDATE bids SET status = 'closed', closed_at = ?, updated_at = ? "
        "WHERE status = 'active' AND end_at <= ?", (ts, ts, ts)
    )
    con.commit()
    return cur.rowcount


# ----------------------------------------------------------------- daily run
def last_success_day(con: sqlite3.Connection, kind: str = "daily") -> str | None:
    """'YYYY-MM-DD' on which the last successful run of this kind started."""
    r = con.execute("SELECT started_at FROM sync_runs WHERE kind = ? AND status = 'success' "
                    "ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
    return r["started_at"][:10] if r else None


def bids_ending_on(con: sqlite3.Connection, day: str, statuses: Iterable[str]) -> dict[str, sqlite3.Row]:
    """bid_number -> row for bids whose end date falls on `day` with one of `statuses`."""
    st = list(statuses)
    rows = con.execute(
        f"SELECT bid_id, bid_number, status, end_at FROM bids WHERE end_at >= ? AND end_at < ? "
        f"AND status IN ({', '.join('?' * len(st))})", (f"{day}T00:00", f"{day}T24:00", *st))
    return {r["bid_number"]: r for r in rows}


def bid_by_number(con: sqlite3.Connection, bid_number: str) -> sqlite3.Row | None:
    return con.execute("SELECT bid_id, bid_number, status, end_at FROM bids WHERE bid_number = ?",
                       (bid_number,)).fetchone()


def cancel_count(con: sqlite3.Connection, day: str) -> int | None:
    r = con.execute("SELECT found FROM cancel_counts WHERE day = ?", (day,)).fetchone()
    return r["found"] if r else None


def save_cancel_count(con: sqlite3.Connection, day: str, found: int) -> None:
    con.execute("INSERT OR REPLACE INTO cancel_counts(day, found, checked_at) VALUES (?, ?, ?)",
                (day, found, now_ist()))


def close_closing(con: sqlite3.Connection, run_id: int) -> list[int]:
    """'closing' (old rule: in the Bid/RA Status list, waiting 2 days) -> 'closed'.
    The change is written to bid_changes like any other status change. Not committed."""
    ts = now_ist()
    ids = [r["bid_id"] for r in con.execute("SELECT bid_id FROM bids WHERE status = 'closing'")]
    con.executemany(
        "INSERT INTO bid_changes(bid_id, run_id, changed_at, field, old_value, new_value) "
        "VALUES (?, ?, ?, 'status', 'closing', 'closed')", [(i, run_id, ts) for i in ids])
    con.execute("UPDATE bids SET status = 'closed', closed_at = COALESCE(closed_at, ?), updated_at = ? "
                "WHERE status = 'closing'", (ts, ts))
    return ids


def load_daily_state(con: sqlite3.Connection, day: str) -> dict | None:
    r = con.execute("SELECT state FROM daily_state WHERE day = ?", (day,)).fetchone()
    return json.loads(r["state"]) if r else None


def save_daily_state(con: sqlite3.Connection, day: str, run_id: int, state: dict) -> None:
    """Not committed here: the caller commits it together with the bids it describes."""
    con.execute("INSERT OR REPLACE INTO daily_state(day, run_id, state, updated_at) VALUES (?, ?, ?, ?)",
                (day, run_id, json.dumps(state, ensure_ascii=False), now_ist()))


def clear_daily_state(con: sqlite3.Connection, day: str) -> None:
    con.execute("DELETE FROM daily_state WHERE day = ?", (day,))


# ------------------------------------------------------------ listing resume
def completed_days(con: sqlite3.Connection, since: str) -> dict[str, tuple[str, int]]:
    """Days fully read since `since` -> (completed_at, found)."""
    return {r["day"]: (r["completed_at"], r["found"]) for r in
            con.execute("SELECT day, completed_at, found FROM listing_days WHERE completed_at >= ?", (since,))}


def mark_day_complete(con: sqlite3.Connection, day: str, found: int) -> None:
    con.execute("INSERT OR REPLACE INTO listing_days(day, completed_at, found) VALUES (?, ?, ?)",
                (day, now_ist(), found))


# ----------------------------------------------------------------- corrigenda
def bids_needing_corrigendum_check(con: sqlite3.Connection, recheck_days: int,
                                   limit: int | None, budget: int | None = None) -> list[sqlite3.Row]:
    """Open bids to check for corrigenda, most important first.

    ALWAYS checked (the dates may be wrong otherwise):
      * extension visible: the listing end date is later than the date in the PDF
      * the listing changed since the last check (e.g. the end date moved)
    Then, up to `budget` more per run (None = no limit):
      * never checked (catches amendments that only change terms), then
      * checked longer than `recheck_days` ago, oldest check first
    """
    now = datetime.now(IST).replace(microsecond=0)
    stale = (now - timedelta(days=recheck_days)).isoformat()
    base = """
        SELECT b.bid_id, b.bid_number,
               -- COALESCE: a never-checked bid compares with NULL; make that a clear 0, not "unknown"
               COALESCE((b.corrigendum_checked_at IS NULL AND d.end_at IS NOT NULL
                         AND substr(b.end_at, 1, 16) > substr(d.end_at, 1, 16))
                        OR (b.corrigendum_checked_at IS NOT NULL
                            AND b.updated_at > b.corrigendum_checked_at), 0) AS must
        FROM bids b LEFT JOIN documents d ON d.path = b.doc_path
        WHERE b.record_type = 'BID' AND b.status = 'active' AND b.end_at > ?
    """
    must = con.execute(f"SELECT * FROM ({base}) WHERE must ORDER BY bid_id", [now.isoformat()]).fetchall()
    rest_sql = (f"SELECT x.bid_id, x.bid_number, 0 AS must FROM ({base}) x JOIN bids b USING (bid_id) "
                "WHERE NOT x.must AND (b.corrigendum_checked_at IS NULL OR b.corrigendum_checked_at < ?) "
                "ORDER BY b.corrigendum_checked_at IS NOT NULL, b.corrigendum_checked_at, b.end_at")
    params: list[Any] = [now.isoformat(), stale]
    if budget is not None:
        rest_sql += " LIMIT ?"
        params.append(budget)
    rows = must + con.execute(rest_sql, params).fetchall()
    return rows[:limit] if limit else rows


def save_corrigenda(con: sqlite3.Connection, bid_id: int, items: list[dict]) -> None:
    """Replace the bid's corrigendum list with GeM's current one (GeM always shows
    the full history) and queue any corrigendum PDFs for download."""
    con.execute("DELETE FROM corrigenda WHERE bid_id = ?", (bid_id,))
    for c in items:
        con.execute(
            "INSERT OR REPLACE INTO corrigenda(bid_id, modified_on, change, new_end_at, new_opening_at, "
            "auto_extension, doc_path, corrigendum_id, text) VALUES (?,?,?,?,?,?,?,?,?)",
            (bid_id, c["modified_on"], c["change"], c["new_end_at"], c["new_opening_at"],
             c["auto_extension"], c["doc_path"], c["corrigendum_id"], c["text"]),
        )
        if c["doc_path"]:
            con.execute(
                "INSERT OR IGNORE INTO documents(path, kind, gem_doc_id, url) VALUES (?, 'corrigendum', ?, ?)",
                (c["doc_path"], c["corrigendum_id"], "https://bidplus.gem.gov.in" + c["doc_path"]),
            )
    # The newer source wins: an extension recorded after our last listing read is
    # the current end date (the listing catches up on the next run).
    latest = next((c for c in items if c["change"] == "extension" and c["new_end_at"]), None)
    row = con.execute("SELECT end_at, last_seen_at FROM bids WHERE bid_id = ?", (bid_id,)).fetchone()
    if latest and row and latest["modified_on"] > row["last_seen_at"] \
            and latest["new_end_at"][:16] != row["end_at"][:16]:
        ts = now_ist()
        con.execute("UPDATE bids SET end_at = ?, updated_at = ? WHERE bid_id = ?",
                    (latest["new_end_at"], ts, bid_id))
        con.execute(
            "INSERT INTO bid_changes(bid_id, run_id, changed_at, field, old_value, new_value) "
            "VALUES (?, NULL, ?, 'end_at (corrigendum)', ?, ?)",
            (bid_id, ts, row["end_at"], latest["new_end_at"]),
        )
    con.execute("UPDATE bids SET corrigendum_checked_at = ? WHERE bid_id = ?", (now_ist(), bid_id))


# ------------------------------------------------------------------ documents
def pending_documents(con: sqlite3.Connection, limit: int | None, max_attempts: int = 3) -> list[sqlite3.Row]:
    """Documents to (re)download; bids that are still open first, soonest-closing first."""
    # Every document path an open bid needs (its own PDF, its parent bid's PDF,
    # its corrigendum PDFs) is listed first; each one is then found through the
    # documents primary key. (A single JOIN ... ON a OR b OR c cannot use any
    # index and takes hours with ~50,000 bids x ~50,000 documents.)
    sql = """
        WITH needed(path, end_at) AS (
            SELECT doc_path, end_at FROM bids
             WHERE status = 'active' AND end_at > ? AND doc_path IS NOT NULL
            UNION ALL
            SELECT parent_doc_path, end_at FROM bids
             WHERE status = 'active' AND end_at > ? AND parent_doc_path IS NOT NULL
            UNION ALL
            SELECT c.doc_path, b.end_at FROM corrigenda c JOIN bids b ON b.bid_id = c.bid_id
             WHERE b.status = 'active' AND b.end_at > ? AND c.doc_path IS NOT NULL
        )
        SELECT d.path, d.kind, d.gem_doc_id, d.url, d.attempts, MIN(n.end_at) AS end_at
        FROM needed n JOIN documents d ON d.path = n.path
        WHERE d.download_status IN ('pending','stale')
           OR (d.download_status = 'failed' AND d.attempts < ?)
        GROUP BY d.path
        ORDER BY end_at ASC
    """
    now = now_ist()
    params: list[Any] = [now, now, now, max_attempts]
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def save_download(con: sqlite3.Connection, path: str, file_path: str, sha: str, size: int) -> None:
    con.execute(
        "UPDATE documents SET download_status='ok', attempts=attempts+1, last_error=NULL, file_path=?, "
        "sha256=?, size_bytes=?, downloaded_at=? WHERE path=?",
        (file_path, sha, size, now_ist(), path),
    )


def save_download_error(con: sqlite3.Connection, path: str, error: str) -> None:
    con.execute(
        "UPDATE documents SET download_status='failed', attempts=attempts+1, last_error=? WHERE path=?",
        (error[:500], path),
    )


def save_parse(con: sqlite3.Connection, path: str, parsed: dict | None, error: str | None = None) -> None:
    if parsed is None:
        con.execute(
            "UPDATE documents SET parse_status='failed', parser_version=?, parsed_at=?, last_error=? WHERE path=?",
            (PARSER_VERSION, now_ist(), (error or "")[:500], path),
        )
        return
    p = dict(parsed["promoted"])
    for k in schema.JSON_COLUMNS:  # lists -> JSON text
        p[k] = json.dumps(p.get(k) or [], ensure_ascii=False)
    sets = ", ".join(f"{c} = ?" for c in PROMOTED_COLS)
    dumps = lambda v: json.dumps(v, ensure_ascii=False)
    con.execute(
        f"UPDATE documents SET parse_status='ok', parser_version=?, parsed_at=?, page_count=?, full_text=?, "
        f"fields_json=?, tables_json=?, texts_json=?, links_json=?, {sets} WHERE path=?",
        [PARSER_VERSION, now_ist(), parsed["page_count"], parsed["text"],
         dumps(parsed["sections"]), dumps(parsed["tables"]), dumps(parsed["texts"]), dumps(parsed["links"])]
        + [p.get(c) for c in PROMOTED_COLS] + [path],
    )
    for link in parsed["links"]:
        if is_bid_attachment(link["url"]):
            con.execute(
                "INSERT OR IGNORE INTO attachments(url, document_path, link_text) VALUES (?, ?, ?)",
                (link["url"], path, link.get("text")),
            )


def pending_attachments(con: sqlite3.Connection, limit: int | None, max_attempts: int = 3) -> list[sqlite3.Row]:
    # same pattern as pending_documents: list the needed paths, then use indexes
    sql = """
        WITH needed(path, end_at) AS (
            SELECT doc_path, end_at FROM bids
             WHERE status = 'active' AND end_at > ? AND doc_path IS NOT NULL
            UNION ALL
            SELECT parent_doc_path, end_at FROM bids
             WHERE status = 'active' AND end_at > ? AND parent_doc_path IS NOT NULL
        )
        SELECT a.url, a.document_path, MIN(n.end_at) AS end_at
        FROM needed n JOIN attachments a ON a.document_path = n.path
        WHERE a.download_status = 'pending' OR (a.download_status = 'failed' AND a.attempts < ?)
        GROUP BY a.url
        ORDER BY end_at ASC
    """
    now = now_ist()
    params: list[Any] = [now, now, max_attempts]
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def save_attachment(con: sqlite3.Connection, url: str, file_path: str, ctype: str, sha: str, size: int,
                    page_count: int | None, text_status: str, text: str | None) -> None:
    con.execute(
        "UPDATE attachments SET download_status='ok', attempts=attempts+1, last_error=NULL, file_path=?, "
        "content_type=?, sha256=?, size_bytes=?, downloaded_at=?, page_count=?, text_status=?, full_text=? "
        "WHERE url=?",
        (file_path, ctype, sha, size, now_ist(), page_count, text_status, text, url),
    )


def save_attachment_error(con: sqlite3.Connection, url: str, error: str, permanent: bool = False) -> None:
    """permanent=True: the link is a web page / needs login -> never retried."""
    con.execute(
        "UPDATE attachments SET download_status=?, attempts=attempts+1, last_error=? WHERE url=?",
        ("not_file" if permanent else "failed", error[:500], url),
    )


def documents_to_reparse(con: sqlite3.Connection, all_docs: bool) -> Iterable[sqlite3.Row]:
    sql = "SELECT path, file_path FROM documents WHERE download_status = 'ok' AND file_path IS NOT NULL"
    if not all_docs:
        sql += " AND (parse_status IS NULL OR parser_version IS NULL OR parser_version < ?)"
        return con.execute(sql, (PARSER_VERSION,)).fetchall()
    return con.execute(sql).fetchall()
