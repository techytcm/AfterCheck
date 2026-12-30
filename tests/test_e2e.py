"""Loopback-only tests with disposable credentials."""

import os
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from aftercheck_server import auth, domain, models, storage


@contextmanager
def server(cmd, env, url):
    p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            assert p.poll() is None
            try:
                if httpx.get(url, timeout=0.5, trust_env=False).is_success:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            pytest.fail("Server readiness timed out")
        yield
    finally:
        p.terminate()
        p.wait(timeout=10)


def test_senders(client, tmp_path):
    py = os.getenv("SDK_PYTHON", sys.executable)
    token = storage.transaction(auth.issue, "first", "test", ["ingest", "inline"], [])
    read = storage.transaction(auth.issue, "first", "test", ["read"], [])
    storage.transaction(
        domain.create_rule,
        "first",
        "test",
        models.Rule.model_validate_json(Path("examples/rule.json").read_bytes()),
    )
    url = "http://127.0.0.1:18132"
    environment = os.environ | {
        "AFTERCHECK_URL": url,
        "AFTERCHECK_API_KEY": token,
        "AFTERCHECK_INLINE_KEY": token,
        "COURSE_DB": str(tmp_path / "course"),
        "COURSE_SESSION": secrets.token_hex(16),
    }
    for name, event in [("PAYMENT", "payment.success"), ("ENROLLMENT", "course.enrolled")]:
        path = tmp_path / name
        path.write_text(storage.transaction(auth.issue, "first", "test", ["ingest"], [event]))
        environment[name + "_KEY_FILE"] = str(path)

    def invoke(cmd, expected=0, *, timeout=15, **values):
        result = subprocess.run(
            cmd, env=environment | values, capture_output=True, text=True, timeout=timeout
        )
        if token in result.stdout + result.stderr or read in result.stdout + result.stderr:
            pytest.fail("Output contains project credential")
        if result.returncode != expected:
            pytest.fail(
                f"{cmd[0]} exited with {result.returncode}, expected {expected}\n{result.stderr}"
            )
        return result.stdout

    if os.getenv("SDK_PYTHON"):
        invoke(
            [
                py,
                "-c",
                "from importlib.util import find_spec; assert not any(map(find_spec, ['fastapi','psycopg','sqlalchemy']))",
            ]
        )
    course = [py, "examples/course_platform/app.py"]
    invoke([*course, "pay"])
    invoke([*course, "send"], 1)
    assert client.get("/v1/events/sale-9").status_code == 404
    with server(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "aftercheck_server.api:app",
            "--port",
            "18132",
            "--no-access-log",
        ],
        environment,
        url + "/health/ready",
    ):
        invoke([py, "examples/sync.py"])
        invoke([py, "examples/async_example.py"])
        invoke(["sh", "examples/send.sh"])
        if shutil.which("node"):
            invoke(["node", "examples/send.mjs"])
        assert len(client.get("/v1/expectations").json()["items"]) == 2
        invoke([*course, "send"])
        assert client.get("/v1/events/sale-9").json()["checks"][0]["state"] == "pending"
        # Simulate a lost producer acknowledgement on restart.
        import sqlite3

        with sqlite3.connect(environment["COURSE_DB"]) as db:
            db.execute("UPDATE outbox SET sent=0")
        invoke([*course, "send"])
        browser = "http://127.0.0.1:8090"
        with server([*course, "serve"], environment, browser):
            if os.getenv("RUN_BROWSER"):
                invoke(["node", "scripts/browser_check.mjs"], timeout=40)
            with httpx.Client(base_url=browser, trust_env=False) as c:
                page = c.get("/")
                assert token not in page.text and "storage" not in page.text.lower()
                assert c.post("/enroll").status_code == 403
                c.cookies.set("session", environment["COURSE_SESSION"])
                res = c.post(
                    "/enroll",
                    headers={"X-Course-Action": "enroll"},
                    json={"event": "attacker", "reference": "other"},
                )
                assert res.text == "Enrolled" and token not in str(c.cookies)
                assert client.get("/v1/events/access-9").status_code == 404
        invoke([*course, "send"])
        result = client.get("/v1/expectations?reference=course-line-9").json()
        assert len(result["items"]) == 1 and result["items"][0]["state"] == "satisfied"
        assert client.get("/v1/events/access-9").json()["reference"] == "course-line-9"


def test_rotation_and_retention(client, tmp_path):
    from aftercheck_server import maintenance
    from aftercheck_server.cli import parser, run

    first = tmp_path / "first"
    second = tmp_path / "second"
    run(parser().parse_args(["issue", "first", "--out", str(first)]))
    old = first.read_text().strip()
    prefix = old.split(".")[0]
    assert first.stat().st_mode & 0o777 == 0o600
    run(parser().parse_args(["rotate", "first", prefix, "--out", str(second)]))
    run(parser().parse_args(["revoke", "first", prefix]))
    event = {"event": "paid", "reference": "r", "event_id": "sale"}

    def post(key):
        return client.post("/v1/events", json=event, headers={"Authorization": "Bearer " + key})

    assert post(old).status_code == 401
    assert post(second.read_text().strip()).status_code == 201
    assert (
        client.post(
            "/v1/events",
            json=event
            | {
                "event_id": "active",
                "reference": "waiting",
                "expect": "fulfilled",
                "timeout_seconds": 60,
            },
        ).status_code
        == 201
    )

    def expire(tx):
        tx.query("UPDATE workflows SET last_seen=last_seen-interval '91 days'")

    storage.transaction(expire)
    assert storage.transaction(maintenance.cleanup, "first", "test", 90, False)["eligible"] == 1
    assert client.get("/v1/events/sale").status_code == 200
    assert storage.transaction(maintenance.cleanup, "first", "test", 90, True)["deleted"] == 1
    assert client.get("/v1/events/sale").status_code == 404
    assert client.get("/v1/events/active").status_code == 200
