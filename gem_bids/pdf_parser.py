"""Extract text and structured fields from GeM bid / RA document PDFs.

GeM documents are bilingual tables: "<Hindi label>/<English label> | <value>".
The Hindi glyphs come out garbled (custom font encoding) so we keep only the
English part of each label. Values are almost always English.

Speed matters (tens of thousands of PDFs), so instead of PyMuPDF's generic
`find_tables()` (~3 s/page) we rebuild the table grid from the short vertical
cell borders the PDF draws (~0.1 s/document).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pymupdf

from . import schema

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f]")
SNAP = 3.0  # points; borders closer than this are treated as the same line

# Column headers in grid tables whose values are names of people -> never stored.
PERSON_COLUMNS = re.compile(r"consignee\s*reporting|reporting\s*/?\s*officer", re.I)


# --------------------------------------------------------------------- helpers
def clean(s: str | None) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)  # 'ﬁ' ligature -> 'fi', full-width -> ASCII
    return re.sub(r"\s+", " ", CTRL_RE.sub("", s)).strip()


def english_label(label: str) -> str:
    """'मंत्रालय/राज्य का नाम/Ministry/State Name' -> 'Ministry/State Name'."""
    label = clean(label)
    parts = label.split("/")
    keep: list[str] = []
    for seg in reversed(parts):
        if all(ord(ch) < 128 for ch in seg) and re.search(r"[A-Za-z]", seg):
            keep.insert(0, seg)
        else:
            break
    # garbled Hindi sometimes decodes to ASCII junk like 'V % W ' -> drop it
    while len(keep) > 1 and not re.search(r"[A-Za-z]{3}", keep[0]):
        keep.pop(0)
    out = clean("/".join(keep))
    if out:
        return out
    # no clean English tail: drop non-ASCII and see what is left
    ascii_only = clean(re.sub(r"[^\x20-\x7e]", " ", label))
    return ascii_only if re.search(r"[A-Za-z]{3}", ascii_only) else ""


def _cluster(values: list[float]) -> list[float]:
    out: list[float] = []
    for v in sorted(values):
        if not out or v - out[-1] > SNAP:
            out.append(v)
    return out


# ------------------------------------------------------------ page elements
DEVANAGARI_RE = re.compile("[ऀ-ॿ]")
PAGE_NOISE_RE = re.compile(
    r"^(\d+\s*/\s*\d+|(Bid|RA)\s*Number\s*:.*|Dated\s*:.*|(Bid|RA)\s*Document|Powered by TCPDF.*)$", re.I)


@dataclass
class Row:
    page: int
    y0: float
    cells: list[str] = field(default_factory=list)
    kind: str = "row"  # row (table cells) | heading | text (paragraph)
    y1: float = 0.0
    size: float = 0.0             # font size (text outside tables only)
    raw_ends_space: bool = True   # False when a line ends mid-word ("FAILING W" + "HICH")
    clause: bool = False          # paragraph starts with a clause marker: "1. ", "(a). "


def english_text(s: str) -> str:
    """Bilingual paragraph -> its English part (text after the last Hindi glyph)."""
    s = clean(s)
    last = None
    for m in DEVANAGARI_RE.finditer(s):
        last = m
    if last:
        s = s[last.end():]
        s = re.sub(r"^[^A-Za-z0-9*(]+", "", s)  # leftover '/', '।', garbled marks
    return clean(s)


def _bold_ratio(spans: list[tuple], rect: tuple[float, float, float, float]) -> float:
    """Share of Latin letters inside rect that are set in a bold font."""
    x0, y0, x1, y1 = rect
    bold = total = 0
    for sx0, sy0, sx1, sy1, text, is_bold in spans:
        cx, cy = (sx0 + sx1) / 2, (sy0 + sy1) / 2
        if x0 - 1 <= cx <= x1 + 1 and y0 - 1 <= cy <= y1 + 1:
            n = sum(c.isascii() and c.isalpha() for c in text)
            total += n
            bold += n if is_bold else 0
    return bold / total if total else 0.0


def _page_rows(page: pymupdf.Page, pno: int) -> list[Row]:
    """Everything on one page in reading order: table rows (from the drawn
    cell borders), headings and paragraphs (text outside the tables)."""
    ph = page.rect.height
    vsegs: list[tuple[float, float, float]] = []  # (x, y0, y1)
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "re":
                r = it[1]
                if r.width < 2 and 5 < r.height < ph * 0.6:
                    vsegs.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
            elif it[0] == "l":
                a, b = it[1], it[2]
                if abs(a.x - b.x) < 1 and 5 < abs(a.y - b.y) < ph * 0.6:
                    vsegs.append((a.x, min(a.y, b.y), max(a.y, b.y)))

    # group borders into horizontal bands (= table rows) by their y-extent
    bands: list[dict[str, Any]] = []
    for x, y0, y1 in sorted(vsegs, key=lambda s: (s[1], s[2])):
        for b in bands:
            if abs(b["y0"] - y0) <= SNAP and abs(b["y1"] - y1) <= SNAP:
                b["xs"].append(x)
                break
        else:
            bands.append({"y0": y0, "y1": y1, "xs": [x]})

    # A band that encloses other bands is an outer box (EMD sub-table, or a
    # cell spanning several rows such as the spec group "Generic"), not a row.
    def _encloses(a, b):
        return (a is not b and b["y0"] >= a["y0"] - SNAP and b["y1"] <= a["y1"] + SNAP
                and (b["y1"] - b["y0"]) < (a["y1"] - a["y0"]) - SNAP)

    outer = [a for a in bands if any(_encloses(a, b) for b in bands)]
    bands = [a for a in bands if not any(a is o for o in outer)]

    words = page.get_text("words")  # x0,y0,x1,y1,text,block,line,wno
    spans = []
    blocks = page.get_text("dict")["blocks"]
    for blk in blocks:
        for ln in blk.get("lines", []):
            for sp in ln["spans"]:
                if sp["text"].strip():
                    spans.append((*sp["bbox"], sp["text"], bool(sp["flags"] & 16) or "Bold" in sp["font"]))

    def words_in(x0, y0, x1, y1) -> str:
        ws = [w for w in words
              if x0 - 1 <= (w[0] + w[2]) / 2 <= x1 + 1 and y0 - 1 <= (w[1] + w[3]) / 2 <= y1 + 1]
        ws.sort(key=lambda w: (w[5], w[6], w[7]))
        return clean(" ".join(w[4] for w in ws))

    rows: list[Row] = []
    for b in sorted(bands, key=lambda b: b["y0"]):
        xs = _cluster(b["xs"])
        if len(xs) < 2:
            continue
        edges = [(xs[i], xs[i + 1]) for i in range(len(xs) - 1) if xs[i + 1] - xs[i] > 6]
        if not edges:
            continue
        cells = [words_in(x0, b["y0"], x1, b["y1"]) for x0, x1 in edges]
        # a cell that spans several rows on the left (spec group like "Generic")
        group = None
        for a in sorted((o for o in outer if _encloses(o, b)), key=lambda o: o["y1"] - o["y0"]):
            left = [x for x in _cluster(a["xs"]) if x < xs[0] - SNAP]
            if left and xs[0] - left[-1] > 20:
                group = words_in(left[-1], a["y0"], xs[0], a["y1"])
                break
        if group is not None:
            cells.insert(0, group)
        if len(cells) == 1:
            kind = "text" if (cells[0].endswith(".") or cells[0].startswith("*") or len(cells[0]) > 100) else "heading"
            rows.append(Row(pno, b["y0"], cells, kind))
        else:
            rows.append(Row(pno, b["y0"], cells))

    # text outside the tables: headings (short, bold) and paragraphs
    for blk in blocks:
        if blk.get("type") != 0:
            continue
        x0, y0, x1, y1 = blk["bbox"]
        cy = (y0 + y1) / 2
        if any(b["y0"] - 1 <= cy <= b["y1"] + 1 for b in bands):
            continue
        raw = " ".join("".join(sp["text"] for sp in ln["spans"]) for ln in blk["lines"])
        txt = english_text(raw)
        if not txt or PAGE_NOISE_RE.match(txt) or PAGE_NOISE_RE.match(clean(raw)):
            continue
        # a heading is short and bold; bold sentences ("... labour laws,") and
        # bracketed notes ("(Minimum 50% ... Local Content ...)") are paragraphs
        heading = (len(txt) <= 120 and _bold_ratio(spans, (x0, y0, x1, y1)) >= 0.8
                   and not txt.endswith((",", ";", ":")) and not clean(raw).startswith("("))
        size = blk["lines"][0]["spans"][0]["size"] if blk["lines"] and blk["lines"][0]["spans"] else 0.0
        rows.append(Row(pno, y0, [txt], "heading" if heading else "text", y1, size,
                        raw.rstrip("\n").endswith(" "), bool(CLAUSE_RE.match(clean(raw)))))

    rows.sort(key=lambda r: r.y0)
    return rows


def _merge_wrapped_headings(rows: list[Row]) -> list[Row]:
    """A heading that wraps onto a second line arrives as two blocks; join them.

    Wrapped lines touch or overlap (gap < 3 pt) and share the font size; separate
    headings are far apart. A line ending without a space was cut mid-word.
    """
    out: list[Row] = []
    for r in rows:
        prev = out[-1] if out else None
        if (prev and r.kind == prev.kind == "heading" and r.page == prev.page and prev.size
                and abs(r.size - prev.size) < 0.5 and r.y0 - prev.y1 < 3
                and not prev.cells[0].rstrip().endswith((".", ":"))):
            joiner = " " if prev.raw_ends_space else ""
            prev.cells = [clean(prev.cells[0] + joiner + r.cells[0])]
            prev.y1, prev.raw_ends_space = r.y1, r.raw_ends_space
            continue
        out.append(r)
    return out


def _page_links(page: pymupdf.Page, pno: int) -> list[dict]:
    out = []
    for ln in page.get_links():
        uri = ln.get("uri")
        if uri and uri.startswith("http"):
            out.append({"page": pno + 1, "text": english_text(page.get_textbox(ln["from"])) or None, "url": uri})
    return out


# --------------------------------------------------------------- field logic
def _num(s: str | None) -> float | None:
    if not s:
        return None
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s)
    return float(m.group(0).replace(",", "")) if m else None


def _lakh(s: str | None) -> float | None:
    """'290 Lakh (s)' -> 290.0 ; '1.5 Crore' -> 150.0 ; plain rupees -> /1e5."""
    v = _num(s)
    if v is None:
        return None
    low = (s or "").lower()
    if "crore" in low:
        return v * 100
    if "lakh" in low:
        return v
    return v / 1e5


def _dt(s: str | None) -> str | None:
    """'21-09-2026 15:00:00' (IST) -> '2026-09-21T15:00:00+05:30'."""
    if not s:
        return None
    m = re.search(r"(\d{2})\s*-\s*(\d{2})\s*-\s*(\d{4})\s+(\d{2}:\d{2}(?::\d{2})?)", s)
    if not m:
        return None
    d, mo, y, t = m.groups()
    if len(t) == 5:
        t += ":00"
    try:
        datetime.strptime(f"{y}-{mo}-{d} {t}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return f"{y}-{mo}-{d}T{t}+05:30"


def _yes_no(s: str | None) -> int | None:
    if not s:
        return None
    low = s.strip().lower()
    if low.startswith("yes"):
        return 1
    if low.startswith("no"):
        return 0
    return None


def _norm(s: str) -> str:
    """'Years Of Experience/Turnover' -> 'years of experience turnover' (for label matching)."""
    return re.sub(r"[^a-z0-9%+]+", " ", s.lower()).strip()


def column_for(section: str, label: str) -> "schema.Column | None":
    """The predefined column a PDF label belongs to (see gem_bids/schema.py)."""
    nl = _norm(label)
    for col in schema.COLUMNS:
        if not col.labels:
            continue
        if col.section and not section.startswith(col.section):
            continue
        if any(nl.startswith(_norm(alias)) for alias in col.labels):
            return col
    return None


def _convert(col: "schema.Column", value: str) -> Any:
    if col.type in ("int", "number"):
        v = _num(value)
        return int(v) if (v is not None and col.type == "int") else v
    if col.type == "yesno":
        return _yes_no(value)
    if col.type == "datetime":
        return _dt(value)
    if col.type == "lakh":
        return _lakh(value)
    if col.type == "masked_text":
        return None if set(value) <= {"*", " "} else value
    return value


def map_columns(sections: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Apply the schema: every label -> its predefined column (first match wins)."""
    out: dict[str, Any] = {}
    for section, kv in sections.items():
        for label, value in kv.items():
            if isinstance(value, dict) or not value:
                continue  # specification groups stay in `sections`
            col = column_for(section, label)
            if col and col.name not in out:
                v = _convert(col, value)
                if v is not None:
                    out[col.name] = v
    return out


