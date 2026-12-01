from gem_bids.pdf_parser import EMAIL_RE, english_label, parse_pdf


def test_english_label():
    assert english_label("मंत्रालय/राज्य का नाम/Ministry/State Name") == "Ministry/State Name"
    assert english_label("V % W /RA Qualiﬁcation Rule") == "RA Qualification Rule"
    assert english_label("केवल हिंदी") == ""


def test_bid_without_emd(fixture_bytes):
    r = parse_pdf(fixture_bytes("bid_no_emd.pdf"))
    p = r["promoted"]
    assert p["doc_number"] == "GEM/2026/B/8141888"
    assert p["end_at"] == "2026-10-15T19:00:00+05:30"
    assert p["opening_at"] == "2026-10-16T19:00:00+05:30"
    assert p["organisation"] == "Indian Coast Guard"
    assert p["office_name"] is None  # masked '*****' in the PDF
    assert p["experience_years"] == 1
    assert p["mse_relaxation"] == "Yes | Complete"
    assert p["emd_required"] == 0  # verified "No" in the document
    assert p["epbg_required"] == 0
    assert p["consignee_locations"] == ["Jamnagar"]
    # structure: fields grouped by the section they are printed under
    assert r["sections"]["EMD Detail"]["Required"] == "No"
    assert r["sections"]["ePBG Detail"]["Required"] == "No"
    assert "Bid Details" in r["sections"]


def test_service_bid_with_emd(fixture_bytes):
    r = parse_pdf(fixture_bytes("bid_service_emd.pdf"))
    p = r["promoted"]
    assert p["emd_required"] == 1
    assert p["emd_amount_inr"] == 36000
    assert p["epbg_percent"] == 5.0
    assert p["min_turnover_lakh"] == 5.0
    assert p["contract_period"] == "1 Year(s)"
    assert p["consignee_locations"] == ["Bangalore"]
    assert r["sections"]["Bid Details"]["RA Qualification Rule"] == "H1-Highest Priced Bid Elimination"


def test_privacy_scrubbing(fixture_bytes):
    r = parse_pdf(fixture_bytes("bid_service_emd.pdf"))
    # (a bare '@' can appear inside garbled Hindi glyphs, so look for real addresses)
    assert not EMAIL_RE.search(r["text"])
    assert "[email removed]" in r["text"]
    assert not any(EMAIL_RE.search(v) for kv in r["sections"].values() for v in kv.values())
    for t in r["tables"]:
        for i, h in enumerate(t["headers"]):
            if "Consignee" in h:
                assert h.endswith("[removed]")
                assert all(row[i] == "" for row in t["rows"])


def test_contact_emails_kept_when_not_stripped(fixture_bytes):
    """GEM_STRIP_EMAILS=false (the default now): buyer / HOD e-mails are kept."""
    r = parse_pdf(fixture_bytes("bid_specs_atc.pdf"), strip_emails=False)
    p = r["promoted"]
    assert p["buyer_email"] == "priyanka.meena08@gov.in"
    assert p["hod_email"] == "satender.yadav@gov.in"
    assert "priyanka.meena08@gov.in" in r["sections"]["Bid Details"]["Contact details of Grievance redressal"]
    # with stripping on, the columns stay empty
    p2 = parse_pdf(fixture_bytes("bid_specs_atc.pdf"), strip_emails=True)["promoted"]
    assert p2["buyer_email"] is None and p2["hod_email"] is None


def test_ra_document_text_fallback(fixture_bytes):
    r = parse_pdf(fixture_bytes("ra.pdf"))
    p = r["promoted"]
    assert p["doc_number"] == "GEM/2026/R/755195"
    assert p["ra_start_at"] == "2026-10-20T12:00:00+05:30"
    assert p["end_at"] == "2026-10-21T12:00:00+05:30"
    assert p["organisation"] == "Indian Coast Guard"
    assert "RA Details" in r["sections"]


