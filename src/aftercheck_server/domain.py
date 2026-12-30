"""All changes to evidence and incidents serialize on the workflow row."""

from datetime import timedelta

from psycopg.types.json import Jsonb

from .models import Event, Revision, Rule
from .storage import Problem, required


def create_rule(tx, p, actor, rule: Rule):
    row = tx.one(
        """INSERT INTO rules(project,trigger,expect) VALUES(%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING id""",
        p,
        rule.trigger,
        rule.expect,
    )
    if not row:
        raise Problem(409, "rule_exists", "Rule pair already configured")
    return _revision(tx, p, actor, row["id"], 1, rule.model_dump())


def _revision(tx, p, actor, id, version, values):
    tx.query(
        """INSERT INTO revisions(project,rule_id,revision,name,timeout_seconds,enabled)
        VALUES(%s,%s,%s,%s,%s,%s)""",
        p,
        id,
        version,
        values["name"],
        values["timeout_seconds"],
        values["enabled"],
    )
    tx.audit(p, actor, "rule_revision", f"{id}/{version}")
    return tx.one("SELECT * FROM current_rules WHERE project=%s AND id=%s", p, id)


def revise(tx, p, actor, id, patch: Revision):
    required(tx.one("SELECT id FROM rules WHERE project=%s AND id=%s FOR UPDATE", p, id))
    current = tx.one("SELECT * FROM current_rules WHERE project=%s AND id=%s", p, id)
    if patch.revision != current["revision"]:
        raise Problem(409, "revision_conflict", "Reload the latest revision")
    return _revision(
        tx, p, actor, id, patch.revision + 1, current | patch.model_dump(exclude_none=True)
    )


def decide(due, now, evidence_at):
    if evidence_at is not None:
        return "satisfied" if evidence_at <= due else "recovered"
    return "overdue" if now > due else "pending"


def lock(tx, p, ref):
    required(
        tx.one(
            "SELECT reference FROM workflows WHERE project=%s AND reference=%s FOR UPDATE", p, ref
        )
    )
    return tx.one("SELECT clock_timestamp() AS t")["t"]


def _history(tx, p, id, now, action, actor="monitor", reason=None):
    tx.query(
        """INSERT INTO history(project,incident_id,at,action,actor,reason)
        VALUES(%s,%s,%s,%s,%s,%s)""",
        p,
        id,
        now,
        action,
        actor,
        reason,
    )


def _enqueue(tx, incident, kind, destinations):
    p, id, seq = incident["project"], incident["id"], incident["sequence"]
    # An already leased request can still arrive. Receivers also check sequence.
    tx.query(
        """UPDATE jobs SET state='superseded',owner=NULL,lease_until=NULL
        WHERE project=%s AND incident_id=%s AND sequence<%s AND state IN ('ready','failed','leased')""",
        p,
        id,
        seq,
    )
    for dest in destinations.get(p, {}):
        tx.query(
            """INSERT INTO jobs(project,incident_id,sequence,destination,kind)
            VALUES(%s,%s,%s,%s,%s)""",
            p,
            id,
            seq,
            dest,
            kind,
        )


def evaluate(tx, c, now, destinations):
    p, id = c["project"], c["id"]
    evidence = tx.one(
        """SELECT event_id,received_at FROM events WHERE project=%s AND reference=%s AND event=%s
        AND received_at>=%s""",
        p,
        c["reference"],
        c["expect"],
        c["due_at"] - timedelta(seconds=c["timeout_seconds"], days=30),
    )
    state = decide(c["due_at"], now, evidence and evidence["received_at"])
    if state == c["state"]:
        return
    tx.query(
        "UPDATE expectations SET state=%s,evidence_id=%s WHERE project=%s AND id=%s",
        state,
        evidence and evidence["event_id"],
        p,
        id,
    )
    if state in ("satisfied", "pending"):
        return
    recovered = now if state == "recovered" else None
    if c["state"] == "pending":
        incident = tx.one(
            """INSERT INTO incidents(project,expectation_id,detected_at,state,resolved_at,recovered_at)
            VALUES(%s,%s,%s,%s,%s,%s) RETURNING *""",
            p,
            id,
            now,
            "resolved" if recovered else "open",
            recovered,
            recovered,
        )
        kind = "late_arrival" if recovered else "opened"
    else:
        incident = tx.one(
            """UPDATE incidents SET recovered_at=%s,
            sequence=sequence+CASE WHEN resolved_at IS NULL THEN 1 ELSE 0 END,
            state='resolved',resolved_at=coalesce(resolved_at,%s)
            WHERE project=%s AND expectation_id=%s RETURNING *""",
            now,
            now,
            p,
            id,
        )
        kind = "recovered"
    _history(tx, p, incident["id"], now, kind)
    if not incident["reason"]:
        _enqueue(tx, incident, kind, destinations)


