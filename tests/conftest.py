import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_bytes():
    return lambda name: (FIXTURES / name).read_bytes()


@pytest.fixture
def listing_record():
    """One record exactly as /all-bids-data returns it (Solr style: values in lists)."""
    return {
        "id": "10055636",
        "b_id": [10055636],
        "b_bid_number": ["GEM/2026/R/755195"],
        "b_category_name": ["Repair and Overhauling Service - Multifunction Machines MFM"],
        "bd_category_name": ["Repair and Overhauling Service - Multifunction Machines MFM; Buyer Premises"],
        "b_total_quantity": [1],
        "b_status": [1],
        "b_bid_type": [2],
        "b_type": [1],
        "b_eval_type": [0],
        "final_start_date_sort": ["2026-10-20T12:00:00Z"],
        "final_end_date_sort": ["2026-10-21T12:09:38Z"],
        "b_bid_number_parent": ["GEM/2026/B/8141888"],
        "b_id_parent": [10013378],
        "is_high_value": [False],
        "is_rc_bid": [0],
        "ba_is_global_tendering": [0],
        "b_cat_id": ["services_home_gene"],
        "b.b_created_by": ["someone@example.gov.in"],
        "ba_official_details_minName": ["Ministry of Defence"],
        "ba_official_details_deptName": ["Department of Defence"],
    }