def _contact_email(sections: dict[str, dict[str, Any]], who: str) -> str | None:
    """'HOD Email id :a@gov.in Buyer Email id: b@gov.in' -> the address after '<who> Email id'."""
    for kv in sections.values():
        for label, value in kv.items():
            if isinstance(value, str) and label.lower().startswith("contact details of grievance"):
                m = re.search(rf"{who}\s*Email\s*id\s*:\s*({EMAIL_RE.pattern})", value, re.I)
                return m.group(1).lower() if m else None
    return None


def _promote(sections: dict[str, dict[str, Any]], tables: list[dict], texts: dict[str, list[str]],
             links: list[dict], text: str) -> dict[str, Any]:
    """Fill every predefined column (schema.COLUMNS); missing ones are None."""
    values = map_columns(sections)
    head_no = re.search(r"(?:Bid|RA)\s*Number\s*:\s*(GEM/\d{4}/[BR]/\d+)", text)
    head_dt = re.search(r"Dated\s*:\s*(\d{2}-\d{2}-\d{4})", text)

    locations: list[str] = []
    consignees: list[dict] = []
    for t in tables:
        heads = [h.lower() for h in t["headers"]]
        if not any(h.startswith("address") for h in heads):
            continue
        for r in t["rows"]:
            c: dict[str, Any] = {}
            for h, v in zip(t["headers"], r):
                hl = h.lower()
                if not v or "[removed]" in h or hl.startswith("s.n"):
                    continue
                if hl.startswith("address"):
                    v = clean(re.sub(r"\*+", " ", v))
                    c["address"] = v
                    pin = re.match(r"^(\d{6})\b", v)
                    c["pincode"] = pin.group(1) if pin else None
                    if v and v not in locations:
                        locations.append(v)
                elif "quantity" in hl or hl.startswith("number of"):
                    c["quantity"] = _num(v)
                elif "delivery" in hl:
                    c["delivery_days"] = _num(v)
                else:
                    c[h] = v
            if c.get("address"):
                consignees.append(c)

    buyer_terms = "\n".join(
        f"{sec.split(' > ', 1)[1] if ' > ' in sec else sec}: {' '.join(paras)}"
        for sec, paras in texts.items() if sec.startswith("Buyer Added Bid Specific")
    ) or None
    lc = re.search(r"Minimum\s+(\d+(?:\.\d+)?)\s*%\s+and\s+(\d+(?:\.\d+)?)\s*%\s+Local\s+Content", text, re.I)
    split = re.search(r"Bid splitting ([a-z ]+?)\s*\.", text, re.I)
    # "Beneficiary :" then the beneficiary's lines, up to the bid-splitting note / next section
    ben = re.search(r"Beneficiary\s*:\s*(.+?)(?:Bid splitting|MII Purchase Preference|\n\s*\n|$)", text, re.S)
    beneficiary = None
    if ben:
        lines = [clean(l) for l in ben.group(1).splitlines()]
        beneficiary = " ".join(l for l in lines if l and not DEVANAGARI_RE.search(l)) or None

    emd_req = sections.get("EMD Detail", {}).get("Required")
    epbg_req = sections.get("ePBG Detail", {}).get("Required")
    values.update({
        "doc_number": head_no.group(1) if head_no else None,
        "doc_dated": (lambda m: f"{m[6:10]}-{m[3:5]}-{m[0:2]}")(head_dt.group(1)) if head_dt else None,
        "emd_required": _yes_no(emd_req) if emd_req else (1 if values.get("emd_amount_inr") else None),
        "epbg_required": _yes_no(epbg_req) if epbg_req else (1 if values.get("epbg_percent") else None),
        "consignee_locations": locations,
        "consignees": consignees,
        "local_content_class1_pct": float(lc.group(1)) if lc else None,
        "local_content_class2_pct": float(lc.group(2)) if lc else None,
        "bid_splitting": clean(split.group(1)).lower() if split else None,
        "emd_beneficiary": beneficiary,
        "buyer_email": _contact_email(sections, "Buyer"),
        "hod_email": _contact_email(sections, "HOD"),
        "buyer_terms": buyer_terms,
        "attachments": links,
    })
    return {col.name: values.get(col.name) for col in schema.COLUMNS}