def _snapshot(tx, p, e):
    rules = tx.all("SELECT * FROM current_rules WHERE project=%s AND trigger=%s", p, e.event)
    checks = {r["expect"]: r for r in rules if r["enabled"]}
    if e.expect:
        for r in rules:
            if r["expect"] == e.expect and (
                not r["enabled"] or r["timeout_seconds"] != e.timeout_seconds
            ):
                raise Problem(
                    409, "inline_conflict", "Matching rule is disabled or has another timeout"
                )
        checks.setdefault(e.expect, dict(id=None, revision=None, timeout_seconds=e.timeout_seconds))
    return checks


def _replay(tx, p, e, body):
    row = tx.one(
        """SELECT event_id,reference,received_at,expectation_ids,content=%s AS identical
        FROM events WHERE project=%s AND event_id=%s""",
        body,
        p,
        e.event_id,
    )
    if row:
        if not row.pop("identical"):
            raise Problem(409, "event_id_conflict", "Event ID already has different content")
        return row | {"replayed": True}


def ingest(tx, p, e: Event, destinations):
    ref = e.reference
    tx.query(
        "INSERT INTO workflows(project,reference) VALUES(%s,%s) ON CONFLICT DO NOTHING", p, ref
    )
    now = lock(tx, p, ref)
    tx.query("SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))", p, e.event_id)
    body = Jsonb(e.model_dump(mode="json"))
    if replay := _replay(tx, p, e, body):
        return replay
    if tx.one(
        "SELECT 1 FROM events WHERE project=%s AND reference=%s AND event=%s", p, ref, e.event
    ):
        raise Problem(
            409, "observation_exists", "This project already recorded that event for the reference"
        )
    checks = _snapshot(tx, p, e)
    new = []
    for expected, r in checks.items():
        due = now + timedelta(seconds=r["timeout_seconds"])
        new.append(
            tx.one(
                """INSERT INTO expectations(project,reference,trigger_id,expect,rule_id,
            revision,timeout_seconds,due_at,state) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'pending') RETURNING *""",
                p,
                ref,
                e.event_id,
                expected,
                r["id"],
                r["revision"],
                r["timeout_seconds"],
                due,
            )
        )
    waiting = tx.all(
        """SELECT * FROM expectations WHERE project=%s AND reference=%s AND expect=%s
        AND state IN ('pending','overdue')""",
        p,
        ref,
        e.event,
    )
    ids = sorted(c["id"] for c in new + waiting)
    row = tx.one(
        """INSERT INTO events(project,event_id,reference,event,received_at,content,expectation_ids)
        VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        RETURNING event_id,reference,received_at,expectation_ids""",
        p,
        e.event_id,
        ref,
        e.event,
        now,
        body,
        ids,
    )
    if not row:
        # Another reference can concurrently claim the same immutable event ID.
        raise Problem(409, "event_id_conflict", "Event ID already has different content")
    tx.query("UPDATE workflows SET last_seen=%s WHERE project=%s AND reference=%s", now, p, ref)
    for check in new + waiting:
        evaluate(tx, check, now, destinations)
    return row | {"replayed": False}


def deadlines(tx, destinations, limit=32):
    candidates = tx.all(
        """SELECT w.project,w.reference FROM expectations e JOIN workflows w
        USING(project,reference) WHERE e.state='pending' AND due_at<statement_timestamp()
        ORDER BY due_at LIMIT %s FOR UPDATE OF w SKIP LOCKED""",
        limit,
    )
    for w in candidates:
        p, ref = w["project"], w["reference"]
        now = tx.one("SELECT clock_timestamp() AS t")["t"]
        for c in tx.all(
            """SELECT * FROM expectations WHERE project=%s AND reference=%s
            AND state='pending' AND due_at<%s""",
            p,
            ref,
            now,
        ):
            evaluate(tx, c, now, destinations)
    return len(candidates)


def action(tx, p, actor, id, reason, destinations):
    ref = required(
        tx.one(
            """SELECT e.reference FROM incidents i JOIN expectations e
        ON e.project=i.project AND e.id=i.expectation_id WHERE i.project=%s AND i.id=%s""",
            p,
            id,
        )
    )["reference"]
    now = lock(tx, p, ref)
    incident = tx.one("SELECT * FROM incidents WHERE project=%s AND id=%s", p, id)
    if incident["state"] == "resolved" or (reason is None and incident["state"] == "acknowledged"):
        return incident
    if reason:
        incident = tx.one(
            """UPDATE incidents SET state='resolved',reason=%s,resolved_at=%s,sequence=sequence+1
            WHERE project=%s AND id=%s RETURNING *""",
            reason,
            now,
            p,
            id,
        )
        _enqueue(tx, incident, "resolved", destinations)
    else:
        incident = tx.one(
            "UPDATE incidents SET state='acknowledged' WHERE project=%s AND id=%s RETURNING *",
            p,
            id,
        )
    _history(tx, p, id, now, incident["state"], actor, reason)
    tx.audit(p, actor, incident["state"], id, reason)
    return incident
