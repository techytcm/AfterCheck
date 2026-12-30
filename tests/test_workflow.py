from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from aftercheck_server import api, auth, domain, notifications
from aftercheck_server.storage import transaction

rule = dict(
    name="course",
    trigger="payment.success",
    expect="course.enrolled",
    timeout_seconds=300,
    enabled=True,
)
paid = dict(event="payment.success", reference="line", event_id="paid")
enrolled = dict(event="course.enrolled", reference="line", event_id="enrolled")


def sql(query, *args):
    return transaction(lambda tx: tx.all(query, *args))


def send(c, event, status=201, **kw):
    resp = c.post("/v1/events", json=event, **kw)
    assert resp.status_code == status, resp.text
    return resp.json()


def seed(c):
    r = c.post("/v1/rules", json=rule)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def overdue():
    sql("UPDATE expectations SET due_at=clock_timestamp()-interval '1 second' RETURNING id")


def scan():
    return transaction(domain.deadlines, api.targets)


def test_equality():
    t = datetime.now(UTC)
    late = t + timedelta(microseconds=1)
    assert domain.decide(t, t, None) == "pending"
    assert domain.decide(t, late, t) == "satisfied"
    assert domain.decide(t, late, late) == "recovered"
    assert domain.decide(t, late, None) == "overdue"


@pytest.mark.parametrize("early", [True, False])
def test_receipt(client, early):
    c = client
    seed(c)
    first, second = (enrolled, paid) if early else (paid, enrolled)
    receipt = send(c, first)
    check = send(c, second)["expectation_ids"][0]
    assert c.get(f"/v1/expectations/{check}").json()["state"] == "satisfied"
    assert send(c, first | dict(metadata={}), 200) == receipt | {"replayed": True}
    assert c.get("/v1/events/enrolled").json()["checks"][0]["state"] == "satisfied"
    assert send(c, paid | dict(metadata={"new": True}), 409)["code"] == "event_id_conflict"
    assert send(c, paid | dict(event_id="another"), 409)["code"] == "observation_exists"


def test_revision_inline_and_paging(client):
    c = client
    rid = seed(c)
    event = paid | dict(expect=rule["expect"], timeout_seconds=300)
    receipt = send(c, event)
    assert len(receipt["expectation_ids"]) == 1
    path = f"/v1/rules/{rid}"
    patch = {"revision": 1, "enabled": False}
    assert c.patch(path, json=patch).json()["revision"] == 2
    assert c.patch(path, json=patch).status_code == 409
    assert send(c, event, 200)["expectation_ids"] == receipt["expectation_ids"]
    assert send(c, event | dict(event_id="two", reference="r2"), 409)["code"] == "inline_conflict"
    assert (
        c.patch(path, json={"revision": 2, "enabled": True, "timeout_seconds": 5}).status_code
        == 200
    )
    send(c, event | dict(event_id="two", reference="r2"), 409)
    send(c, paid | dict(event_id="two", reference="r2", expect="extra", timeout_seconds=1))
    page = c.get("/v1/expectations?limit=1").json()
    assert page["items"][0]["timeout_seconds"] == 300
    assert len(c.get("/v1/expectations?cursor=" + page["next_cursor"]).json()["items"]) == 2
    assert c.get("/v1/expectations?state=pending&reference=r2").json()["items"][0]["revision"] == 3


def test_first_observations(client):
    seed(client)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda i: client.post("/v1/events", json=paid), range(16)))
        assert sorted(r.status_code for r in results) == [200] * 15 + [201]
        assert len({r.json()["expectation_ids"][0] for r in results}) == 1
        bodies = [
            e | {"reference": "r2", "event_id": e["event_id"] + "2"} for e in [paid, enrolled]
        ]
        assert all(
            r.status_code == 201
            for r in pool.map(lambda e: client.post("/v1/events", json=e), bodies)
        )
        conflict = [paid | dict(reference=f"ref{i}", event_id="one") for i in range(6)]
        assert (
            sorted(
                r.status_code
                for r in pool.map(lambda e: client.post("/v1/events", json=e), conflict)
            )
            == [201] + [409] * 5
        )
    assert len(sql("SELECT * FROM workflows")) == 3
    assert sql("SELECT state FROM expectations WHERE reference='r2'")[0]["state"] == "satisfied"


