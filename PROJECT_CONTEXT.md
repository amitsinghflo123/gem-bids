# PROJECT CONTEXT: GeM bid sync and bid recommendation

> **For an AI assistant starting a new chat.** Read this file first. It explains the
> project, the data, the company's goals, what was found in earlier chats, and what is
> still open. Written 21 Nov 2026. Re-check numbers against `data/bids.db`, because data changes.

---

## 1. The owner and the goal

**Who:** a **service-based IT company** in India (data science / AI team). It does
**projects** (services), not hardware supply.

**Company services, the bids it wants to win:**

| Service | Notes |
|---|---|
| Computer vision | video analytics, ANPR, face recognition, PPE / safety detection, defect inspection |
| Software development | portals, web / mobile apps, ERP / MIS, dashboards, AMC of software |
| Generative AI | LLM assistants, document Q&A, summarisation, Indic-language AI |
| Agentic AI | AI agents, workflow automation, RPA with human approval |
| Chatbots | WhatsApp / web chatbots, citizen helpdesk bots |
| AI voice agents | voice bots, conversational IVR, speech-to-text / text-to-speech |
| OCR | **Narrow meaning:** photo or scanned PDF to text / searchable PDF, **handwriting to copyable text**, handwritten documents to digital text. Plain "scanning only" is weak. |
| GIS | **Included** (an older shortlist excluded it, which was wrong) |

**Goal:** a **recommendation system** that finds the GeM (Government e-Marketplace,
India) bids/tenders relevant to these services, checks whether the company is eligible,
and ranks them.

**How the user prefers to work:**
- **Don't change the existing `gem_bids/` code unless the user clearly asks.** Explain and
  suggest first. New standalone files (reports, separate scripts) were OK when asked for.
- Keep explanations simple. English is the user's second language, so use short sentences, tables and examples.
- Give time estimates for long jobs. Some scans here take minutes to over an hour.

---

## 2. What the project is

`gem_bids` is a Python 3.12 tool. It copies **ongoing GeM bids and reverse auctions (RAs)**
from the public page https://bidplus.gem.gov.in/all-bids into a local **SQLite**
database. It downloads each bid PDF, parses it into structured fields, and exports
JSONL / CSV. It needs no login and solves no CAPTCHA; it reads public pages slowly (rate-limited).
It was originally built to feed **"LEAP"**, a planned opportunities web page.
README.md has the full user documentation.

### Folder map
```
bidding/
├── gem_bids/              the crawler + parser package (about 2,800 lines)
│   ├── __main__.py        CLI: python -m gem_bids <command>
│   ├── client.py          HTTP client (rate limiter, retries, auto slow-down on errors)
│   ├── config.py          settings from .env
│   ├── pipeline.py        sync_listing, sync_documents, sync_corrigenda, sync_attachments, reparse, export...
│   ├── pdf_parser.py      PyMuPDF parser: tables from cell borders, headings, paragraphs, links
│   ├── schema.py          ~90 fixed output columns, mapped from PDF labels (prefix match)
│   ├── corrigendum.py     parses GeM corrigendum pages (extensions / amendments)
│   ├── db.py              SQLite tables + the merged `bids_full` view
│   └── normalize.py       cleans listing records (dates are IST)
├── tests/                 41 offline pytest tests + real PDF fixtures
├── data/                  (git-ignored) bids.db 3.6 GB, pdfs/ 7.3 GB, attachments/, exports/, logs/
├── docs/                  how-it-works.html, flowchart.html (explainers)
├── sites/gem-bids-walkthrough/   static explainer website ("Bid Path") + QA screenshots
├── GeM-related-bid-numbers.txt   older shortlist (see section 7)
├── GeM-expanded-keyword-bids.txt older keyword-match list (see section 7)
├── GeM-recommended-bids.txt/.csv NEWEST recommendations (see section 8)
├── README.md, .env.example, requirements.txt (requests, pymupdf, python-dotenv, tqdm)
└── .env                   local settings (may contain a contact e-mail; do not share)
```

### Commands
| Command | What it does |
|---|---|
| `python -m gem_bids run` | daily job: listing, then PDFs, corrigenda, amendment PDFs, structured export |
| `python -m gem_bids list [--max-pages N] [--fresh]` | listing only (test runs with --max-pages never close bids) |
| `python -m gem_bids docs [--limit N]` | download + parse missing PDFs (resumable) |
| `python -m gem_bids corrigenda` / `attachments [--limit N]` | extensions / buyer ATC, spec, BOQ files |
| `python -m gem_bids reparse --all` | re-parse PDFs on disk (after schema.py changes) |
| `python -m gem_bids export --format jsonl\|csv\|structured [--all]` | exports into data/exports/ |
| `python -m gem_bids stats` / `columns` / `labels` / `coverage` | counts, column list, label and text coverage reports |

