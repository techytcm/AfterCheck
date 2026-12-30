import hashlib
import re
import secrets

from .models import ID, NAME
from .storage import Problem, required

SCOPES = {"ingest", "inline", "read", "rules", "operate", "metrics"}


def project(tx, p, actor, freshness=None):
    if not re.fullmatch(ID, p):
        raise ValueError("Invalid project")
    row = tx.one(
        "INSERT INTO projects(project,freshness_seconds) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING project",
        p,
        freshness,
    )
    if row:
        tx.audit(p, actor, "create_project", p)
    return p


def issue(tx, p, actor, scopes, events):
    if not scopes or not set(scopes) <= SCOPES or not all(re.fullmatch(NAME, e) for e in events):
        raise ValueError("Invalid scope or event")
    prefix = "ac_" + secrets.token_hex(8)
    token = prefix + "." + secrets.token_urlsafe(32)
    tx.query(
        "INSERT INTO api_keys(prefix,project,verifier,scopes,events) VALUES(%s,%s,%s,%s,%s)",
        prefix,
        p,
        hashlib.sha256(token.encode()).digest(),
        scopes,
        events,
    )
    tx.audit(p, actor, "issue", prefix)
    return token


def revoke(tx, p, actor, prefix):
    required(
        tx.one(
            "UPDATE api_keys SET revoked_at=coalesce(revoked_at,clock_timestamp()) WHERE project=%s AND prefix=%s RETURNING prefix",
            p,
            prefix,
        )
    )
    tx.audit(p, actor, "revoke", prefix)


def authorize(tx, header, scope, event=None):
    bad = Problem(401, "unauthorized", "Valid bearer credential required")
    if not re.fullmatch(r"Bearer ac_[a-f0-9]{16}\.[A-Za-z0-9_-]{43}", header):
        raise bad
    token = header[7:]
    key = tx.one(
        "SELECT * FROM api_keys WHERE prefix=%s AND revoked_at IS NULL", token.split(".")[0]
    )
    if not key or not secrets.compare_digest(
        key["verifier"], hashlib.sha256(token.encode()).digest()
    ):
        raise bad
    if (
        scope not in key["scopes"]
        or event
        and (
            key["events"]
            and event.event not in key["events"]
            or event.expect
            and "inline" not in key["scopes"]
        )
    ):
        raise Problem(403, "forbidden", "Credential lacks permission")
    return key["project"], key["prefix"]
