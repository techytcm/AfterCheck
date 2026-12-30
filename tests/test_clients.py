import json
import secrets
import time

import httpx
import pytest
from aftercheck import AfterCheck, AfterCheckError, Conflict, Unavailable, seconds

from aftercheck_server import notifications
from examples.webhook_receiver.receiver import accept


@pytest.mark.parametrize("value", ["0s", "01m", "5m ", "-5", "1.5h", "1w", "1", "366d", 0, True])
def test_duration(value):
    with pytest.raises(ValueError):
        seconds(value)
    assert seconds("5m") == 300 and seconds("365d") == 31536000


def test_backoff_and_conflicts(monkeypatch):
    sent = []
    waits = []
    key = secrets.token_hex(32)
    monkeypatch.setattr(time, "sleep", waits.append)

    def post(self, path, content):
        sent.append(content)
        assert self.headers["Authorization"] == "Bearer " + key and not self.follow_redirects
        assert self.base_url.host == "service.invalid" and path == "/v1/events"
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        return httpx.Response(409, json={"code": "event_id_conflict", "secret": key})

    monkeypatch.setattr(httpx.Client, "post", post)
    with AfterCheck("https://service.invalid", key) as c, pytest.raises(Conflict) as exc:
        c.track(event_id="sale", event="paid", reference="a", expect="ship", timeout="5m")
    assert sent[0] == sent[1] and len(sent) == 2 and waits == [4]
    assert json.loads(sent[0])["timeout_seconds"] == 300
    assert key not in str(exc.value)


def test_redirect_and_transport(monkeypatch):
    key = secrets.token_hex(32)
    with pytest.raises(ValueError):
        AfterCheck("http://remote.invalid", key)
    calls = []

    def send(self, request):
        calls.append(str(request.url))
        if len(calls) > 1:
            raise httpx.ConnectError(key)
        return httpx.Response(
            307, headers={"location": "https://elsewhere.invalid"}, request=request
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with AfterCheck("https://first.invalid", key, retries=0) as c:
        for exc in [AfterCheckError, Unavailable]:
            with pytest.raises(exc) as caught:
                c.track(event="sale", reference="example", event_id="one")
            assert key not in str(caught.value)
    assert calls == ["https://first.invalid/v1/events"] * 2


def test_capture_retry(tmp_path):
    db = tmp_path / "capture"
    key = secrets.token_hex(32)

    def signed(seq, id, offset=0):
        ts = str(int(time.time()) + offset)
        body = json.dumps({"sequence": seq, "incident_id": 10, "project": "p", "id": id}).encode()
        return {
            "AfterCheck-Delivery": id,
            "AfterCheck-Timestamp": ts,
            "AfterCheck-Signature": notifications.signature(key, ts, id, body),
        }, body

    headers, body = signed(1, "a")
    assert not accept(db, [key], headers, body + b" ")
    assert not accept(db, [key], *signed(1, "a", -600))
    assert accept(db, [key], headers, body)
    assert accept(db, ["new", key], *signed(1, "a", 2))
    assert accept(db, [key], *signed(2, "b"))
    assert accept(db, [key], *signed(1, "late"))
    import sqlite3

    with sqlite3.connect(db) as c:
        assert c.execute("SELECT id FROM received ORDER BY seq").fetchall() == [("a",), ("b",)]


def test_prod(monkeypatch):
    from aftercheck_server import storage

    monkeypatch.setenv("AFTERCHECK_MODE", "production")
    storage.engine.cache_clear()
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/dev")
    with pytest.raises(ValueError):
        storage.engine()
    monkeypatch.setenv(
        "DESTINATIONS",
        json.dumps(
            {
                "p": {
                    "sink": {
                        "type": "webhook",
                        "url": "http://receiver:8081/hook",
                        "secret": "DISPOSABLE_SECRET",
                    }
                }
            }
        ),
    )
    with pytest.raises(ValueError):
        notifications.destinations()
    monkeypatch.setenv(
        "DESTINATIONS",
        json.dumps(
            {
                "p": {
                    "sink": {
                        "type": "webhook",
                        "url": "https://example.invalid/hook",
                        "secret": "DISPOSABLE_SECRET",
                    }
                }
            }
        ),
    )
    with pytest.raises(ValueError):
        notifications.destinations(worker=True)