Defaults (.env.example): 1.5 s request delay, 3 workers, max 2.5 requests/s, 365 days ahead,
attachments download OFF, corrigendum recheck every 3 days. A full first crawl takes about 2 h for
the listing and about 20-24 h for the PDFs. Daily runs take about 2-4 h. No `.venv` exists at the moment;
the system Python 3.12 is used.

---

## 3. The data (state on 21 Nov 2026)

**The data is old.** The last listing sync was **25 Oct 2026**, and the latest listing
runs were `partial` (interrupted or test runs). Of the 44,306 bids marked `active`, **only ~200
still have a deadline on or after 21 Nov 2026** (~40 of them services). Run
`python -m gem_bids run` before trusting the "active" status or the deadlines.

| Table / view | Rows | What |
|---|---|---|
| `bids` | 53,929 (50,897 BID + 3,032 RA) | one row per listing record; status active 44,306 / closed 9,623 |
| `documents` | 59,173 (bid 53,870, ra 2,665, corrigendum 2,638) | one per PDF: full_text, fields_json, tables_json, texts_json, links_json + promoted columns |
| `corrigenda` | 20,184 | extensions / amendments (new_end_at, new_opening_at, doc_path) |
| `attachments` | 139,471 links | buyer ATC / spec / BOQ files. **Only 192 downloaded, 123 with text**; the rest are `pending` |
| `bid_changes` | 4,156 | end-date / status change history |
| `sync_runs` | 64 | audit log of every run |
| `listing_days` | 368 | resume bookkeeping for the listing crawl |
| **`bids_full` (view)** | 53,929 | **use this**: one merged row per bid, 108 columns |

**Key `bids_full` columns:** bid_number, record_type, item_type (`product` 33,324 /
`service` 10,982 among active), title, boq_title, item_category, service_description,
ministry, department, organisation, start_at, end_at, original_end_at, is_extended,
extension_count, estimated_value_inr, min_turnover_lakh, experience_years,
past_performance_pct, mse_relaxation, startup_relaxation, emd_required, emd_amount_inr,
epbg_percent, consignee_locations, buyer_terms, attachments (links), doc_url, doc_file.

Join to the PDF text: `bids.doc_path` / `bids.parent_doc_path` → `documents.path`
→ `documents.full_text`; and `attachments.document_path` → same path.

How full the fields are (active service bids): estimated value ~64%, minimum turnover ~56%,
experience ~64%, EMD ~100%.

### Data rules and gotchas (important)
- **Dates:** GeM sends times with a `Z` suffix, but they are actually IST. They are stored as `+05:30`. The bid PDF keeps the
  *original* dates; `end_at` is the current date (listing + newest corrigendum).