TEXT_LABELS = [
    "RA Start Date/Time", "RA End Date/Time", "Bid End Date/Time", "Bid Opening Date/Time",
    "Ministry/State Name", "Department Name", "Organisation Name", "Office Name",
    "Item Category", "Auto Extension", "Contract Period", "Total Quantity",
    "MSE Exemption for Years Of Experience and Turnover",
    "Startup Exemption for Years Of Experience and Turnover",
    "MSE Relaxation for Years Of Experience and Turnover",
    "Startup Relaxation for Years Of Experience and Turnover",
]
_TEXT_LABEL_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(l).replace(r"\ ", r"\s+") for l in TEXT_LABELS) + r")\s*$",
    re.I | re.M,
)


def _text_fields(text: str) -> dict[str, str]:
    """Fallback for layouts without table borders: a known label on its own
    line, value on the following lines up to the next known label/blank block."""
    text = clean_keep_lines(text)
    out: dict[str, str] = {}
    matches = list(_TEXT_LABEL_RE.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[m.end():end]
        chunk = re.split(r"\n\s*\n|\n\s*\d+\.\s", chunk, maxsplit=1)[0]  # stop at blank line / numbered clause
        label = next(l for l in TEXT_LABELS if l.lower() == clean(m.group(1)).lower())
        val = clean(chunk)
        if val and label not in out:
            out[label] = val
    return out


def clean_keep_lines(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = CTRL_RE.sub("", s)
    return "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n"))