@pytest.mark.parametrize("mode", ["late", "manual", "race", "automatic"])
def test_transitions(client, mode):
    seed(client)
    send(client, paid)
    overdue()
    if mode == "race":
        with ThreadPoolExecutor(6) as pool:
            tasks = [pool.submit(scan) for _ in range(5)] + [pool.submit(send, client, enrolled)]
            for task in tasks:
                task.result()
    else:
        if mode != "late":
            assert scan() == 1
            assert scan() == 0
        if mode == "manual":
            iid = sql("SELECT id FROM incidents")[0]["id"]
            path = f"/v1/incidents/{iid}"
            for _ in range(2):
                assert client.post(path + "/acknowledge").json()["state"] == "acknowledged"
            for _ in range(2):
                assert (
                    client.post(path + "/resolve", json={"reason": "reviewed"}).json()["state"]
                    == "resolved"
                )
            assert client.get(path).json()["evidence_state"] == "overdue"
        send(client, enrolled)
    incidents = client.get("/v1/incidents").json()["items"]
    assert len(incidents) == 1
    row = client.get("/v1/incidents/" + str(incidents[0]["id"])).json()
    assert row["state"] == "resolved" and row["evidence_state"] == "recovered"
    assert row["detection_delay_seconds"] > 0 and row["lateness"] > 0
    actions = [r["action"] for r in row["history"]]
    if mode == "manual":
        assert actions == ["opened", "acknowledged", "resolved", "recovered"]
        assert row["reason"] == "reviewed"
    elif mode == "late":
        assert actions == ["late_arrival"]
    assert len(row["deliveries"]) == (1 if actions == ["late_arrival"] else 2)
    assert len(sql("SELECT * FROM jobs WHERE state='ready'")) == 1


def test_lease_retry(client):
    seed(client)
    send(client, paid)
    overdue()
    scan()
    first = transaction(notifications.claim)
    assert transaction(notifications.claim) is None
    sql("UPDATE jobs SET lease_until=clock_timestamp()-interval '1 second' RETURNING id")
    job = transaction(notifications.claim)
    assert first["id"] == job["id"] and first["owner"] != job["owner"]
    assert not transaction(notifications.finish, first, "accepted", False, 0)
    transaction(notifications.finish, job, "http_400", False, 0)
    path = f"/v1/deliveries/{job['id']}/retry"
    assert client.post(path, json={"reason": "fixed"}).status_code == 200
    assert client.post(path, json={"reason": "fixed"}).status_code == 409
    assert transaction(notifications.claim)["id"] == job["id"]


def test_security(client, capsys):
    c = client
    rid = seed(c)
    token = transaction(auth.issue, "first", "test", ["ingest"], [paid["event"]])
    headers = {"Authorization": "Bearer " + token}
    send(c, paid, headers=headers)
    send(c, enrolled, 403, headers=headers)
    send(c, paid | dict(expect="abc", timeout_seconds=1), 403, headers=headers)
    assert c.get("/v1/status", headers=headers).status_code == 403
    assert token not in str(sql("SELECT * FROM api_keys"))
    transaction(auth.revoke, "first", "test", token.split(".")[0])
    send(c, paid, 401, headers=headers)
    for bad in [
        dict(project="second"),
        dict(metadata={"nested": []}),
        dict(event_id=""),
        dict(timeout_seconds=0),
        dict(event=".no"),
        dict(occurred_at="2026-01-01T00:00:00"),
        dict(metadata={"unsafe": token}),
    ]:
        assert token not in str(send(c, paid | bad, 422))
    resp = c.post("/v1/events", content="a" * 33000)
    assert resp.status_code == 413 and resp.headers["content-type"] == "application/problem+json"
    assert token not in capsys.readouterr().out
    docs = c.get("/docs").text
    assert token not in docs and "<script" not in docs and "<input" not in docs
    c.headers.update(
        {
            "Authorization": "Bearer "
            + transaction(auth.issue, "second", "test", list(auth.SCOPES), [])
        }
    )
    send(c, enrolled)
    overdue()
    scan()
    iid = sql("SELECT id FROM incidents")[0]["id"]
    assert c.get(f"/v1/rules/{rid}").status_code == 404
    assert c.post(f"/v1/incidents/{iid}/acknowledge").status_code == 404
    assert c.get("/v1/deliveries").json()["items"] == []
    assert send(c, paid)["expectation_ids"] == []
    assert c.get("/v1/incidents").json()["items"] == []


def test_unavailable(client, monkeypatch):
    import psycopg

    def unavailable(*args):
        raise psycopg.OperationalError("sensitive DSN")

    monkeypatch.setattr(api, "transaction", unavailable)
    assert "sensitive" not in str(send(client, paid, 503))
    assert not sql("SELECT * FROM events")
