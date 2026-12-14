"""Client behaviour with fake GeM replies (no network)."""

import http.client

import pytest
import requests

from gem_bids.client import DROP_PAUSE, DROP_RETRIES, GemClient, GemError
from gem_bids.config import Settings


class FakeResponse:
    def __init__(self, status, json_body=None, text="", content=b""):
        self.status_code = status
        self._json = json_body
        self.text = text or (str(json_body) if json_body is not None else "")
        self.content = content
        self.headers = {}

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


@pytest.fixture
def client(tmp_path):
    s = Settings(data_dir=tmp_path, request_delay=0, timeout=5, max_retries=2,
                 user_agent="test", max_days_ahead=1, strip_emails=True)
    c = GemClient(s)
    c.csrf = "0" * 32
    return c


def queue(client, monkeypatch, *responses):
    replies = list(responses)
    monkeypatch.setattr(client, "_request", lambda *a, **k: replies.pop(0))
    monkeypatch.setattr(client, "refresh_session", lambda: setattr(client, "csrf", "1" * 32))
    return replies


def test_listing_ok(client, monkeypatch):
    body = {"code": 200, "response": {"response": {"numFound": 1, "start": 0, "docs": [{"b_id": [1]}]}}}
    queue(client, monkeypatch, FakeResponse(200, body))
    assert client.list_bids(1)["numFound"] == 1


def test_no_data_found_is_a_real_zero(client, monkeypatch):
    queue(client, monkeypatch, FakeResponse(404, {"status": 0, "code": 404, "message": "No data found"}))
    assert client.list_bids(1, "2026-10-25", "2026-10-25") == {"numFound": 0, "start": 0, "docs": []}


def test_other_404_is_an_error(client, monkeypatch):
    queue(client, monkeypatch, FakeResponse(404, None, text="<html>Not Found</html>"),
          FakeResponse(404, None, text="<html>Not Found</html>"))
    with pytest.raises(GemError):
        client.list_bids(1)


def test_403_refreshes_session_once(client, monkeypatch):
    body = {"code": 200, "response": {"response": {"numFound": 0, "start": 0, "docs": []}}}
    replies = queue(client, monkeypatch, FakeResponse(403, None, text="forbidden"), FakeResponse(200, body))
    assert client.list_bids(1)["numFound"] == 0
    assert client.csrf == "1" * 32 and not replies


def test_unexpected_shape_is_an_error(client, monkeypatch):
    queue(client, monkeypatch, FakeResponse(200, {"code": 200, "response": {}}))
    with pytest.raises(GemError):
        client.list_bids(1)


def test_pdf_must_be_a_pdf(client, monkeypatch):
    queue(client, monkeypatch, FakeResponse(200, content=b"<html>error</html>"))
    with pytest.raises(GemError):
        client.download_pdf("/showbidDocument/1")
    queue(client, monkeypatch, FakeResponse(200, content=b"%PDF-1.4 ..."))
    assert client.download_pdf("/showbidDocument/1").startswith(b"%PDF")


# ---------------------------------------------------------------- speed rules
def dropped():
    """What requests raises when GeM closes the connection without answering."""
    return requests.ConnectionError(
        ("Connection aborted.", http.client.RemoteDisconnected("Remote end closed connection without response")))


def answer_with(client, monkeypatch, *outcomes):
    """GeM 'answers' each try with the next outcome: an exception is raised, a response returned.
    Returns (outcomes left, pauses slept)."""
    outcomes = list(outcomes)
    pauses = []

    def fake_request(*a, **k):
        o = outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o

    monkeypatch.setattr(client.session, "request", fake_request)
    # no real waits; keep only retry pauses, not the rate limiter's ~1 ms spacing
    monkeypatch.setattr("gem_bids.client.time.sleep", lambda s: pauses.append(s) if s >= 0.5 else None)
    return outcomes, pauses


URL = "https://bidplus.gem.gov.in/all-bids"


def test_dropped_connection_is_retried_quickly_without_slowing_down(client, monkeypatch):
    start = client.limiter.rate
    left, pauses = answer_with(client, monkeypatch, dropped(), FakeResponse(200, text="ok"))
    assert client._request("GET", URL).status_code == 200
    assert client.limiter.rate == start and not left
    assert pauses == [DROP_PAUSE] and client.drops == 1


def test_many_drops_are_survived(client, monkeypatch):
    # GeM drops ~40% of script requests: even 14 drops in a row must not lose the page
    _, pauses = answer_with(client, monkeypatch, *[dropped()] * (DROP_RETRIES - 1), FakeResponse(200, text="ok"))
    assert client._request("GET", URL).status_code == 200
    assert pauses == [DROP_PAUSE] * (DROP_RETRIES - 1)


def test_drops_do_not_use_up_the_error_budget(client, monkeypatch):
    # max_retries=2 in the fixture: one server error + drops must still succeed
    left, _ = answer_with(client, monkeypatch, dropped(), FakeResponse(503), dropped(), dropped(),
                          FakeResponse(200, text="ok"))
    assert client._request("GET", URL).status_code == 200 and not left


def test_server_error_still_slows_down(client, monkeypatch):
    start = client.limiter.rate
    _, pauses = answer_with(client, monkeypatch, FakeResponse(503), FakeResponse(200, text="ok"))
    client._request("GET", URL)
    assert client.limiter.rate == start / 2 and pauses == [5]


def test_timeout_still_slows_down(client, monkeypatch):
    start = client.limiter.rate
    answer_with(client, monkeypatch, requests.ReadTimeout("slow"), FakeResponse(200, text="ok"))
    client._request("GET", URL)
    assert client.limiter.rate == start / 2


def test_server_errors_give_up_after_max_retries(client, monkeypatch):
    left, pauses = answer_with(client, monkeypatch, FakeResponse(503), FakeResponse(503), FakeResponse(200))
    with pytest.raises(GemError):
        client._request("GET", URL)
    assert len(left) == 1 and pauses == [5]  # no useless wait after the last try


def test_only_drops_still_gives_up(client, monkeypatch):
    start = client.limiter.rate
    left, _ = answer_with(client, monkeypatch, *[dropped()] * DROP_RETRIES, FakeResponse(200))
    with pytest.raises(GemError, match="dropped"):
        client._request("GET", URL)
    assert client.limiter.rate == start and len(left) == 1