- **NULL means "not found in the PDF", never "No".** `emd_required = 0` means the PDF says No.
- **Most bid titles are long GeM category strings.** The text before " - " is the GeM category.
- **Boilerplate traps in the PDF text** (these caused false keyword matches):
  - the "समान श्रेणी / **Similar Category** …" line lists related GeM categories (e.g. "GIS related
    Survey Services") in many unrelated bids. Strip it before matching.
  - e-mail addresses (e.g. `erp.gem.proc@...`), URLs, "National **E-Governance** Services Ltd (NeSL)",
    "no handwritten invoices", and "GeM portal" / "website" / "grievance" appear in standard terms.
  - **ligature characters**: "fulﬁllment" contains `ﬁ`, so "llm" looked like a separate word.
    Apply `unicodedata.normalize("NFKC", text)` first.
  - In electrical tenders "**GIS**" means *gas-insulated switchgear* ("220 KV GIS"), not GIS mapping.
  - Short acronyms (`mis`, `dem`, `erp`, `lms`, `asr`…) must be matched as whole words, and only in titles.
- Many relevant bids have **generic titles**: "Hiring of Agency for IT Projects – Milestone basis"
  (154 active), "Custom Bid for Services" (2,553 active). Their real scope is in the PDF / ATC attachments.
- Many CV / GIS / drone keyword hits are **product (hardware supply)** bids: cameras, scanners,
  drones, workstations, books. Not service projects.
- Some bid PDFs are in Hindi as well as English. About a third of attachments are scanned images (no text).

### GeM categories that matter (active counts, Oct data)
Hiring of Agency for IT Projects – Milestone basis (154) · Custom Bid for Services (2,553, mostly
irrelevant) · INTEGRATED SECURITY SURVEILLANCE SYSTEM SERVICE (25) · GIS related Survey Services (10) ·
Managed Services for Cloud (10) · AI, ML and DL as a Service (9) · Scanning and Digitisation
Service (Version 2) (9) · Hiring of GIS Implementation Agency for Survey, Software Development and
Master Planning (9) · Software Support Services 2.0 (8) · Hiring of Professionals for Application
Development and Maintenance (7) · Call Centre Service (5) · Data Analytics Service (3) · Record
Management Service (2) · E-Learning Content Development (1) · Missed Call and Keyword Alert Service (1).
Categories that are NOT relevant: manpower outsourcing, security guards, cab hire, cleaning, transport,
warehousing, canteen, equipment repair, hardware AMC.

---

## 4. Keyword findings (scan of active bids, Oct data)

Counts are bids whose **title** contains the term (service bids in brackets).
- **Strong, little noise:** artificial intelligence 15 (11) · deep learning 12 (11) · machine learning 11 (10) ·
  software development 15 (10) · application development 7 (7) · digitisation 11 (10) · ocr 8 ·
  gis 43 (24) · number plate recognition 5 · anpr 4 · facial recognition 3 · video analytics 2 ·
  computer vision 2 · chatbot 3 (3) · conversational 2 · whatsapp 3 · data analytics 6 (5)
- **Noisy (never use alone):** portal, website, grievance (in standard GeM text), mis / dem (inside other
  words), survey (civil / topographic), drone / thermal / lidar / android / biometric (hardware),
  "customi…" (= "Custom Bid" category), management system, dashboard, cloud, automation.
- **Zero hits right now, but keep them** (rare but very valuable): llm, agentic, voice bot,
  IVRS, speech-to-text, Bhashini, searchable PDF, ICR, SVAMITVA, web GIS, PPE detection.
- GeM buyers rarely write "GenAI" or "agentic". That work appears under "AI/ML/DL as a Service" or
  "Custom Bid for Services" in plain words, with details in attachments.

---

## 5. Recommendation system design (agreed direction, not built into gem_bids yet)

1. **Hard filters:** active, `end_at` in the future, `item_type='service'` (product bids only if the
   title clearly names software or a solution). Drop irrelevant categories and hardware-supply bids.
2. **Relevance score per service:** a taxonomy of **strong / weak / negative** keywords, matched as whole
   words. Weight by field: title / category > service_description > buyer_terms > PDF text >
   attachments. The GeM category whitelist is the best single signal.
3. **Read attachments only for the shortlist** (~300 bids), not all 139k (that would be ~150 GB). Optionally
   send the shortlist to an LLM classifier that returns service tags, a 0-10 relevance score, a reason and red flags.
4. **Eligibility fit:** compare min_turnover_lakh, experience_years, past_performance_pct,
   EMD / ePBG, estimated value and location with the company profile. MSE / startup relaxation can waive
   rules. Label ✅ / ⚠️ / ❌; missing data means "check the PDF", never "eligible".
5. **Output + feedback:** a daily ranked list or dashboard with a "why matched" reason; Bid / Not-interested
   buttons to learn the company's preferences later. Extras: buyer intelligence from closed bids,
   alerts for new matches and corrigenda.

**Still unanswered by the user:** company turnover, years in business, MSE / Startup India status,
preferred states; whether "scanning and digitisation" without OCR counts; output format
(Excel, dashboard, email / WhatsApp alerts).

---

## 6. Keyword taxonomy (summary; the full list of ~400 strong + ~75 weak terms is in the script)

| Service | Example strong terms | Weak (only with a strong term) |
|---|---|---|
| Computer vision | computer vision, video analytics, ANPR, number plate recognition, face recognition, PPE / unsafe act detection, intrusion detection, fire & smoke detection, traffic / speed violation, ITMS, defect detection, machine vision, data annotation | cctv, surveillance, camera, drone |
| Generative AI | generative AI, LLM, RAG, AI copilot / assistant, document Q&A, semantic search, summarisation, RTI reply drafting, Bhashini, machine translation, AI CoE | knowledge base, translation |
| Agentic AI | agentic, AI agent, multi-agent, intelligent / robotic process automation, workflow automation, document triage, auto verification of documents | automation, decision support |
| Chatbots | chatbot, conversational AI, virtual assistant, WhatsApp chatbot / business API, FAQ bot, multilingual chatbot | whatsapp, helpdesk |
| AI voice agents | voice bot, AI voice, conversational IVR, IVRS, speech recognition, speech-to-text, TTS, call transcription, speech analytics, voice survey | ivr, call centre, helpline |
| OCR / document AI | OCR, ICR, handwriting recognition, handwritten records / documents, searchable PDF, image to text, intelligent document processing, records / land-records digitisation, OMR, on-screen marking | digitisation, scanning, archive, DMS |
| GIS | GIS, geospatial, web GIS, remote sensing, drone / UAV survey, DGPS survey, cadastral, SVAMITVA, property-tax survey, utility / asset mapping, LULC, georeferencing, PM Gati Shakti | survey, mapping, lidar, master plan |
| Software development | software / application development, web application, web portal, website design / development, mobile app, ERP, HRMS, LMS, HMIS / EHR, MIS, e-governance, software AMC / support, SaaS, ICCC | website, portal, dashboard, software, cloud |
| AI/ML & analytics | artificial intelligence, machine learning, deep learning, AI-based, data analytics, predictive analytics, BI, big data, anomaly / fraud detection | analytics, dashboard |

Hardware words that drop *product* bids: camera, CCTV, NVR, scanner, printer, laptop, server,
tablet, drone, workstation, kit, board, GPU, HPC, books, biometric…

---

## 7. Older result files (made before or outside this chat)

- **GeM-related-bid-numbers.txt**: shortlist from export `structured_20261025_220215`. Tiers: 13
  "named projects", 174 service-title candidates, 51 keyword candidates. **It excluded GIS and used a broad
  OCR meaning**, so it is out of date for the current company scope. No code in the repo produces it.
- **GeM-expanded-keyword-bids.txt**: plain keyword-match list (44 service-title matches + appendices),
  created 21 Nov 2026 outside this chat. It was left untouched.

---

## 8. Newest result: GeM-recommended-bids.txt / .csv (made 21 Nov 2026)

Made by a **standalone, read-only script**: `recommend_bids.py`. At the moment it is ONLY in a temporary
folder, which may be deleted:
`C:\Users\amits\AppData\Local\Temp\claude\c58f486565371e48\d7bf9eb4-cc42-4a2b-8eb5-8fbd4eeb46b7\scratchpad\recommend_bids.py`
(The user was asked about copying it into the project, e.g. `tools/recommend_bids.py`; no answer yet.)
Run it with: `python recommend_bids.py C:\Users\amits\Desktop\bidding` (~11 min). It opens
`data/bids.db` read-only.

**How it works:**
- Reads active bids from `bids_full` plus the full PDF text (`documents.full_text`) and attachment text of
  service bids.
- Text is NFKC-normalised. In PDF / body text it removes the Similar Category line, e-mails, URLs,
  the NeSL clause and "no handwritten invoices".
- Terms are matched as whole words. Spaces in a term also match `- / , .`, `*` means prefix, and `digiti?ation`
  matches both s and z. A fast substring pre-check runs before each regex. A `HEAD_ONLY` set lists short
  or generic terms that count only in title / category / description.
- Scoring: +10 for the first strong title term of a service, +4 for each further one; +8 / +4 for a strong / weak GeM
  category; +3 for each strong term found only in the document (max 3 per service); a small bonus for weak terms.
- Tiers:
  1. **Strong match** in title / category / description (111 bids)
  2. **IT category with a generic title**: open the PDF (220: 154 IT Projects, 49 Custom Bid with
     software-type weak terms, 8 Scanning & Digitisation, 5 Call Centre…)
  3. **Keyword only inside the PDF / buyer terms**, or a strong term inside a non-IT category (48, weakest)
  4. **Appendix**: product bids naming the technology, hardware removed (53)
- Each entry: bid number, OPEN / PASSED + days left, score, matched services and terms, title, buyer,
  value / EMD / min turnover / experience / MSE and startup relaxation, "Why" snippets, GeM link. The header
  has counts per service and a "what to propose" pitch for each.
- **Result:** 432 bids. By service: Software 267, GIS 62, AI/ML 46, CV 26, OCR 26, GenAI 18,
  Voice 14, Chatbots 7, Agentic 3. **Only 1 still had an open deadline** (GEM/2026/B/8192937, Scanning &
  Digitisation), because the data is from 25 Oct.
- Known remaining noise: Tier 3 still has a few "GIS = gas-insulated switchgear" electrical bids
  (add negatives such as `kv gis`, `gas insulated`, `gis substation`) and some manpower / AMC bids.
- The first version took 71 min (one regex with 400 alternatives) and had false matches (llm / erp /
  e-governance / Similar Category). Both are fixed in the current version.

---

## 9. Suggested next steps

1. Refresh the data: `python -m gem_bids run` (hours). Then re-run `recommend_bids.py`.
2. Copy `recommend_bids.py` into the project so it is not lost (ask the user first).
3. Add the GIS-switchgear negatives; collect the company profile; add the eligibility Fit label (step 4).
4. Download attachments only for Tier 1-2 bids (`attachments` table, `document_path` link) so that
   generic "IT Projects" / "Custom Bid" scopes become visible. OCR the scanned ones (the company's own skill).
5. Optional: LLM classifier for the shortlist; a dashboard or daily alert; a feedback loop.

## 10. Caveats
- `all-bids-data` and `show…Document` are internal GeM website endpoints, not an official API, and may change.
- Republishing GeM data commercially is a permission question, not yet verified. Always show the official link.
- Parsed PDF fields are best-effort.