GENERIC_LABELS = {"required", "amount", "advisory bank", "percentage", "duration"}


HEADER_VALUES = {"values", "bid requirement (allowed values)", "specification name"}
# GeM's fixed section headings (an item heading is anything else)
# left cell that is only a list marker: a, b), xiv, IV., 3., "S No" (lower-case letters only,
# so real two-letter labels such as "OS" or "PC" stay label -> value)
LIST_MARKER_RE = re.compile(r"^(\(?[a-z]{1,2}[.)]?|\(?(?:[ivxlc]{1,6}|[IVXLC]{1,6})[.)]?|\d{1,3}[.)]?|S\.?\s?N\s?o\.?)$")
CLAUSE_RE = re.compile(r"^(\(?\d{1,2}\)?[.)]\s|\(?[a-z]\)\.?\s?)")
STANDARD_SECTIONS = {"Bid Details", "EMD Detail", "ePBG Detail", "MII Purchase Preference",
                     "MSE Purchase Preference", "RA Details", "Document"}


def _unique(d: dict, key: str) -> str:
    k, n = key, 2
    while k in d:
        k = f"{key} ({n})"
        n += 1
    return k


def parse_pdf(data: bytes, strip_emails: bool = True) -> dict[str, Any]:
    """Return everything in one bid / RA PDF, structure-wise.

    sections: {"Bid Details": {"Bid End Date/Time": "...", ...},
               "EMD Detail": {"Required": "No"},
               "Technical Specifications": {"Generic": {"Colour": "Blue", ...}, ...}, ...}
    texts:    {"Buyer Added Bid Specific Terms and Conditions > 3. Warranty": ["Warranty period ..."], ...}
              paragraphs (terms, notes, disclaimers) under the heading they appear in
    tables:   [{"section", "headers": [...], "rows": [[...], ...]}, ...]  consignees, schedules, specs
    links:    [{"page", "text", "url"}]  ATC documents, specification files, catalogue links
    promoted: fixed set of key fields (None = not found in this document)
    """
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page_count = doc.page_count
        text = "\n".join(p.get_text() for p in doc)
        rows: list[Row] = []
        links: list[dict] = []
        for pno, page in enumerate(doc):
            rows.extend(_page_rows(page, pno))
            links.extend(l for l in _page_links(page, pno) if l["url"] not in {x["url"] for x in links})
    rows.sort(key=lambda r: (r.page, r.y0))
    rows = _merge_wrapped_headings(rows)

    fields: dict[str, str] = {}             # flat, unique keys (used for promotion)
    sections: dict[str, dict[str, Any]] = {}
    texts: dict[str, list[str]] = {}
    tables: list[dict] = []
    section, major = "", ""
    current: dict | None = None
    spec_group = ""

    def set_section(title: str) -> None:
        nonlocal section, major, current
        title = english_label(title) if "/" in title else english_text(title)
        if not title or title == section or title == major:
            return  # same heading repeated at the top of the next page
        if re.match(r"^\d+\.\s", title) and major:
            section = f"{major} > {title}"   # numbered sub-heading, e.g. "3. Warranty"
        elif title == "Technical Specifications" and major and major not in STANDARD_SECTIONS:
            # multi-item bids: one spec block per item, named after the item heading
            section = _unique(sections, f"{major} > {title}")
        else:
            used = {**sections, **texts}
            major = section = _unique(used, title)
        current = None

    for r in rows:
        cells = r.cells
        if r.kind == "heading" or (r.kind == "row" and len(cells) == 2 and cells[0] and not cells[1]):
            set_section(cells[0])
            continue
        if r.kind == "text":
            t = english_text(cells[0])
            if t:
                # untitled numbered clauses after GeM's fixed tables are standard terms,
                # not part of e.g. "MSE Purchase Preference"
                key = section or "Document"
                if key in STANDARD_SECTIONS and key != "Bid Details" and (r.clause or CLAUSE_RE.match(t)):
                    section = major = "GeM Standard Terms"
                    key = section
                texts.setdefault(key, []).append(t)
            continue
        if len(cells) == 2:
            current = None
            lbl, val = english_label(cells[0]), clean(cells[1])
            marker = clean(cells[0])
            if val and (not marker or LIST_MARKER_RE.match(marker)):
                # list item ("a | text", "xiv | text") or continuation row with an empty label
                texts.setdefault(section or "Document", []).append(f"{marker} {val}".strip())
                continue
            if not lbl or english_text(val).lower() in HEADER_VALUES:
                continue  # empty label, or a table header row
            key = f"{section} - {lbl}" if lbl.lower() in GENERIC_LABELS and section else lbl
            fields[_unique(fields, key)] = val
            sec = sections.setdefault(section or "Document", {})
            sec[_unique(sec, lbl)] = val
            continue
        # 3+ columns: grid table (consignees, schedules, specification rows, ...)
        labels = [english_label(c) or clean(c) for c in cells]
        if current is None or len(cells) != len(current["headers"]):
            current = {"section": section, "headers": labels, "rows": []}
            tables.append(current)
            spec_group = ""
            continue
        if labels == current["headers"]:
            continue  # header row repeated after a page break
        if not any(cells):
            continue
        current["rows"].append(cells)
        if len(cells) == 3 and current["headers"][0].lower().startswith("specification"):
            # technical specification: group | name | value -> nested in sections
            spec_group = english_text(cells[0]) or spec_group or "General"
            name, val = english_text(cells[1]), clean(cells[2])
            if name:
                grp = sections.setdefault(current["section"] or "Specification", {}).setdefault(spec_group, {})
                if isinstance(grp, dict):
                    grp[_unique(grp, name)] = val
                fields.setdefault(name, val)

    if len(fields) < 3:
        # documents without drawn tables (e.g. RA documents): "Label\nValue" text
        extra = {k: v for k, v in _text_fields(text).items() if k not in fields}
        fields.update(extra)
        if extra:
            sections.setdefault("RA Details" if "RA Start Date/Time" in extra else "Details", {}).update(extra)

    # never keep names of individual officials from consignee tables
    for t in tables:
        for i, h in enumerate(t["headers"]):
            if PERSON_COLUMNS.search(h):
                t["headers"][i] = h + " [removed]"
                for row in t["rows"]:
                    if i < len(row):
                        row[i] = ""

    if strip_emails:
        text, fields, sections, texts = (_scrub(x) for x in (text, fields, sections, texts))

    return {
        "page_count": page_count,
        "text": text,
        "fields": fields,
        "sections": sections,
        "texts": texts,
        "tables": tables,
        "links": links,
        "promoted": _promote(sections, tables, texts, links, text),
    }


def _scrub(v: Any) -> Any:
    """Replace e-mail addresses anywhere inside strings / dicts / lists."""
    if isinstance(v, str):
        return EMAIL_RE.sub("[email removed]", v)
    if isinstance(v, dict):
        return {k: _scrub(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_scrub(x) for x in v]
    return v
