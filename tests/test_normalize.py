import json

import pytest

from gem_bids.normalize import ValidationError, doc_path, ist_iso, normalize


def test_ist_time_is_not_utc():
    # GeM's 'Z' is really IST wall-clock time
    assert ist_iso("2026-10-21T12:09:38Z") == "2026-10-21T12:09:38+05:30"
    assert ist_iso(None) is None
    assert ist_iso("garbage") is None


def test_doc_links_match_website_rules():
    assert doc_path(1, 0, 5) == "/showbidDocument/5"
    assert doc_path(2, 0, 5) == "/showradocumentPdf/5"
    assert doc_path(5, 0, 5) == "/showdirectradocumentPdf/5"
    assert doc_path(2, 1, 5) is None  # schedule-wise RA: HTML page, no PDF


def test_normalize_ra_record(listing_record):
    row = normalize(listing_record)
    assert row["bid_number"] == "GEM/2026/R/755195"
    assert row["record_type"] == "RA"
    assert row["item_type"] == "service"
    assert row["parent_bid_number"] == "GEM/2026/B/8141888"
    assert row["doc_path"] == "/showradocumentPdf/10055636"
    assert row["parent_doc_path"] == "/showbidDocument/10013378"
    assert row["end_at"] == "2026-10-21T12:09:38+05:30"
    assert row["quantity"] == 1
    assert row["is_cancelled"] == 0


def test_personal_email_never_stored(listing_record):
    row = normalize(listing_record)
    assert "someone@example.gov.in" not in row["raw_json"]
    assert "b.b_created_by" not in json.loads(row["raw_json"])


def test_cancelled_flag(listing_record):
    listing_record["b_status"] = [3]
    assert normalize(listing_record)["is_cancelled"] == 1


@pytest.mark.parametrize("field,value", [
    ("b_bid_number", ["NOT-A-BID"]),
    ("b_id", ["abc"]),
    ("final_end_date_sort", [None]),
])
def test_invalid_records_rejected(listing_record, field, value):
    listing_record[field] = value
    with pytest.raises(ValidationError):
        normalize(listing_record)


def test_repeated_title_is_deduplicated(listing_record):
    listing_record["bd_category_name"] = ["Silica Gel (V2),Silica Gel (V2),Silica Gel (V2), Blue Dye"]
    assert normalize(listing_record)["title"] == "Silica Gel (V2), Blue Dye"


def test_missing_value_stays_missing(listing_record):
    del listing_record["b_type"]
    del listing_record["ba_official_details_minName"]
    row = normalize(listing_record)
    assert row["item_type"] is None  # unknown, not guessed
    assert row["ministry"] is None
