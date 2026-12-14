"""Offline tests of the standalone controller, with all writes under tmp_path."""

import json
from pathlib import Path
import sqlite3

import pytest

import daily_pipeline as controller
from gem_bids import daily, db, pipeline
from gem_bids.client import GemClient, ONGOING


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("GEM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(controller, "_setup_logging", lambda s: None)
    monkeypatch.setattr(db, "now_ist", lambda: "2026-12-14T01:00:00+05:30")  # Monday
    monkeypatch.setattr(daily, "CANCEL_LOOKBACK_DAYS", 1)
    return controller.load_settings()


def report(settings):
    return json.loads((settings.log_dir / "daily_pipeline_2026-12-14.json").read_text(encoding="utf-8"))


def test_dry_run_has_no_side_effects(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEM_DATA_DIR", str(tmp_path / "unused"))
    assert controller.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "1/3  python -m gem_bids daily",
        "2/3  python -m gem_bids docs",
        "3/3  python -m gem_bids export --format structured",
    ]
    assert not (tmp_path / "unused").exists()


def test_real_pipeline_with_offline_gem(settings, monkeypatch, listing_record, fixture_bytes):
    # Exercise the real database, parser, both document passes and structured export.
    listing_record.update(b_bid_type=[1], b_id=[9864907], b_bid_number=["GEM/2026/B/8012166"],
                          b_id_parent=[], b_bid_number_parent=[],
                          final_start_date_sort=["2026-12-13T15:00:00Z"],
                          final_end_date_sort=["2099-12-24T15:00:00Z"])

    def page(self, status, page, *args, **kwargs):
        rows = [listing_record] if status == ONGOING and page == 1 else []
        return {"numFound": len(rows), "start": 0, "docs": rows}

    monkeypatch.setattr(GemClient, "list_page", page)
    monkeypatch.setattr(GemClient, "download_pdf", lambda self, path: fixture_bytes("bid_no_emd.pdf"))
    assert controller.main([]) == 0
    result = report(settings)
    assert result["status"] == "success"
    assert [s["run_id"] for s in result["steps"][:2]] == [1, 2]   # daily, docs (export has no run id)
    out = Path(result["steps"][-1]["folder"])
    record = json.loads((out / "bids.jsonl").read_bytes())
    assert record["listing"]["bid_number"] == "GEM/2026/B/8012166"
    assert record["document"]["parse_status"] == "ok"
    assert (settings.export_dir / "daily_2026-12-14" / "closed_bids.json").exists()
    assert controller.main([]) == 0
    assert report(settings) == result


def test_errors_are_reported_even_when_docs_reports_success(settings, monkeypatch):
    def record(s):
        con = db.connect(s.db_path)
        run_id = db.start_run(con, "documents")
        db.finish_run(con, run_id, "success", error_count=1, notes="parse_failed=1")
        con.close()
        return run_id

    monkeypatch.setattr(pipeline, "sync_documents", record)
    assert controller._run_step(settings, None, "docs")["status"] == "partial"


@pytest.mark.parametrize("failure,code", [("failed", 2), ("interrupted", 130)])
def test_only_unfinished_steps_resume_even_across_midnight(settings, monkeypatch, failure, code):
    calls = []

    def step(s, day, command, full=None):
        assert day.isoformat() == "2026-12-14"
        calls.append(command)
        if len(calls) == 2:
            if failure == "interrupted":
                raise KeyboardInterrupt
            return {"status": "failed"}
        if command == "daily":
            return {"status": "partial", "notes": "incomplete list"}
        return {"status": "success", "folder": "test"}

    monkeypatch.setattr(controller, "_run_step", step)
    assert controller.main(["--no-auto-retry"]) == code  # auto-retry is covered by its own tests
    assert calls == ["daily", "docs"]
    assert report(settings)["status"] == failure
    monkeypatch.setattr(db, "now_ist", lambda: "2026-12-15T01:00:00+05:30")
    assert controller.main(["--resume-date", "2026-12-14"]) == 1
    assert calls[2:] == ["docs", "export --format structured"]
    assert report(settings)["status"] == "partial"


@pytest.mark.parametrize("flag,expected", [([], None), (["--full"], True), (["--no-full"], False)])
def test_full_listing_flags_reach_the_daily_step(settings, monkeypatch, flag, expected):
    seen = []
    monkeypatch.setattr(controller, "_run_step",
                        lambda s, day, command, full=None: (seen.append((command, full)),
                                                            {"status": "success", "folder": "t"})[1])
    assert controller.main(flag) == 0
    assert seen[0] == ("daily", expected)          # Sunday decides only when no flag is given


def test_failed_pipeline_waits_then_resumes_by_itself(settings, monkeypatch):
    waits, attempts = [], []
    monkeypatch.setattr(controller, "_wait", lambda minutes: waits.append(minutes))

    def step(s, day, command, full=None):
        attempts.append(command)
        # fail the very first step on the first two tries, then succeed
        if command == "daily" and len([c for c in attempts if c == "daily"]) <= 2:
            return {"status": "failed"}
        return {"status": "success", "folder": "test"}

    monkeypatch.setattr(controller, "_run_step", step)
    assert controller.main([]) == 0            # succeeds on the third try
    assert waits == [60, 60]                    # two 1-hour breaks before the two auto-resumes
    assert report(settings)["status"] == "success"


def test_auto_retry_stops_after_max_attempts(settings, monkeypatch):
    waits = []
    monkeypatch.setattr(controller, "_wait", lambda minutes: waits.append(minutes))
    monkeypatch.setattr(controller, "_run_step", lambda s, day, command, full=None: {"status": "failed"})
    assert controller.main(["--max-attempts", "3"]) == 2   # still failed after 3 tries
    assert waits == [60, 60]                                 # waited twice (between 3 tries)


def test_partial_and_ctrl_c_never_auto_retry(settings, monkeypatch):
    waits = []
    monkeypatch.setattr(controller, "_wait", lambda minutes: waits.append(minutes))
    # partial: data is kept, no retry
    monkeypatch.setattr(controller, "_run_step",
                        lambda s, day, command, full=None: {"status": "partial", "notes": "x"}
                        if command == "daily" else {"status": "success", "folder": "test"})
    assert controller.main([]) == 1
    assert waits == []
    # Ctrl+C: user stopped on purpose, no retry
    monkeypatch.setattr(controller, "_run_step", _raise_keyboard_interrupt)
    assert controller.main(["--rerun"]) == 130
    assert waits == []


def test_no_auto_retry_flag(settings, monkeypatch):
    waits = []
    monkeypatch.setattr(controller, "_wait", lambda minutes: waits.append(minutes))
    monkeypatch.setattr(controller, "_run_step", lambda s, day, command, full=None: {"status": "failed"})
    assert controller.main(["--no-auto-retry"]) == 2
    assert waits == []


def _raise_keyboard_interrupt(s, day, command, full=None):
    raise KeyboardInterrupt


def test_missing_checkpoint_and_overlapping_runs_do_not_start(settings):
    assert controller.main(["--resume-date", "2026-12-13"]) == 2
    lock = sqlite3.connect(settings.log_dir / "daily_pipeline.lock")
    try:
        lock.execute("BEGIN EXCLUSIVE")
        assert controller.main([]) == 2
        assert not settings.db_path.exists()
    finally:
        lock.close()
