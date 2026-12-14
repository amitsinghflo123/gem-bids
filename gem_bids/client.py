"""HTTP access to the public GeM BidPlus pages.

Only uses what the public "All Bids" page itself uses in a normal browser:
  * GET  /all-bids                -> HTML page carrying a session CSRF token
  * POST /all-bids-data           -> JSON listing (10 bids per page): ongoing,
                                     ended (Bid/RA Status) or cancelled bids, with search
  * GET  /showbidDocument/{id}    -> bid document PDF
  * GET  /showradocumentPdf/{id}  -> RA document PDF (bid-to-RA)
  * GET  /showdirectradocumentPdf/{id} -> RA document PDF (direct RA)

These are NOT a documented/official API; they can change without notice.
No login, CAPTCHA or OTP is involved, and none is bypassed.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests

from .config import Settings

BASE = "https://bidplus.gem.gov.in"
LIST_PAGE = f"{BASE}/all-bids"
LIST_DATA = f"{BASE}/all-bids-data"
CSRF_RE = re.compile(r"csrf_bd_gem_nk'\s*:\s*'([0-9a-f]{16,64})'")

# The three lists of the All Bids page ("bidStatusType"). A bid is in exactly one
# of them at a time (verified on GeM, Dec 2026).
ONGOING = "ongoing_bids"      # open for bidding
ENDED = "bidrastatus"         # "Bid/RA Status": end date has passed
CANCELLED = "cancelled_bids"  # cancelled before or after the end date

log = logging.getLogger(__name__)


class GemError(RuntimeError):
    """Raised when GeM returns something we cannot trust as a valid answer."""


class NotAFileError(GemError):
    """The link answered with a web page (or a login page) instead of a file."""


class RateLimiter:
    """One speed limit shared by every worker thread, that adapts to GeM's health.

    * never more than `max_rate` requests per second in total, however many workers
    * GeM answers with an error (HTTP 5xx / 429, timeout): speed is halved at once
    * GeM drops the connection without answering: retried after a short pause,
      speed stays the same (see `_is_dropped_connection`)
    * 20 good answers in a row: speed goes up 25%, never above `max_rate`
    """

    def __init__(self, max_rate: float, min_rate: float = 0.25):
        self.max_rate = max_rate
        self.min_rate = min(min_rate, max_rate)
        self.rate = max_rate
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._good = 0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next_at)
            self._next_at = at + 1.0 / self.rate
        if at > now:
            time.sleep(at - now)

    def slow_down(self) -> None:
        with self._lock:
            old, self.rate, self._good = self.rate, max(self.min_rate, self.rate / 2), 0
        if self.rate < old:
            log.info("GeM is struggling -> slowing down to %.2f requests/s", self.rate)

    def ok(self) -> None:
        with self._lock:
            self._good += 1
            if self._good >= 20 and self.rate < self.max_rate:
                self.rate, self._good = min(self.max_rate, self.rate * 1.25), 0


# Dropped connections get their own, larger retry budget and a short pause.
# Since Dec 2026 GeM drops ~30-50% of requests from scripts (a browser on the same
# network is not affected), so 4 tries per page killed a full listing within
# ~50 pages (0.4^4 = 2.6% per page). 0.5^15 is about 1 in 30,000 pages.
# Every try still waits for the shared RateLimiter, so this never makes us faster
# than GEM_REQUEST_DELAY allows.
DROP_RETRIES = 15
DROP_PAUSE = 2.0  # seconds


def _is_dropped_connection(e: requests.RequestException) -> bool:
    """True when GeM closed the connection without answering
    ('Connection aborted.', RemoteDisconnected, connection reset).

    It happens instantly, at any speed (also at 6 s between requests and at 3 a.m.),
    so it is not a sign that we are too fast: slowing down for it only made a full
    listing take ~5-9 hours instead of ~2-3.
    Timeouts are different (GeM is slow to answer), so they still slow down.
    """
    if isinstance(e, requests.Timeout):
        return False
    return isinstance(e, (requests.ConnectionError, requests.exceptions.ChunkedEncodingError))


class GemClient:
    def __init__(self, settings: Settings, limiter: RateLimiter | None = None):
        self.s = settings
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": settings.user_agent, "Accept-Language": "en"})
        self.csrf: str | None = None
        self.drops = 0  # dropped connections that were retried (for the run summary)
        # one client per worker thread; they all share the same limiter
        self.limiter = limiter or RateLimiter(
            1.0 / settings.request_delay if settings.request_delay > 0 else 1000.0)  # 0 = tests only

    # ------------------------------------------------------------------ basics
    def _request(self, method: str, url: str, **kw) -> requests.Response:
        """Send one request, retrying until GeM answers.

        Two separate retry budgets:
          * dropped connection: up to DROP_RETRIES tries, DROP_PAUSE s apart, same speed
          * timeout / HTTP 429 / 5xx: up to GEM_MAX_RETRIES tries, 5-10-20-40-60 s
            apart, and the shared speed is halved
        """
        last_exc: Exception | None = None
        drops = errors = 0
        while True:
            self.limiter.wait()
            try:
                r = self.session.request(method, url, timeout=self.s.timeout, **kw)
            except requests.RequestException as e:
                last_exc = e
                dropped = _is_dropped_connection(e)
                if dropped:
                    drops += 1
                    self.drops += 1
                    # one line per drop would flood the screen (GeM drops ~40%)
                    (log.warning if drops % 5 == 0 else log.debug)(
                        "GeM dropped the connection %d times for %s %s, retrying", drops, method, url)
                else:
                    errors += 1
                    log.warning("network error %s %s (attempt %d): %s", method, url, errors, e)
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last_exc = GemError(f"HTTP {r.status_code}")
                    dropped = False
                    errors += 1
                    log.warning("HTTP %s for %s (attempt %d)", r.status_code, url, errors)
                else:
                    self.limiter.ok()
                    return r
            if drops >= DROP_RETRIES or errors >= self.s.max_retries:
                raise GemError(f"giving up on {url} after {drops} dropped connections "
                               f"and {errors} errors: {last_exc}")
            if dropped:
                time.sleep(DROP_PAUSE)
            else:
                self.limiter.slow_down()
                time.sleep(min(60, 5 * 2 ** (errors - 1)))  # 5, 10, 20, 40, 60 s

    def refresh_session(self) -> None:
        """Start a fresh session and read the CSRF token from the listing page."""
        self.session.cookies.clear()
        r = self._request("GET", LIST_PAGE)
        r.raise_for_status()
        m = CSRF_RE.search(r.text)
        if not m:
            raise GemError("CSRF token not found on /all-bids (page layout changed?)")
        self.csrf = m.group(1)
        log.info("new GeM session, csrf token acquired")

    # ----------------------------------------------------------------- listing
    def list_bids(self, page: int, end_from: str = "", end_to: str = "",
                  sort: str = "Bid-End-Date-Oldest") -> dict[str, Any]:
        """Return {'numFound', 'start', 'docs'} for one listing page of ongoing bids.

        end_from / end_to are 'YYYY-MM-DD' (bid end date filter, inclusive).
        Raises GemError instead of returning an empty result on failure.
        """
        return self.list_page(ONGOING, page, end_from, end_to, sort)

    def find_bid(self, bid_number: str, status: str, max_pages: int = 3) -> dict[str, Any] | None:
        """Search one list (ONGOING / ENDED / CANCELLED) for a bid number.

        GeM's search is fuzzy (a B bid also returns its R, a number returns similar
        numbers), so only an EXACT b_bid_number match counts.
        None = GeM answered and the bid is not in that list.
        A failed request raises GemError: it is never reported as "not found".
        """
        for page in range(1, max_pages + 1):
            resp = self.list_page(status, page, sort="Bid-Start-Date-Latest", search=bid_number)
            for rec in resp["docs"]:
                v = rec.get("b_bid_number")
                if (v[0] if isinstance(v, list) and v else v) == bid_number:
                    return rec
            if not resp["docs"] or page * 10 >= resp["numFound"]:
                return None
        return None

    def list_page(self, status: str, page: int, end_from: str = "", end_to: str = "",
                  sort: str = "Bid-End-Date-Oldest", search: str = "") -> dict[str, Any]:
        """One page (10 bids) of any All Bids list: ONGOING, ENDED or CANCELLED,
        optionally filtered by end date and/or a search text."""
        payload = {
            "page": page,
            "param": {"searchBid": search, "searchType": "fullText"},
            "filter": {
                "bidStatusType": status,
                "byType": "all",
                "highBidValue": "",
                "byEndDate": {"from": end_from, "to": end_to},
                "sort": sort,
            },
        }
        for attempt in (1, 2):
            if not self.csrf:
                self.refresh_session()
            r = self._request(
                "POST", LIST_DATA,
                data={"payload": json.dumps(payload), "csrf_bd_gem_nk": self.csrf},
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": LIST_PAGE},
            )
            try:
                data = r.json()
            except ValueError:
                data = None
            if r.status_code == 200 and isinstance(data, dict) and data.get("code") == 200:
                resp = (data.get("response") or {}).get("response")
                if not isinstance(resp, dict) or "docs" not in resp or "numFound" not in resp:
                    raise GemError(f"unexpected listing shape on page {page}")
                return resp
            # GeM answers an empty result with HTTP 404 + this exact JSON body.
            # Only that exact shape counts as "zero bids"; anything else is an error.
            if (r.status_code == 404 and isinstance(data, dict) and data.get("code") == 404
                    and str(data.get("message", "")).strip().lower() == "no data found"):
                return {"numFound": 0, "start": 0, "docs": []}
            if attempt == 1 and (r.status_code in (403, 419) or data is None):
                log.warning("listing rejected (HTTP %s); refreshing session", r.status_code)
                self.csrf = None
                continue
            raise GemError(f"listing page {page} failed: HTTP {r.status_code}, body={r.text[:200]!r}")
        raise GemError("unreachable")

    # -------------------------------------------------------------- corrigenda
    def corrigendum_html(self, b_id: int) -> str:
        """The bid's corrigendum list, exactly as the 'View Corrigendum' button loads it.

        Returns the HTML, or "" when GeM answers "0" (= no corrigendum).
        Raises GemError for anything else, so "none" is never confused with "failed".
        """
        for attempt in (1, 2):
            if not self.csrf:
                self.refresh_session()
            r = self._request(
                "POST", f"{BASE}/bidding/bid/viewCorrigendum/{b_id}",
                data={"csrf_bd_gem_nk": self.csrf},
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": LIST_PAGE},
            )
            body = r.text.strip()
            if r.status_code == 200 and body == "0":
                return ""
            if r.status_code == 200 and "Corrigendum Details" in body:
                return body
            if attempt == 1 and r.status_code in (403, 419):
                self.csrf = None
                continue
            raise GemError(f"corrigendum {b_id}: HTTP {r.status_code}, body={body[:120]!r}")
        raise GemError("unreachable")

    # ------------------------------------------------------------- attachments
    def download_file(self, url: str) -> tuple[bytes, str]:
        """GET a file linked from a bid PDF (ATC / specification / BOQ upload).

        Only GeM's own hosts are fetched. Returns (content, content_type).
        """
        host = urlparse(url).hostname or ""
        if not (host == "gem.gov.in" or host.endswith(".gem.gov.in")):
            raise GemError(f"not a GeM host: {host}")
        r = self._request("GET", url, allow_redirects=True)
        if r.status_code != 200:
            raise GemError(f"HTTP {r.status_code}")
        ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype.startswith("text/html") and not r.content.startswith(b"%PDF"):
            raise NotAFileError("got an HTML page, not a file (web page, or needs login)")
        return r.content, ctype

    # --------------------------------------------------------------- documents
    def download_pdf(self, path: str) -> bytes:
        """GET a document path like '/showbidDocument/123'. Returns PDF bytes."""
        r = self._request("GET", BASE + path, allow_redirects=True)
        if r.status_code != 200:
            raise GemError(f"HTTP {r.status_code}")
        if not r.content.startswith(b"%PDF"):
            ctype = r.headers.get("Content-Type", "?")
            raise GemError(f"not a PDF (content-type {ctype}, {len(r.content)} bytes)")
        return r.content
