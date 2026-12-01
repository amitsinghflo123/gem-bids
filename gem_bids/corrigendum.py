"""Parse GeM's "View Corrigendum" HTML into a list of changes.

A corrigendum is GeM's official amendment of a published bid. The bid PDF is
NOT re-issued, so after an extension the PDF still shows the original end /
opening dates; the corrigendum list is where the current ones are stated:

    Modified On: 2026-10-15 14:09:29   Bid extended to 2026-10-24 09:00:00
                                       Bid Opening Date: 2026-10-25 09:00:00
    Modified On: 2026-10-06 15:32:09   Bid extended to 2026-10-09 12:00:00 (Auto Extension)
    Modified On: 2026-10-16 12:08:46   Download  -> /bidding/bid/showcorrigendumpdf/<id>/<bid>

Download entries are corrigendum PDFs (new terms, specifications, ATC); they are
fetched and parsed like bid documents.
"""

from __future__ import annotations

import html
import re
from typing import Any

WELL_RE = re.compile(r'<div class="well">(.*?)<div class="clearfix"></div>\s*</div>', re.S)
DT_RE = r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})"
PDF_LINK_RE = re.compile(r'href="(/bidding/bid/showcorrigendumpdf/(\d+)/\d+)"')


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _ist(date: str, time: str) -> str:
    return f"{date}T{time}+05:30"


def parse_corrigenda(page: str) -> list[dict[str, Any]]:
    """-> newest first, one dict per corrigendum:
    {modified_on, change: extension|document|other, new_end_at, new_opening_at,
     auto_extension, doc_path, corrigendum_id, text}
    """
    if not page or page.strip() == "0":
        return []
    page = page.split("<!-- Modal", 1)[0]  # the rest is pop-up markup / scripts
    out: list[dict[str, Any]] = []
    for well in WELL_RE.findall(page):
        txt = _text(well)
        mod = re.search(r"Modified On:\s*" + DT_RE, txt)
        if mod:
            out.append({"modified_on": _ist(*mod.groups()), "change": "other", "new_end_at": None,
                        "new_opening_at": None, "auto_extension": 0, "doc_path": None,
                        "corrigendum_id": None, "text": ""})
        if not out:
            continue  # content before the first "Modified On" (should not happen)
        cur = out[-1]
        rest = re.sub(r"Modified On:\s*" + DT_RE, "", txt).strip()
        if rest:
            cur["text"] = (cur["text"] + " " + rest).strip()
        ext = re.search(r"Bid extended to\s*" + DT_RE, txt)
        if ext:
            cur["change"], cur["new_end_at"] = "extension", _ist(*ext.groups())
        opening = re.search(r"Bid Opening Date:\s*" + DT_RE, txt)
        if opening:
            cur["new_opening_at"] = _ist(*opening.groups())
        if "Auto Extension" in txt:
            cur["auto_extension"] = 1
        link = PDF_LINK_RE.search(well)
        if link:
            cur["change"] = "document" if cur["change"] == "other" else cur["change"]
            cur["doc_path"], cur["corrigendum_id"] = link.group(1), int(link.group(2))
    return out
