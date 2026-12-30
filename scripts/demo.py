"""Self-checking demo. Only ever operates on a dedicated local demo project."""

import json
import os
import time
from uuid import uuid4

import httpx

from aftercheck_server import auth, domain, models, notifications, storage


def setup(tx):
    auth.project(tx, "demo", "demo")
    row = tx.one(
        "SELECT * FROM current_rules WHERE project='demo' AND trigger='payment.success' AND expect='course.enrolled'"
    )
    if not row:
        domain.create_rule(
            tx,
            "demo",
            "demo",
            models.Rule(
                name="Demo course",
                trigger="payment.success",
                expect="course.enrolled",
                timeout_seconds=3,
            ),
        )
    elif not row["enabled"] or row["timeout_seconds"] != 3:
        raise RuntimeError("Demo rule was changed")
    return auth.issue(tx, "demo", "demo", ["ingest", "read"], [])


def wait(predicate, seconds=25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if value := predicate():
                return value
        except httpx.TransportError:
            pass
        time.sleep(0.25)
    raise RuntimeError("Timed out waiting for " + predicate.__name__)


def main():
    if storage.mode() != "demo":
        raise SystemExit("Demo mode required")
    sink = notifications.destinations()["demo"]["sink"]["url"]
    if sink not in notifications.DEMO_URLS:
        raise SystemExit("Local receiver required")
    with (
        httpx.Client(
            base_url="http://127.0.0.1:" + os.getenv("PORT", "8000"), timeout=3, trust_env=False
        ) as api,
        httpx.Client(timeout=3, trust_env=False) as receiver,
    ):
        wait(lambda: api.get("/health/ready").is_success, 60)
        token = storage.transaction(setup)
        api.headers.update({"Authorization": "Bearer " + token})

        def emit(ref, event):
            r = api.post(
                "/v1/events", json={"event_id": ref + "-" + event, "event": event, "reference": ref}
            )
            return r.raise_for_status().json()

        def capture(kind):
            rows = receiver.get(sink.replace("/hook", "/received")).raise_for_status().json()
            return next((r for r in rows if r["reference"] == missing and r["kind"] == kind), None)

        try:
            ok, missing = "ok-" + uuid4().hex, "late-" + uuid4().hex
            receipt = emit(ok, "payment.success")
            emit(ok, "course.enrolled")
            check = (
                api.get("/v1/expectations/" + str(receipt["expectation_ids"][0]))
                .raise_for_status()
                .json()
            )
            assert check["state"] == "satisfied"
            print("Satisfied", json.dumps(receipt))
            original = emit(missing, "payment.success")
            print("Waiting for enrollment", json.dumps(original))
            alert = wait(lambda: capture("opened"))
            print("Received opening", json.dumps(alert))
            emit(missing, "course.enrolled")
            recovery = wait(lambda: capture("recovered"))
            print("Received recovery", json.dumps(recovery))
            again = emit(missing, "payment.success")
            assert again == original | {"replayed": True}
            print("Identical retry", json.dumps(again))
            iid = alert["incident_id"]
            row = api.get(f"/v1/incidents/{iid}").raise_for_status().json()
            assert row["state"] == "resolved" and row["evidence_state"] == "recovered"
            print(
                os.getenv("AFTERCHECK_DEMO_COMPOSE", "docker compose"),
                "exec api aftercheck timeline demo",
                iid,
            )
        finally:
            storage.transaction(auth.revoke, "demo", "demo", token.split(".")[0])


if __name__ == "__main__":
    main()
