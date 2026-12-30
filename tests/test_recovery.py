import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from aftercheck_server import api, domain, notifications, storage
from examples.webhook_receiver.receiver import accept


def rows(q):
    return storage.transaction(lambda tx: tx.all(q))


def wait_for(predicate):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.08)
    raise AssertionError("Worker timeout")


def test_downtime_and_concurrent_workers(client, tmp_path):
    config = {
        "first": {
            "local": {
                "type": "webhook",
                "url": "http://127.0.0.1:18081/hook",
                "secret": "TEST_SIGNING",
            }
        }
    }
    key = tmp_path / "key"
    key.write_text(secrets.token_hex(32))
    env = os.environ | {
        "AFTERCHECK_MODE": "demo",
        "DESTINATIONS": json.dumps(config),
        "TEST_SIGNING_FILE": str(key),
        "RECEIVER_KEYS": str(key),
        "CAPTURE_DB": str(tmp_path / "receiver"),
        "PORT": "18081",
        "BIND": "127.0.0.1",
    }

    def launch(stack, *cmd):
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL)

        def stop():
            p.terminate()
            p.wait(timeout=10)

        stack.callback(stop)
        return p

    with ExitStack() as stack:
        launch(stack, "aftercheck", "worker")
        wait_for(lambda: rows("SELECT * FROM workers"))
    for i in range(8):
        event = dict(
            reference=f"line-{i}",
            event_id=f"sale-{i}",
            event="paid",
            expect="access",
            timeout_seconds=1,
        )
        assert client.post("/v1/events", json=event).status_code == 201
    wait_for(lambda: not rows("SELECT * FROM expectations WHERE due_at>=clock_timestamp()"))
    assert not rows("SELECT * FROM incidents")
    with ExitStack() as stack:
        import sys

        launch(stack, sys.executable, "examples/webhook_receiver/receiver.py")
        for _ in range(2):
            launch(stack, "aftercheck", "worker")
        wait_for(lambda: len(rows("SELECT * FROM workers")) == 3)
        wait_for(lambda: len(rows("SELECT * FROM jobs WHERE state='sent'")) == 8)
    assert len(rows("SELECT * FROM incidents")) == len(rows("SELECT * FROM jobs")) == 8
    assert storage.transaction(domain.deadlines, api.targets) == 0


def test_timeout_after_accept(client, tmp_path, monkeypatch):
    event = dict(
        reference="line", event_id="sale", event="paid", expect="access", timeout_seconds=5
    )
    assert client.post("/v1/events", json=event).status_code == 201
    rows("UPDATE expectations SET due_at=clock_timestamp()-interval '1 second' RETURNING id")
    storage.transaction(domain.deadlines, api.targets)
    key = secrets.token_hex(32)
    monkeypatch.setenv("RETRY_SECRET", key)
    db = tmp_path / "capture"
    ids = []

    class SlowOnce(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert accept(db, [key], self.headers, body)
            ids.append(self.headers["AfterCheck-Delivery"])
            if len(ids) == 1:
                time.sleep(0.45)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    import httpx

    stream = httpx.stream

    def short_timeout(*args, **kwargs):
        return stream(*args, **(kwargs | {"timeout": 0.25}))

    monkeypatch.setattr(httpx, "stream", short_timeout)
    with ThreadingHTTPServer(("127.0.0.1", 0), SlowOnce) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = {
            "first": {
                "local": {
                    "type": "webhook",
                    "secret": "RETRY_SECRET",
                    "url": f"http://127.0.0.1:{server.server_port}/hook",
                }
            }
        }
        try:
            assert notifications.send_one(config)
            assert rows("SELECT state,last_error FROM jobs") == [
                {"state": "ready", "last_error": "network_unknown"}
            ]
            wait_for(lambda: notifications.send_one(config))
            assert rows("SELECT state FROM jobs")[0]["state"] == "sent"
            assert len(ids) == 2 and ids[0] == ids[1]
            with closing(sqlite3.connect(db)) as c:
                assert c.execute("SELECT count(*) FROM received").fetchone()[0] == 1
        finally:
            server.shutdown()
            thread.join()
