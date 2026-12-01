"""The predefined columns (gem_bids/schema.py) and label matching."""

from gem_bids import schema
from gem_bids.db import PROMOTED_COLS
from gem_bids.pdf_parser import column_for, map_columns, parse_pdf


def test_column_names_are_unique():
    names = [c.name for c in schema.COLUMNS]
    assert len(names) == len(set(names))
    assert PROMOTED_COLS == names


def test_label_spelling_variants_map_to_one_column():
    for label in ("MSE Relaxation for Years Of Experience and Turnover",
                  "MSE Relaxation for Years of Experience and Turnover",
                  "MSE Relaxation for Years Of Experience",
                  "MSE Exemption for Years Of Experience and Turnover"):
        assert column_for("Bid Details", label).name == "mse_relaxation"
    assert column_for("Bid Details", "Minimum Average Annual Turnover of the bidder (For 3 Years)").name \
        == "min_turnover_lakh"
    assert column_for("Bid Details", "Minimum Average Annual Turnover of the bidder (For 3 Financial Years)").name \
        == "min_turnover_lakh"


def test_cmc_labels_map_to_columns():
    assert column_for("Comprehensive Maintenance", "Comprehensive Maintenance ( Minimum Percentage )").name \
        == "cmc_min_pct"
    assert column_for("Comprehensive Maintenance", "Comprehensive Maintenance ( Maximum Percentage )").name \
        == "cmc_max_pct"
    assert column_for("Comprehensive Maintenance", "Comprehensive Maintenance Duration (Post Warranty)").name \
        == "cmc_duration"
    assert column_for("Bid Details", "Comprehensive Maintenance Charges Required").name == "cmc_required"
    assert column_for("Comprehensive Maintenance", "Warranty of required product").name == "warranty_period"


def test_section_decides_generic_labels():
    assert column_for("EMD Detail", "Advisory Bank").name == "emd_advisory_bank"
    assert column_for("ePBG Detail", "Advisory Bank").name == "epbg_advisory_bank"
    assert column_for("Bid Details", "Some label nobody mapped") is None


def test_types_are_converted():
    out = map_columns({"Bid Details": {
        "Bid End Date/Time": "18-09-2026 13:00:00",
        "Number of Auto Extension count": "1",
        "Minimum Average Annual Turnover of the bidder (For 3 Years)": "1.5 Crore",
        "Bid to RA enabled": "No",
        "Office Name": "***********",
    }})
    assert out["end_at"] == "2026-09-18T13:00:00+05:30"
    assert out["auto_extension_count"] == 1
    assert out["min_turnover_lakh"] == 150
    assert out["bid_to_ra"] == 0
    assert "office_name" not in out  # masked -> not stored


def test_every_column_present_in_output(fixture_bytes):
    p = parse_pdf(fixture_bytes("bid_service_emd.pdf"))["promoted"]
    assert list(p) == [c.name for c in schema.COLUMNS]  # same keys, same order, every time
    assert p["ra_qualification_rule"] == "H1-Highest Priced Bid Elimination"
    assert p["emd_advisory_bank"] == "State Bank of India"
    assert p["epbg_duration_months"] == 14
    assert p["mse_price_margin_pct"] == 15
