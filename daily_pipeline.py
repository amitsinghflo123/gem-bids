"""Run the three GeM collection steps locally with one command.

    python daily_pipeline.py --dry-run
    python daily_pipeline.py

Run again on the same day to resume an interrupted step. For a pipeline
interrupted on an earlier date, use --resume-date YYYY-MM-DD.
Exit codes: 0 success, 1 partial, 2 failed, 130 interrupted.

Auto-resume: if the pipeline FAILS (exit 2), it waits one hour and then resumes
by itself, up to RETRY_ATTEMPTS times. A partial result or Ctrl+C never triggers
this (partial data is kept for review; Ctrl+C means the user stopped on purpose).
Turn it off with --no-auto-retry, or change the wait with --retry-wait-min.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from gem_bids import daily, db, pipeline
from gem_bids.__main__ import _setup_logging
from gem_bids.config import Settings, load_settings


log = logging.getLogger("daily_pipeline")
STEPS = ("daily", "docs", "export --format structured")

# Auto-resume after a FAILED pipeline (exit code 2 only): wait, then run again.
RETRY_ATTEMPTS = 5          # at most this many tries in one launch (first try + 4 retries)
RETRY_WAIT_MIN = 60         # minutes to wait before each auto-resume


def _step_failed(s: Settings, day: date) -> bool:
    """True only when a pipeline STEP failed, so auto-resume is worth trying.
    A missing checkpoint or a config mistake also exits with 2 but never retries."""
    try:
        report = json.loads((s.log_dir / f"daily_pipeline_{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        return False
    return report.get("status") == "failed"


def _wait(minutes: int) -> None:
    """Sleep in 1-minute steps so Ctrl+C stops the wait at once and logs a countdown."""
    for left in range(minutes, 0, -1):
        log.info("Auto-resume in %d min... (press Ctrl+C to stop waiting)", left)
        time.sleep(60)


def _save(path: Path, report: dict) -> None:
    report["updated_at"] = db.now_ist()
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def _run_step(s: Settings, day: date, command: str, full: bool | None = None) -> dict:
    # Use the same functions as the CLI so we get the exact run ID or output
    # directory. The docs CLI exit code alone misses partial runs.
    if command == "export --format structured":
        out = pipeline.export_structured(s)
        if not (out / "bids.jsonl").is_file() or not (out / "bids").is_dir():
            raise RuntimeError(f"Incomplete structured export in {out}")
        return {"status": "success", "folder": str(out)}

    if command == "daily":
        run_id = daily.run_daily(s, today=day, full=full)
    elif command == "docs":
        run_id = pipeline.sync_documents(s)
    else:
        raise ValueError(f"Unknown pipeline step {command}")

    with closing(sqlite3.connect(s.db_path.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT id AS run_id, status, error_count, notes FROM sync_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    if row is None or row["status"] not in {"success", "partial", "failed"}:
        raise RuntimeError(f"Missing or unfinished GeM run {run_id}")
    result = dict(row)
    if result["status"] == "success" and result["error_count"]:
        result["status"] = "partial"
    return result


def _run(s: Settings, day: date, *, resume_only: bool, rerun: bool, full: bool | None = None) -> int:
    path = s.log_dir / f"daily_pipeline_{day}.json"
    log.info("Pipeline report: %s", path)
    if path.exists() and not rerun:
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["status"] in {"success", "partial"}:
            log.info("Already finished (%s). Export: %s", report["status"], report["steps"][-1]["folder"])
            log.info("Use --rerun only if you want to repeat today's three steps.")
            return 0 if report["status"] == "success" else 1
        # Only completed steps can be skipped. Retry the interrupted or failed one.
        if report["steps"] and report["steps"][-1]["status"] in {"running", "interrupted", "failed"}:
            report["steps"].pop()
        log.info("Resuming %s after %d completed steps", day, len(report["steps"]))
    elif resume_only:
        log.error("No pipeline checkpoint for %s. No jobs started.", day)
        return 2
    else:
        report = {"date": str(day), "started_at": db.now_ist(), "steps": []}

    steps = report["steps"]
    if [step["command"] for step in steps] != list(STEPS[:len(steps)]):
        raise RuntimeError(f"Unexpected step order in {path}")
    for index in range(len(steps), len(STEPS)):
        command = STEPS[index]
        log.info("===== PIPELINE %d/%d | python -m gem_bids %s", index + 1, len(STEPS), command)
        step = {"command": command, "started_at": db.now_ist(), "status": "running"}
        steps.append(step)
        report["status"] = "running"
        _save(path, report)
        try:
            step.update(_run_step(s, day, command, full))
        except KeyboardInterrupt:
            step["status"] = "interrupted"
        except Exception as exc:
            log.exception("Pipeline step failed")
            step.update(status="failed", error=str(exc))
        step["finished_at"] = db.now_ist()
        status = step["status"]
        if status in {"failed", "interrupted"}:
            report["status"] = status
            _save(path, report)
            log.warning("Stopped at step %d. Resume with python daily_pipeline.py --resume-date %s",
                        index + 1, day)
            return 130 if status == "interrupted" else 2
        if status == "partial":
            log.warning("Step %d is partial. Continuing locally for review. %s", index + 1, step["notes"])
        _save(path, report)

    partial = any(step["status"] == "partial" for step in steps)
    report["status"] = "partial" if partial else "success"
    _save(path, report)
    log.info("Pipeline %s | structured export: %s", report["status"], steps[-1]["folder"])
    if partial:
        log.warning("Check partial steps before using this export: %s", path)
    return 1 if partial else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the daily GeM update, documents and structured export.")
    parser.add_argument("--dry-run", action="store_true", help="show the three steps without running them")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume-date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                      help="continue a saved pipeline from that day")
    mode.add_argument("--rerun", action="store_true", help="repeat today's pipeline, replacing today's daily files")
    listing = parser.add_mutually_exclusive_group()
    listing.add_argument("--full", action="store_true",
                         help="read the whole ongoing list in the daily step, on any day")
    listing.add_argument("--no-full", action="store_true",
                         help="never read the whole ongoing list, also not on Sunday")
    parser.add_argument("--no-auto-retry", action="store_true",
                        help="do NOT wait and resume by itself after a failed pipeline")
    parser.add_argument("--retry-wait-min", type=int, default=RETRY_WAIT_MIN, metavar="MIN",
                        help=f"minutes to wait before each auto-resume (default {RETRY_WAIT_MIN})")
    parser.add_argument("--max-attempts", type=int, default=RETRY_ATTEMPTS, metavar="N",
                        help=f"at most N tries in one launch (default {RETRY_ATTEMPTS})")
    args = parser.parse_args(argv)
    if args.dry_run:
        for i, command in enumerate(STEPS, 1):
            print(f"{i}/{len(STEPS)}  python -m gem_bids {command}")
        return 0

    settings = load_settings()
    _setup_logging(settings)
    day = args.resume_date or date.fromisoformat(db.now_ist()[:10])
    attempts = 1 if args.no_auto_retry else max(1, args.max_attempts)
    try:
        # Lock a separate file, never the bids database. Closing it (including
        # after a crash) releases the lock for the next scheduled invocation.
        # The lock is held across the auto-resume waits, so a scheduled run never
        # collides with a pipeline that is waiting to retry.
        with closing(sqlite3.connect(settings.log_dir / "daily_pipeline.lock", timeout=0)) as lock:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                log.error("Another daily pipeline is already running.")
                return 2
            # First try honours --rerun; auto-resume retries always continue (never rerun).
            full = True if args.full else (False if args.no_full else None)  # None = Sunday decides
            code = _run(settings, day, resume_only=args.resume_date is not None, rerun=args.rerun, full=full)
            for attempt in range(2, attempts + 1):
                # Only a failed STEP retries. Success, partial, Ctrl+C, a missing
                # checkpoint or a config mistake all stop here.
                if code != 2 or not _step_failed(settings, day):
                    break
                log.warning("Pipeline FAILED. Auto-resume attempt %d of %d after a %d-minute break.",
                            attempt, attempts, args.retry_wait_min)
                _wait(args.retry_wait_min)
                code = _run(settings, day, resume_only=False, rerun=False, full=full)
            if code == 2 and attempts > 1:
                log.error("Pipeline still failing after %d attempts. Stopping; run it again later.", attempts)
            return code
    except KeyboardInterrupt:
        log.warning("Interrupted. Run the pipeline again to resume.")
        return 130
    except Exception:
        log.exception("Unable to run the daily pipeline")
        return 2


if __name__ == "__main__":
    # Task Scheduler may launch the script from a different working directory.
    os.chdir(Path(__file__).resolve().parent)
    raise SystemExit(main())
