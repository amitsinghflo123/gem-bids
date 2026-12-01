# GeM bid sync (for LEAP)

Collects **ongoing GeM bids and reverse auctions (RAs)** from the public
[BidPlus "All Bids" page](https://bidplus.gem.gov.in/all-bids). It downloads
each bid/RA **PDF document**, extracts its text and fields, and stores
everything in a local SQLite database that can be exported to JSONL/CSV.

No login, CAPTCHA or OTP is used or bypassed. It reads the same public pages a
visitor's browser reads, at a slow fixed rate.

## How it works

```mermaid
flowchart TD
    S(["Daily scheduler: python -m gem_bids run"]) --> L["1. Listing sync<br/>/all-bids-data, one end-date day at a time"]
    L --> LF{"Run failed?"}
    LF -- yes --> X(["Exit code 2, error in log"])
    LF -- no --> D["2. Document sync<br/>download Bid + RA PDFs, parse them"]
    L --> DB[("data/bids.db<br/>bids, documents, bid_changes, sync_runs")]
    D --> DB
    D --> PDF[("data/pdfs/")]
    DB --> V["bids_full view"]
    V --> E["Export JSONL / CSV"]
    V -.-> API["LEAP API (later)"]
    API -.-> UI["LEAP opportunities page (later)"]
```

* **Bid No. vs RA No.**: An RA row has its own RA document and also a parent
  bid document. Both PDFs are downloaded. The `bids_full` view takes details
  from the RA PDF first and falls back to the parent bid PDF.
* **Dates**: GeM sends times with a `Z` suffix, but they are actually IST. They
  are stored as `+05:30`.
* **E-mails**: The buyer and HOD contact e-mails printed in the PDF are kept by
  default (`GEM_STRIP_EMAILS=false`). They also fill the `buyer_email` and `hod_email`
  columns. Set it to `true` and run `reparse --all` to remove them everywhere.
  The listing's internal `b.b_created_by` field and the names of individual
  consignee officers are never stored. Original PDFs on disk are unchanged.

## Setup (Windows, PowerShell)

```powershell
cd C:\Users\amits\Desktop\bidding
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env      # then edit if needed
```

## Commands

| Command | What it does |
|---|---|
| `python -m gem_bids list --max-pages 5` | Test: first 5 listing pages only (never closes bids) |
| `python -m gem_bids docs --limit 5` | Test: download + parse 5 PDFs |
| `python -m gem_bids list` | Full listing crawl of all ongoing bids |
| `python -m gem_bids docs` | Download + parse all missing / changed PDFs (resumable) |
| `python -m gem_bids run` | `list` then `docs` (use this for the daily job) |
| `python -m gem_bids corrigenda [--limit N]` | Read GeM's corrigenda (extensions, amendment PDFs). An open bid is checked when first seen, when its listing changes, and every `GEM_CORRIGENDUM_RECHECK_DAYS` (default 3). `run` does this automatically. |
| `python -m gem_bids attachments [--limit N]` | Download files the PDFs link to (buyer ATC, spec, BOQ uploads) and extract their text |
| `python -m gem_bids reparse [--all]` | Re-run the parser on PDFs already on disk |
| `python -m gem_bids run --from-day 7 --max-pages 3 --doc-limit 15` | Test: sample bids closing in a week (they stay open while you inspect them) |
| `python -m gem_bids export --format csv [--all]` | Export active (or all) bids with PDF details, one row per bid |
| `python -m gem_bids export --format structured` | Export **everything structure-wise** (see below) |
| `python -m gem_bids stats` | Counts and the last runs |

Logs: `data/logs/gem_bids.log`. Database: `data/bids.db` (open it with
[DB Browser for SQLite](https://sqlitebrowser.org/)).

### Pause and resume, progress bars

Press **Ctrl+C** at any time, then run the same command again. Nothing that was finished is done twice:

| Step | What a re-run skips |
|---|---|
| Listing | Bid end-date days already fully read in the last `GEM_LISTING_RESUME_HOURS` (12). Add `--fresh` to read everything again. |
| Corrigenda | Bids checked in the last `GEM_CORRIGENDUM_RECHECK_DAYS` (3) whose listing hasn't changed |
| PDFs / attachments | Every file already downloaded. A half-written file is never kept, because files are written to `.part` first and renamed when complete. |
| Export | Always rebuilt from everything collected so far, so new bids are added to the output |

Each step shows a **tqdm progress bar with an ETA**: Listing, Corrigenda, PDFs, Attachments,
Re-parse. Log messages print above the bars. The bars hide themselves automatically when the
output isn't a terminal, for example under Task Scheduler.

### Expected size and time (at the default 1.5 s between requests)

| Step | Volume (Oct 2026) | Time |
|---|---|---|
| Listing | ~43,700 bids ≈ 4,400 pages | ~2 hours |
| PDFs (first run) | ~45–55k documents, ~120 KB avg ≈ 5–7 GB | ~20–24 hours |
| Daily runs after that | only new / extended bids | ~2–4 hours |

`docs` is resumable. If you stop it (Ctrl+C), already-saved PDFs are kept and
the next run continues with the rest.

### Structured export (`--format structured`)

Writes the folder `data/exports/structured_<time>/`:

| File | One row / object per | Example |
|---|---|---|
| `bids.jsonl` | bid: `listing` + `document` + `parent_bid_document`. Each PDF has `sections`, `texts`, `tables`, `links` and `attachments` | `"EMD Detail": {"Required": "No"}` |
| `bids/GEM_2026_B_7934877.json` | one bid per file, named by bid number (`/` → `_`); the same content as its line in `bids.jsonl`, laid out for reading | open one file to study one bid |
| `pdf_fields_long.csv` | PDF field: section, **group**, label, value | `Silica Gel … > Technical Specifications, Generic, Colour, Blue` |
| `pdf_text_long.csv` | paragraph: section, paragraph_no, text | `Buyer Added Bid Specific Terms and Conditions > 3. Warranty`, "Warranty period … 2 years …" |
| `pdf_tables_long.csv` | table cell: table, row, column, value | consignee row 2, `Address`, `461115, … Itarsi` |
| `attachments.csv` | linked file: link text, URL, file, text_status, text | buyer ATC upload |

How a PDF is read: each page is read top to bottom as one stream.
* **Table rows** come from the cell borders drawn in the PDF. A cell that spans several
  rows, such as the spec group "Generic", is kept as a group.
* **Headings** are short, bold lines between tables. Numbered buyer-term headings become
  sub-sections, e.g. `Buyer Added Bid Specific Terms and Conditions > 3. Warranty`.
* **Paragraphs** are every other line of text, filed under the heading above them.
* **Links** are the hyperlinks in the PDF: ATC files, specification files, GTC.

More rules for reading the text:
* A heading that wraps onto two lines is joined into one, even when the line break
  falls in the middle of a word.
* Lettered or numbered list rows (`a | …`, `xiv | …`) become paragraphs, not fields.
* Untitled numbered GeM clauses, such as the EMD exemption notes and the standard
  turnover/MSE clauses, go under `GeM Standard Terms`.

Extra key columns in `bids_full` include `warranty_period`, `cmc_required` /
`cmc_min_pct` / `cmc_max_pct` / `cmc_duration`, `emd_beneficiary`, `document_dated`, `consignees`
(address, pincode, quantity, delivery days), `local_content_class1_pct` /
`class2_pct`, `bis_required`, `inspection_required/type/agency`, `bid_splitting`,
`buyer_terms` and `attachments` (links).

What is **intentionally not stored**: the names of consignee officers (personal data).
They remain only inside the original PDF on disk. E-mails: see `GEM_STRIP_EMAILS` above.

### Attachments (buyer ATC, specification, BOQ files)

The links are always saved. Downloading the files is opt-in, because there are about
3 per bid at roughly 1 MB each. For all bids that is about 150 GB and more than 60 hours.
Turn it on with `GEM_DOWNLOAD_ATTACHMENTS=true` in `.env`, or run
`python -m gem_bids attachments --limit N` when you need it.

Statuses:
* Text is extracted from PDF and Word (`.docx`) files, using the standard library for Word.
* `text_status = no_text`: a scanned image PDF. About 1/3 of samples are like this,
  and reading them needs OCR, which is not included.
* `download_status = not_file`: the link opens a web page, or needs a login, rather
  than a file. These are not retried.

### Predefined columns: `gem_bids/schema.py`

Every bid gets the same fixed columns (90 today), in the same order, in the
database view `bids_full`, the CSV export and `listing` in `bids.jsonl`. They are
defined once in [gem_bids/schema.py](gem_bids/schema.py):

```python
C("mse_relaxation", "text", "Eligibility", "MSE relaxation on experience / turnover",
  ("MSE Relaxation", "MSE Exemption")),          # PDF labels that START WITH these
C("emd_advisory_bank", "text", "EMD / ePBG", "EMD advisory bank",
  ("Advisory Bank",), section="EMD Detail"),     # only look in this PDF section
```

Matching ignores case, spaces and punctuation. A label matches if it starts with
one of the listed texts, so all spelling variants of a field land in one column.
Types (`text`, `int`, `number`, `yesno`, `datetime`, `lakh`, `masked_text`)
convert the value. A column added to the file is also added to the database
automatically.

| Command | Use |
|---|---|
| `python -m gem_bids columns` | List every column, its type, and the labels it reads |
| `python -m gem_bids labels` | `data/exports/label_coverage.csv`: every label seen in the PDFs, how many documents have it, and which column it maps to. An empty value means not mapped yet. |
| `python -m gem_bids reparse --all` | Fill new or changed columns for PDFs already downloaded. Also re-reads the text of attachments already on disk |
| `python -m gem_bids coverage` | `data/exports/extraction_coverage.csv`: for each PDF, the % of its English text lines that reached the structured output, plus examples of lines that did not. Lines with officer names are expected to be missing. |

To add a column:
1. Run `labels`.
2. Choose a frequent label that isn't mapped yet.
3. Add a `C(...)` line for it to `schema.py`.
4. Run `reparse --all`.

Labels that aren't mapped are not lost. They remain in `document.sections` and
in `pdf_fields_long.csv`.

### Missing vs. unknown vs. "No"

* A value such as `emd_required = 0` means the document **says** No.
* `NULL` plus `details_status = 'parsed'` means the field is **not in the document**.
* `NULL` plus `details_status = 'pdf_pending' / 'pdf_failed' / 'parse_failed'` means
  the value is **unknown for now**. `no_pdf` means GeM offers no PDF for that record.
* `item_type` is NULL when GeM did not say whether the bid is a product or a service.
* **Dates and corrigenda:** GeM never re-issues the bid PDF. After an extension,
  the PDF (and `document.sections`) still shows the **original** dates. Use these instead:
  * `end_at` / `opening_at`: the **current** dates, from the GeM listing and the newest
    corrigendum. When a corrigendum is newer than the last listing read, it wins.
  * `original_end_at` / `original_opening_at`: the dates as printed in the PDF.
  * `is_extended` = 1, `extension_count`, `corrigendum_count`, `last_corrigendum_at`.
    The counts are NULL until the bid has been checked.
  * `opening_at` is NULL (unknown) when a bid is extended but its corrigenda haven't been
    read yet. It never shows the stale PDF date.
  * `buyer_terms` holds the **latest** terms. A corrigendum PDF supersedes the
    buyer's terms, so the newest one wins. `original_buyer_terms` holds the terms from the first PDF.
  * Each per-bid JSON has a `dates_note` in plain words, plus a `corrigenda` list (newest first).
    Each corrigendum PDF is parsed like a bid document.

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest -q
```

There are 41 tests, and none of them need the network. They cover:
* normalization (IST dates, document links, validation, email removal)
* the PDF parser, run against four real bid/RA PDFs in `tests/fixtures/`, including the
  full-structure check on GEM/2026/B/7934877 (spec groups, buyer terms, links, consignees)
* client error handling ("No data found" is a real zero, other errors fail, 403 is retried)
* the database (no duplicates, end-date extension history, safe closing)

## Reliability rules built in

* **No silent empty results.** GeM answers an empty day with HTTP 404
  `"No data found"`. Only that exact reply counts as zero; any other error
  fails the run (exit code 2).
* **Completeness check.** A listing run is `success` only if it collected at
  least 99% of the total GeM reports. Only then are bids that disappeared
  marked `closed` (end date passed) or `unlisted` (removed early). Partial or
  test runs never close anything.
* **Updates, not duplicates.** `bid_id` / `bid_number` are unique. Changes to
  the end date or status are recorded in `bid_changes`. An extended bid gets
  its PDF re-downloaded.
* **Every run is logged** in `sync_runs` with expected vs. collected counts.

## Database tables

* `bids`: one row per bid/RA from the listing (status: `active`, `cancelled`, `closed`, `unlisted`)
* `documents`: one row per PDF: file path, sha256, download/parse status,
  full text, `fields_json` (every label→value), `tables_json` (consignees,
  schedules, specs), and promoted columns (EMD, turnover, experience,
  MSE/Startup relaxation, estimated value, locations, …)
* `bid_changes`: history of end-date extensions and status changes
* `sync_runs`: audit log of every run
* `bids_full` (view): the merged row to show on LEAP

## Important caveats

* `all-bids-data` and the `show…Document` URLs are **internal website
  endpoints, not a documented GeM API**. GeM can change them at any time. The
  stats and completeness checks will show it when that happens.
* Republishing this data on a commercial portal is a **permission question
  for the client and GeM**. It has not been verified. Show the official
  `doc_url` link on every bid card so users check the source.
* Parsed PDF fields are best-effort. `NULL` means "not found in the document",
  never "No".
