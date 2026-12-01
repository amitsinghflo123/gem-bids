"""THE predefined columns for bid document data - edit this file to change them.

Every PDF labels the same thing in slightly different ways, for example
    "MSE Relaxation for Years Of Experience and Turnover"
    "MSE Relaxation for Years of Experience and Turnover"
    "MSE Relaxation for Years Of Experience"
so each output column lists the label beginnings ("labels") that map to it.

How matching works
  * case, spaces and punctuation are ignored: "Years Of" == "years of"
  * a PDF label matches if it STARTS WITH one of the column's labels
  * `section` (optional) limits the search to one PDF section, e.g. "EMD Detail",
    because a bare "Required" or "Advisory Bank" appears in several sections
  * the first match wins; NULL means "not in this document"

Types: text | int | number | yesno (Yes->1, No->0) | datetime (IST, ISO 8601)
       | lakh (amount in Rs lakh; "1.5 Crore" -> 150) | masked_text ("*****" -> NULL)
       | computed (filled by code in pdf_parser._promote, listed here so the
         database and exports know the column; its labels only document the source)

Deliberately NOT columns: names of individual consignee officials (personal data),
"View File" cells (their URLs are in `attachments`).

To add a column: add a Column(...) below, then run
    python -m gem_bids reparse --all     (fills it for PDFs already downloaded)
To find labels that are not mapped yet:
    python -m gem_bids labels            (writes data/exports/label_coverage.csv)
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    group: str
    description: str
    labels: tuple[str, ...] = ()
    section: str | None = None
    in_view: bool = True  # False when the listing already provides this column


C = Column
COLUMNS: list[Column] = [
    # ---------------------------------------------------------------- document
    C("doc_number", "computed", "Document", "Bid / RA number printed on the PDF"),
    C("doc_dated", "computed", "Document", "Date printed on the PDF ('Dated:')"),
    # ------------------------------------------------------------------ timing
    C("end_at", "datetime", "Timing", "End date in the PDF (may be older than the listing after an extension)",
      ("Bid End Date/Time", "RA End Date/Time"), in_view=False),
    C("opening_at", "datetime", "Timing", "Bid opening date/time", ("Bid Opening Date/Time",), in_view=False),
    C("ra_start_at", "datetime", "Timing", "Reverse auction start", ("RA Start Date/Time",), in_view=False),
    C("offer_validity_days", "number", "Timing", "Bid offer validity from end date (days)", ("Bid Offer Validity",)),
    C("pre_bid_at", "datetime", "Timing", "Pre-bid meeting date/time", ("Pre-Bid Date and Time",)),
    # ------------------------------------------------------------------- buyer
    C("ministry", "text", "Buyer", "Ministry / state", ("Ministry/State Name",), in_view=False),
    C("department", "text", "Buyer", "Department", ("Department Name",), in_view=False),
    C("organisation", "text", "Buyer", "Organisation", ("Organisation Name",)),
    C("office_name", "masked_text", "Buyer", "Office (GeM often masks it)", ("Office Name",)),
    C("buyer_email", "computed", "Buyer", "Buyer e-mail from 'Contact details of Grievance redressal' "
      "(NULL when GEM_STRIP_EMAILS=true)", ("Contact details of Grievance redressal",)),
    C("hod_email", "computed", "Buyer", "Head of Department e-mail from the same field"),
    # -------------------------------------------------------------------- item
    C("item_category", "text", "Item", "Item category as printed", ("Item Category",)),
    C("primary_product_category", "text", "Item", "Primary product category", ("Primary product category",)),
    C("boq_title", "text", "Item", "BOQ title", ("BOQ Title",), in_view=False),
    C("total_quantity", "number", "Item", "Total quantity", ("Total Quantity",)),
    C("contract_period", "text", "Item", "Contract period (services)", ("Contract Period",)),
    C("estimated_value_inr", "number", "Item", "Estimated bid value (Rs)", ("Estimated Bid Value",)),
    C("relevant_categories", "text", "Item", "GeM categories the buyer chose to notify (good for matching sellers)",
      ("Relevant Categories selected for notification",)),
    C("similar_category", "text", "Item", "Similar category accepted for experience", ("Similar Category",)),
    C("service_description", "text", "Item", "Description of a custom service",
      ("Description /Nomenclature of Service Proposed",)),
    C("gemarpts_search", "text", "Item", "Text the buyer searched in GeMARPTS (custom / BOQ items)",
      ("Searched Strings used in GeMARPTS",)),
    C("gemarpts_result", "text", "Item", "GeMARPTS search result", ("Searched Result generated in GeMARPTS",)),
    # ------------------------------------------------------------- eligibility
    C("min_turnover_lakh", "lakh", "Eligibility", "Bidder minimum average annual turnover (Rs lakh)",
      ("Minimum Average Annual Turnover",)),
    C("oem_turnover_lakh", "lakh", "Eligibility", "OEM average turnover (Rs lakh)", ("OEM Average Turnover",)),
    C("turnover_criteria", "text", "Eligibility", "How turnover is verified", ("Turnover eligibility criteria",)),
    C("experience_years", "number", "Eligibility", "Years of past experience required",
      ("Years of Past Experience",)),
    C("past_experience_required", "yesno", "Eligibility", "Past experience of similar services required",
      ("Past Experience of Similar Services required",)),
    C("past_performance_pct", "number", "Eligibility", "Past performance (% of bid quantity)", ("Past Performance",)),
    C("mse_relaxation", "text", "Eligibility", "MSE relaxation on experience / turnover",
      ("MSE Relaxation", "MSE Exemption")),
    C("startup_relaxation", "text", "Eligibility", "Startup relaxation on experience / turnover",
      ("Startup Relaxation", "Startup Exemption")),
    C("documents_required", "text", "Eligibility", "Documents the seller must upload",
      ("Document required from seller",)),
    # --------------------------------------------------------------- bid rules
    C("bid_type", "text", "Bid rules", "Single / Two packet bid", ("Type of Bid",)),
    C("evaluation_method", "text", "Bid rules", "Evaluation method", ("Evaluation Method",)),
    C("bid_to_ra", "yesno", "Bid rules", "Reverse auction enabled after the bid", ("Bid to RA enabled",)),
    C("ra_qualification_rule", "text", "Bid rules", "Who qualifies for the RA", ("RA Qualification Rule",)),
    C("tech_clarification_days", "number", "Bid rules", "Days allowed for technical clarifications",
      ("Time allowed for Technical Clarifications",)),
    C("min_bids_to_stop_extension", "int", "Bid rules", "Bids needed to stop automatic extension",
      ("Minimum number of bids required to disable",)),
    C("auto_extension_days", "int", "Bid rules", "Days per automatic extension",
      ("Number of days for which Bid would be auto-extended",)),
    C("auto_extension_count", "int", "Bid rules", "Maximum number of automatic extensions",
      ("Number of Auto Extension count",)),
    C("show_docs_to_bidders", "yesno", "Bid rules", "Bidder documents visible to other bidders",
      ("Do you want to show documents uploaded",)),
    C("financial_doc_required", "yesno", "Bid rules", "Price break-up document required",
      ("Financial Document Indicating Price Breakup Required", "Financial Document Required")),
    C("arbitration_clause", "yesno", "Bid rules", "Arbitration clause", ("Arbitration Clause",)),
    C("mediation_clause", "yesno", "Bid rules", "Mediation clause", ("Mediation Clause",)),
    C("payment_timelines", "text", "Bid rules", "Payment timelines", ("Payment Timelines",)),
    C("min_floor_price", "yesno", "Bid rules", "Buyer defined a minimum floor price",
      ("Minimum Floor Price defined by Buyer",)),
    C("bid_splitting", "computed", "Bid rules", "Bid splitting applied / not applied"),
    # -------------------------------------------------------------- inspection
    C("inspection_required", "yesno", "Inspection", "Inspection required", ("Inspection Required",)),
    C("inspection_type", "text", "Inspection", "Pre dispatch / post receipt", ("Type Of Inspection",)),
    C("inspection_agency", "text", "Inspection", "Inspection agency",
      ("Name of the Empanelled Inspection",)),
    # ------------------------------------------------------------- EMD / ePBG
    C("emd_required", "computed", "EMD / ePBG", "EMD required (from 'Required', or 1 when an amount is given)",
      ("Required",), section="EMD Detail"),
    C("emd_amount_inr", "number", "EMD / ePBG", "EMD amount (Rs)", ("EMD Amount",)),
    C("emd_advisory_bank", "text", "EMD / ePBG", "EMD advisory bank", ("Advisory Bank",), section="EMD Detail"),
    C("epbg_required", "computed", "EMD / ePBG", "Performance guarantee required (from 'Required')",
      ("Required",), section="ePBG Detail"),
    C("epbg_percent", "number", "EMD / ePBG", "ePBG % of contract value", ("ePBG Percentage",)),
    C("epbg_duration_months", "number", "EMD / ePBG", "ePBG duration (months)", ("Duration of ePBG required",)),
    C("epbg_advisory_bank", "text", "EMD / ePBG", "ePBG advisory bank", ("Advisory Bank",), section="ePBG Detail"),
    C("emd_beneficiary", "computed", "EMD / ePBG", "Beneficiary for EMD / performance security"),
    # ------------------------------------------------- warranty / maintenance
    C("warranty_period", "text", "Warranty / CMC", "Warranty of the required product, e.g. '5 Year'",
      ("Warranty of required product",)),
    C("cmc_required", "yesno", "Warranty / CMC", "Comprehensive maintenance (CMC) charges to be quoted",
      ("Comprehensive Maintenance Charges Required",)),
    C("cmc_min_pct", "number", "Warranty / CMC", "CMC charge, minimum % (per year)",
      ("Comprehensive Maintenance ( Minimum Percentage",)),
    C("cmc_max_pct", "number", "Warranty / CMC", "CMC charge, maximum % (per year)",
      ("Comprehensive Maintenance ( Maximum Percentage",)),
    C("cmc_duration", "text", "Warranty / CMC", "CMC duration after warranty, e.g. '5 Year'",
      ("Comprehensive Maintenance Duration",)),
    # ------------------------------------------------- purchase preferences
    C("mii_preference", "yesno", "Preferences", "Make in India purchase preference",
      ("MII Purchase Preference",), section="MII Purchase Preference"),
    C("mii_price_margin_pct", "number", "Preferences", "MII preference up to L1 + X%",
      ("Purchase Preference to MII sellers",)),
    C("mii_max_qty_pct", "number", "Preferences", "Max % of quantity under MII preference",
      ("Maximum Percentage of Bid quantity for MII",)),
    C("class1_class2_only", "text", "Preferences", "Only Class 1 / Class 2 local suppliers allowed",
      ("Allow participation only from Class 1",)),
    C("mii_compliance", "yesno", "Preferences", "MII compliance required", ("MII Compliance",)),
    C("local_content_class1_pct", "computed", "Preferences", "Local content needed for Class 1 (%)"),
    C("local_content_class2_pct", "computed", "Preferences", "Local content needed for Class 2 (%)"),
    C("mse_preference", "yesno", "Preferences", "MSE purchase preference",
      ("MSE Purchase Preference",), section="MSE Purchase Preference"),
    C("mse_price_margin_pct", "number", "Preferences", "MSE preference up to L1 + X%",
      ("Purchase Preference to MSE OEMs",)),
    C("mse_qty_pct", "number", "Preferences", "% of quantity reserved for MSE preference",
      ("Percentage of Bid quantity/amount for MSE",)),
    C("bis_required", "yesno", "Preferences", "BIS certification required", ("Bis Required",)),
    # ---------------------------------------------------------- delivery / terms
    C("consignee_locations", "computed", "Delivery", "Delivery addresses (JSON list)"),
    C("consignees", "computed", "Delivery", "Delivery places: address, pincode, quantity, days (JSON)"),
    C("buyer_terms", "computed", "Terms", "Buyer-added terms & conditions (text)"),
    C("attachments", "computed", "Terms", "Links in the PDF: ATC, specification files (JSON)"),
]

BY_NAME = {c.name: c for c in COLUMNS}
JSON_COLUMNS = ("consignee_locations", "consignees", "attachments")
SQL_TYPE = {"int": "INTEGER", "yesno": "INTEGER", "number": "REAL", "lakh": "REAL"}


def sql_type(col: Column) -> str:
    if col.name in ("local_content_class1_pct", "local_content_class2_pct"):
        return "REAL"
    if col.name in ("emd_required", "epbg_required"):
        return "INTEGER"
    return SQL_TYPE.get(col.type, "TEXT")
