import hmac
import json
import os
import random
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .models import ID
from .storage import Problem, mode, required, secret, transaction

DEMO_URLS = {"http://receiver:8081/hook", "http://127.0.0.1:18081/hook"}


def destinations(worker=False):
    config = json.loads(os.getenv("DESTINATIONS", "{}"))
    if not isinstance(config, dict):
        raise ValueError("Invalid destinations")
    for p, targets in config.items():
        if not re.fullmatch(ID, p) or not isinstance(targets, dict):
            raise ValueError("Invalid project")
        for name, d in targets.items():
            if not re.fullmatch(ID, name) or not re.fullmatch("[A-Z][A-Z0-9_]+", d["secret"]):
                raise ValueError("Invalid destination")
            if d["type"] == "webhook":
                url = urlsplit(d["url"])
                if (
                    url.scheme != "https"
                    or not url.hostname
                    or url.username
                    or url.password
                    or url.query
                    or url.fragment
                ) and not (mode() == "demo" and d["url"] in DEMO_URLS):
                    raise ValueError("Unsafe destination")
            elif d["type"] == "smtp":
                if not all(
                    d.get(k) and "\n" not in d[k] and "\r" not in d[k]
                    for k in ("host", "user", "from", "to")
                ):
                    raise ValueError("Invalid SMTP destination")
            else:
                raise ValueError("Invalid destination type")
            if worker and len(secret(d["secret"])) < (32 if d["type"] == "webhook" else 1):
                raise ValueError("Missing or invalid delivery secret")
    return config


def claim(tx):
    job = tx.one(
        """WITH candidate AS (
        SELECT project,id FROM jobs WHERE (state='ready' AND next_at<=statement_timestamp())
        OR (state='leased' AND lease_until<statement_timestamp())
        ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED)
        UPDATE jobs j SET attempts=j.attempts+1,owner=%s,state='leased',
        lease_until=clock_timestamp()+interval '45 seconds' FROM candidate c
        WHERE j.project=c.project AND j.id=c.id RETURNING j.*""",
        uuid4(),
    )
    if job:
        tx.query(
            "INSERT INTO attempts(project,delivery_id,number) VALUES(%s,%s,%s)",
            job["project"],
            job["id"],
            job["attempts"],
        )
        if job["body"] is not None:
            return job
        context = tx.one(
            """SELECT e.reference,e.trigger_id,e.expect,e.due_at,i.detected_at,i.resolved_at,
            i.recovered_at FROM incidents i JOIN expectations e ON e.project=i.project AND e.id=i.expectation_id
            WHERE i.project=%s AND i.id=%s""",
            job["project"],
            job["incident_id"],
        )
        payload = {k: job[k] for k in ("project", "id", "incident_id", "kind", "sequence")}
        payload.update(
            {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in context.items()}
        )
        job["body"] = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
        tx.query(
            "UPDATE jobs SET body=%s WHERE project=%s AND id=%s",
            job["body"],
            job["project"],
            job["id"],
        )
    return job


def signature(key, ts, id, body):
    return "v1=" + hmac.digest(key.encode(), f"{ts}.{id}.".encode() + body, "sha256").hex()


def deliver(job, d):
    if not d:
        return "destination_disabled", False, 0
    body = job["body"]
    try:
        key = secret(d["secret"])
        if not key:
            return "secret_unavailable", True, 0
        if d["type"] == "smtp":
            msg = EmailMessage()
            msg["From"], msg["To"] = d["from"], d["to"]
            msg["Subject"] = f"AfterCheck #{job['incident_id']} · {job['kind']} · {job['sequence']}"
            msg.set_content(body.decode())
            with smtplib.SMTP_SSL(
                d["host"], d.get("port", 465), timeout=5, context=ssl.create_default_context()
            ) as smtp:
                smtp.login(d["user"], key)
                smtp.send_message(msg)
            return "accepted", False, 0
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "AfterCheck-Timestamp": ts,
            "AfterCheck-Delivery": str(job["id"]),
            "AfterCheck-Signature": signature(key, ts, job["id"], body),
        }
        with httpx.stream(
            "POST",
            d["url"],
            headers=headers,
            content=body,
            timeout=5,
            trust_env=False,
            follow_redirects=False,
        ) as r:
            if 200 <= r.status_code < 300:
                return "accepted", False, 0
            wait = r.headers.get("Retry-After", "")
            return (
                f"http_{r.status_code}",
                r.status_code in (408, 429) or r.status_code >= 500,
                int(wait) if re.fullmatch("[0-9]{1,6}", wait) else 0,
            )
    except smtplib.SMTPResponseException as exc:
        return "smtp_error", 400 <= exc.smtp_code < 500, 0
    except (httpx.HTTPError, OSError, smtplib.SMTPException):
        return "network_unknown", True, 0


def finish(tx, job, result, retry, delay):
    state = "sent" if result == "accepted" else "failed"
    if retry and job["failures"] < 5:
        state = "ready"
    delay = max(delay, random.uniform(0.75, 1.25) * 2 ** min(job["failures"], 6))
    p, id = job["project"], job["id"]
    updated = tx.one(
        """UPDATE jobs SET state=%s,owner=NULL,lease_until=NULL,last_error=%s,
        failures=failures+%s,next_at=clock_timestamp()+%s*interval '1 second'
        WHERE project=%s AND id=%s AND owner=%s AND state='leased' RETURNING id""",
        state,
        None if state == "sent" else result,
        int(state != "sent"),
        delay,
        p,
        id,
        job["owner"],
    )
    if updated:
        tx.query(
            """UPDATE attempts SET finished_at=clock_timestamp(),result=%s
            WHERE project=%s AND delivery_id=%s AND number=%s""",
            result,
            p,
            id,
            job["attempts"],
        )
    return bool(updated)


def retry_failed(tx, p, actor, id, reason):
    row = required(tx.one("SELECT state FROM jobs WHERE project=%s AND id=%s FOR UPDATE", p, id))
    if row["state"] != "failed":
        raise Problem(409, "not_retryable", "Only terminal failures can be retried")
    tx.audit(p, actor, "retry", id, reason)
    return tx.one(
        """UPDATE jobs SET state='ready',failures=0,next_at=clock_timestamp()
        WHERE project=%s AND id=%s RETURNING id,state""",
        p,
        id,
    )


def send_one(config):
    job = transaction(claim)
    if not job:
        return False
    result = deliver(job, config.get(job["project"], {}).get(job["destination"]))
    transaction(finish, job, *result)
    print(
        json.dumps(
            {
                "delivery": str(job["id"]),
                "incident": job["incident_id"],
                "attempt": job["attempts"],
                "result": result[0],
            }
        ),
        flush=True,
    )
    return True
