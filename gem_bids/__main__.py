"""Command line:  python -m gem_bids <command> [options]

  list      crawl the ongoing-bids listing into the database
  docs      download + parse bid / RA PDFs that are missing or changed
  corrigenda  read GeM's corrigenda (extensions, amendment PDFs) for open bids
  attachments  download files the PDFs link to (buyer ATC, spec, BOQ) + their text
  daily     the nightly update (README_DAILY_RULES.md): cancelled, new, extended,
            closed bids + export. Schedule it once a day at ~1:00 AM.
  run       list, then docs
  reparse   re-run the PDF parser on files already downloaded
  export    write bids (+ parsed PDF details) to JSONL or CSV
  stats     show counts and recent runs
  columns   list the predefined data columns (edit gem_bids/schema.py to change them)
  labels    report which PDF labels map to a column and which are not mapped yet
  coverage  how much of each PDF's text reached the structured output
"""

from __future__ import annotations

import argparse
import logging
import sys

from tqdm import tqdm

from . import pipeline
from .config import load_settings


class _TqdmHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            tqdm.write(self.format(record), file=sys.stdout)
        except Exception:
            self.handleError(record)


def _setup_logging(settings) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    console = _TqdmHandler()  # prints above the progress bars instead of breaking them
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    logfile = logging.FileHandler(settings.log_dir / "gem_bids.log", encoding="utf-8")
    logfile.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(logfile)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gem_bids", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="crawl the ongoing bid listing")
    p.add_argument("--days", type=int, help="how many days ahead of today (by end date) to crawl")
    p.add_argument("--max-pages", type=int, help="stop after N listing pages (test runs)")
    p.add_argument("--fresh", action="store_true",
                   help="ignore saved progress and read every listing day again")
    p.add_argument("--from-day", type=int, default=0,
                   help="skip the first N days (test runs: sample bids closing later)")

    p = sub.add_parser("daily", help="nightly update: cancelled, new, extended, closed + export")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--full", action="store_true",
                   help="read the whole ongoing list instead of only new bids (default: on Sundays)")
    g.add_argument("--no-full", action="store_true", help="never read the whole list, also not on Sunday")
    p.add_argument("--fresh", action="store_true",
                   help="start today's run over instead of continuing a stopped one")

    p = sub.add_parser("docs", help="download + parse PDFs")
    p.add_argument("--limit", type=int, help="at most N documents this run")

    p = sub.add_parser("run", help="list + docs")
    p.add_argument("--days", type=int)
    p.add_argument("--max-pages", type=int)
    p.add_argument("--from-day", type=int, default=0)
    p.add_argument("--fresh", action="store_true", help="ignore saved listing progress")
    p.add_argument("--doc-limit", type=int)

    p = sub.add_parser("corrigenda", help="check open bids for corrigenda")
    p.add_argument("--limit", type=int, help="at most N bids this run")

    p = sub.add_parser("attachments", help="download linked ATC / spec / BOQ files")
    p.add_argument("--limit", type=int, help="at most N files this run")

    p = sub.add_parser("reparse", help="re-parse downloaded PDFs")
    p.add_argument("--all", action="store_true", help="re-parse every PDF, not only outdated ones")

    p = sub.add_parser("export", help="export bids")
    p.add_argument("--format", choices=["jsonl", "csv", "structured"], default="jsonl",
                   help="structured = nested JSON + long CSVs of every PDF field and table cell")
    p.add_argument("--all", action="store_true", help="include closed/cancelled bids")

    sub.add_parser("stats", help="show counts")
    sub.add_parser("columns", help="list the predefined columns")
    sub.add_parser("labels", help="PDF label -> column coverage report")
    sub.add_parser("coverage", help="share of each PDF captured in the structured output")

    args = ap.parse_args(argv)
    settings = load_settings()
    _setup_logging(settings)

    if args.cmd in ("list", "run"):
        import sqlite3
        run_id = pipeline.sync_listing(settings, args.days, args.max_pages, args.from_day, args.fresh)
        con = sqlite3.connect(settings.db_path)
        status = con.execute("SELECT status FROM sync_runs WHERE id=?", (run_id,)).fetchone()[0]
        con.close()
        if status == "failed":
            return 2  # non-zero so a scheduler notices; never a silent "0 bids"
        if args.cmd == "run":
            # 1) PDFs first: once a PDF is in, an extension is visible for free
            #    (listing end date later than the PDF's), so corrigenda can focus on those
            pipeline.sync_documents(settings, args.doc_limit)
            # 2) corrigenda: every visibly changed bid + GEM_CORRIGENDUM_DAILY_BUDGET others
            pipeline.sync_corrigenda(settings, args.doc_limit)
            # 3) amendment PDFs that step 2 found (usually few)
            pipeline.sync_documents(settings, args.doc_limit)
            if settings.download_attachments:
                pipeline.sync_attachments(settings, args.doc_limit)
            out = pipeline.export_structured(settings)
            print(f"\nDone. Results: {out}\\bids.jsonl")
    elif args.cmd == "daily":
        import sqlite3
        from . import daily
        full = True if args.full else (False if args.no_full else None)
        run_id = daily.run_daily(settings, full=full, fresh=args.fresh)
        con = sqlite3.connect(settings.db_path)
        status = con.execute("SELECT status FROM sync_runs WHERE id=?", (run_id,)).fetchone()[0]
        con.close()
        return {"success": 0, "partial": 1}.get(status, 2)  # a scheduler sees partial / failed
    elif args.cmd == "corrigenda":
        pipeline.sync_corrigenda(settings, args.limit)
    elif args.cmd == "attachments":
        pipeline.sync_attachments(settings, args.limit)
    elif args.cmd == "docs":
        pipeline.sync_documents(settings, args.limit)
    elif args.cmd == "reparse":
        pipeline.reparse(settings, args.all)
    elif args.cmd == "export":
        if args.format == "structured":
            print(pipeline.export_structured(settings, not args.all))
        else:
            print(pipeline.export(settings, args.format, not args.all))
    elif args.cmd == "columns":
        print(pipeline.describe_columns())
    elif args.cmd == "coverage":
        print(pipeline.extraction_coverage(settings))
    elif args.cmd == "labels":
        print(pipeline.label_coverage(settings))
    elif args.cmd == "stats":
        print(pipeline.stats(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