def test_full_structure_specs_terms_links(fixture_bytes):
    """GEM/2026/B/7934877 (Silica Gel): everything a reader sees in the PDF."""
    r = parse_pdf(fixture_bytes("bid_specs_atc.pdf"))
    s, t, p = r["sections"], r["texts"], r["promoted"]

    # item heading kept, BIS requirement filed under it
    item = "Silica Gel (V2) Conforming To IS 3401 ( 352 packet )"
    assert s[item]["Bis Required"] == "Yes"
    # specification groups (cell spanning several rows) preserved
    specs = s[f"{item} > Technical Specifications"]  # named after its item
    assert specs["Generic"]["Colour"] == "Blue"
    assert specs["Certification and Testing"]["Conformity to Indian Standard"] == "As per IS 3401"
    # buyer-added terms as paragraphs under their numbered headings
    warranty = t["Buyer Added Bid Specific Terms and Conditions > 3. Warranty"][0]
    assert "2 years" in warranty
    assert "BY RITES" in p["buyer_terms"]
    assert "Disclaimer" in t
    # links: the buyer's ATC file
    assert any("fulfilment.gem.gov.in" in l["url"] and "view the file" in (l["text"] or "") for l in r["links"])
    assert len({l["url"] for l in r["links"]}) == len(r["links"])  # no duplicates
    # promoted fields
    assert p["doc_dated"] == "2026-08-20"
    assert (p["local_content_class1_pct"], p["local_content_class2_pct"]) == (50, 20)
    assert p["bis_required"] == 1
    assert (p["inspection_required"], p["inspection_type"], p["inspection_agency"]) == (1, "Pre Dispatch", "RITES")
    assert p["bid_splitting"] == "not applied"
    assert p["consignees"][1] == {"address": "461115,Office of Senior Material Manager, Electric Loco Shed, New Yard,Itarsi",
                                  "pincode": "461115", "quantity": 13, "delivery_days": 90}
    # privacy: officer names never kept
    assert "Rishabh" not in str(r["tables"]) and "Rishabh" not in str(p["consignees"])


def test_long_bid_text_atc_and_cmc(fixture_bytes):
    """GEM/2026/B/7649853 (39 pages): wrapped headings, text ATC lists, CMC, beneficiary."""
    r = parse_pdf(fixture_bytes("bid_text_atc_cmc.pdf"))
    s, t, p = r["sections"], r["texts"], r["promoted"]

    # headings that wrap onto two lines are joined (with and without a word break)
    bbqr = "BBQR FOR CRITICAL CARE AND ANAESTHESIA TRAINING SYSTEM WITH ACTUAL DEVICES AND PHYSIOLOGY"
    assert bbqr in t
    assert any("FAILING WHICH THE BID WILL BE REJECTED" in k for k in t)
    # lettered specification list -> paragraphs, not fields called "a", "b", ...
    assert any(para.startswith("a ") for para in t[bbqr])
    assert not any("a" in kv for kv in s.values())
    # a row with an empty left cell is kept
    assert any("Education training program" in para for paras in t.values() for para in paras)
    # comprehensive maintenance columns
    assert (p["cmc_required"], p["cmc_min_pct"], p["cmc_max_pct"]) == (1, 3, 25)
    assert (p["warranty_period"], p["cmc_duration"]) == ("5 Year", "5 Year")
    assert "DIRECTORATE GENERAL ARMED FORCES MEDICAL SERVICES" in p["emd_beneficiary"]
    # untitled GeM standard clauses get their own section
    assert any("EMD EXEMPTION" in para for para in t["GeM Standard Terms"])
    assert not any("EMD EXEMPTION" in para for para in t.get("ePBG Detail", []))


def test_not_found_is_none(fixture_bytes):
    p = parse_pdf(fixture_bytes("ra.pdf"))["promoted"]
    assert p["emd_amount_inr"] is None  # RA document says nothing about EMD
