"""Turn one raw GeM listing record into a clean, validated row."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .client import BASE

BID_NO_RE = re.compile(r"^GEM/\d{4}/[BR]/\d+$")

# Fields we never store: personal e-mail of the buyer official who created the bid.
DROP_FIELDS = {"b.b_created_by"}

# Fields that change every run without meaning anything (excluded from change detection).
VOLATILE = {"_version_", "score"}


class ValidationError(ValueError):
    pass


def _one(rec: dict, key: str, default=None):
    """GeM (Solr) wraps almost every value in a 1-element list."""
    v = rec.get(key, default)
    if isinstance(v, list):
        return v[0] if v else default
    return v


def ist_iso(value: str | None) -> str | None:
    """GeM sends e.g. '2026-10-21T12:09:38Z' but the clock time is IST, not UTC.

    (The website renders it with timeZone 'UTC' to show the IST wall-clock.)
    We store it with the correct offset: '2026-10-21T12:09:38+05:30'.
    """
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", value)
    return f"{m.group(1)}+05:30" if m else None


def doc_path(bid_type: int, eval_type: int, b_id: int) -> str | None:
    """Mirror of the website's own JS that builds the document link."""
    if bid_type == 5:
        return f"/showdirectradocumentPdf/{b_id}"
    if bid_type == 2:
        # RA with schedule-wise evaluation -> HTML page listing schedules, not a PDF
        return None if eval_type and eval_type > 0 else f"/showradocumentPdf/{b_id}"
    return f"/showbidDocument/{b_id}"


def _clean_text(s: Any) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s or None


def _dedupe_title(title: str | None) -> str | None:
    """GeM repeats the item name once per schedule: 'A,A,A,B' -> 'A, B'."""
    if not title:
        return title
    parts: list[str] = []
    for p in (x.strip() for x in title.split(",")):
        if p and p not in parts:
            parts.append(p)
    return ", ".join(parts)


def normalize(rec: dict) -> dict:
    b_id = _one(rec, "b_id")
    bid_number = _clean_text(_one(rec, "b_bid_number"))
    if not isinstance(b_id, int):
        raise ValidationError(f"missing/invalid b_id: {b_id!r}")
    if not bid_number or not BID_NO_RE.match(bid_number):
        raise ValidationError(f"invalid bid number {bid_number!r} (b_id {b_id})")

    bid_type = int(_one(rec, "b_bid_type", 1) or 1)
    # verified against GeM's own Product/Service filters: b_type 0 = product, 1 = service
    b_type = _one(rec, "b_type")
    item_type = {0: "product", 1: "service"}.get(b_type)
    eval_type = int(_one(rec, "b_eval_type", 0) or 0)
    status_code = _one(rec, "b_status")
    parent_id = _one(rec, "b_id_parent")
    parent_no = _clean_text(_one(rec, "b_bid_number_parent"))

    end_at = ist_iso(_one(rec, "final_end_date_sort"))
    if not end_at:
        raise ValidationError(f"{bid_number}: missing end date")

    qty = _one(rec, "b_total_quantity")
    try:
        qty = int(qty) if qty is not None else None
    except (TypeError, ValueError):
        qty = None

    path = doc_path(bid_type, eval_type, b_id)
    raw = {k: v for k, v in rec.items() if k not in DROP_FIELDS}
    hash_src = {k: v for k, v in raw.items() if k not in VOLATILE}

    return {
        "bid_id": b_id,
        "bid_number": bid_number,
        "record_type": "RA" if bid_type in (2, 5) else "BID",
        "gem_bid_type": bid_type,
        "item_type": item_type,
        "parent_bid_id": parent_id if isinstance(parent_id, int) else None,
        "parent_bid_number": parent_no,
        "title": _dedupe_title(_clean_text(_one(rec, "bd_category_name") or _one(rec, "b_category_name"))),
        "boq_title": _clean_text(_one(rec, "bbt_title")),
        "category_id": _clean_text(_one(rec, "b_cat_id")),
        "quantity": qty,
        "ministry": _clean_text(_one(rec, "ba_official_details_minName")),
        "department": _clean_text(_one(rec, "ba_official_details_deptName")),
        "start_at": ist_iso(_one(rec, "final_start_date_sort")),
        "end_at": end_at,
        "gem_status_code": status_code,
        "is_cancelled": 1 if status_code in (3, 5) else 0,
        "is_high_value": 1 if _one(rec, "is_high_value") else 0,
        "is_rate_contract": 1 if _one(rec, "is_rc_bid") == 1 else 0,
        "is_global_tender": 1 if _one(rec, "ba_is_global_tendering") == 1 else 0,
        "is_limited_tender": 1 if _one(rec, "ba_is_limited_tendering") == 1 else 0,
        "is_single_packet": 1 if _one(rec, "ba_is_single_packet") == 1 else 0,
        "is_custom_item": 1 if _one(rec, "b_is_custom_item") == 1 else 0,
        "eval_type": eval_type,
        "doc_url": BASE + path if path else f"{BASE}/list-ra-schedules/{b_id}",
        "doc_path": path,
        "parent_doc_path": f"/showbidDocument/{parent_id}" if isinstance(parent_id, int) else None,
        "raw_json": json.dumps(raw, ensure_ascii=False, sort_keys=True),
        "content_hash": hashlib.sha1(
            json.dumps(hash_src, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
    }
