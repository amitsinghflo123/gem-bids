"""Client behaviour with fake GeM replies (no network)."""

import pytest

from gem_bids.client import GemClient, GemError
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
