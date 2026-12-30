from datetime import datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field

from .models import Identifier
from .storage import Problem, required


class Filter(BaseModel):
    reference: Identifier | None = None
    state: str | None = Field(default=None, max_length=24)
    rule_id: int | None = Field(default=None, gt=0, lt=2**63)
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    cursor: str | None = Field(default=None, max_length=40)
    limit: int = Field(default=50, ge=1, le=100)


SOURCES = {
    "rules": ("r.*", "current_rules r", "r"),
    "expectations": ("e.*", "expectations e", "e"),
    "incidents": (
        "i.*,e.reference,e.expect,e.rule_id,e.due_at,e.state evidence_state",
        "incidents i JOIN expectations e ON i.project=e.project AND i.expectation_id=e.id",
        "i",
    ),
    "deliveries": (
        "j.project,j.id,j.sequence,j.incident_id,j.destination,j.kind,j.state,j.attempts,j.next_at,j.lease_until,j.last_error,e.reference",
        "jobs j JOIN incidents i ON j.project=i.project AND j.incident_id=i.id JOIN expectations e ON i.project=e.project AND i.expectation_id=e.id",
        "j",
    ),
}


def listing(tx, p, resource, filters):
    fields, source, alias = SOURCES[resource]
    where = [f"{alias}.project=%s"]
    args = [p]
    if filters.cursor:
        try:
            cursor = UUID(filters.cursor) if alias == "j" else int(filters.cursor)
            if isinstance(cursor, int) and not 0 < cursor < 2**63:
                raise ValueError()
        except ValueError:
            raise Problem(422, "invalid_cursor", "Use a returned cursor") from None
        where.append(f"{alias}.id>%s")
        args.append(cursor)
    if filters.state and alias != "r":
        where.append(f"{alias}.state=%s")
        args.append(filters.state)
    if alias != "r":
        for key, cond in (
            ("reference", "e.reference="),
            ("rule_id", "e.rule_id="),
            ("since", "e.due_at>="),
            ("until", "e.due_at<"),
        ):
            if (value := getattr(filters, key)) is not None:
                where.append(cond + "%s")
                args.append(value)
    items = tx.all(
        f"SELECT {fields} FROM {source} WHERE {' AND '.join(where)} ORDER BY {alias}.id LIMIT %s",
        *args,
        filters.limit + 1,
    )
    return {
        "items": items[: filters.limit],
        "next_cursor": str(items[-2]["id"]) if len(items) > filters.limit else None,
    }


def status(tx, p, destinations):
    data = required(
        tx.one(
            """SELECT project,coverage_from,freshness_seconds,clock_timestamp() AS server_time,
        (SELECT max(received_at) FROM events WHERE project=p.project) last_event,
        (SELECT max(seen_at) FROM workers) worker_seen,
        (SELECT min(due_at) FROM expectations WHERE project=p.project AND state='pending') oldest_pending,
        (SELECT count(*) FROM jobs WHERE project=p.project AND state='failed') failed_deliveries
        FROM projects p WHERE project=%s""",
            p,
        )
    )
    now = data["server_time"]

    def age(t: datetime | None):
        return max(0.0, (now - t).total_seconds()) if t else None

    data["worker_age_seconds"] = age(data["worker_seen"])
    data["lag_seconds"] = age(data["oldest_pending"]) or 0
    data["worker"] = (
        "unknown"
        if not data["worker_seen"]
        else "stale"
        if data["worker_age_seconds"] > 30
        else "recent"
    )
    data["producer"] = "unknown"
    if data["freshness_seconds"] and data["last_event"]:
        data["producer"] = (
            "stale" if age(data["last_event"]) > data["freshness_seconds"] else "recent"
        )
    data["evidence_gaps"] = [k for k in ("producer", "worker") if data[k] == "stale"]
    data["alerting"] = bool(destinations.get(p))
    data["warnings"] = [] if data["alerting"] else ["Alerting disabled"]
    return data


def event_detail(tx, p, id):
    event = required(
        tx.one(
            """SELECT event_id,reference,event,received_at,content,expectation_ids
        FROM events WHERE project=%s AND event_id=%s""",
            p,
            id,
        )
    )
    event["checks"] = tx.all(
        """SELECT * FROM expectations WHERE project=%s AND reference=%s
        AND (trigger_id=%s OR evidence_id=%s) ORDER BY id""",
        p,
        event["reference"],
        id,
        id,
    )
    return event


def timeline(tx, p, id, destinations, incident=False):
    condition = "i.id" if incident else "e.id"
    row = required(
        tx.one(
            f"""SELECT e.*,i.id incident_id,i.state incident_state,i.detected_at,i.resolved_at,
        i.recovered_at,i.reason,extract(epoch from i.detected_at-e.due_at)::float detection_delay_seconds,
        greatest(0,extract(epoch from m.received_at-e.due_at))::float lateness,
        t.event trigger,t.received_at triggered_at,t.content->>'occurred_at' trigger_occurred_at,
        m.received_at evidence_at,m.content->>'occurred_at' evidence_occurred_at,r.name rule_name
        FROM expectations e JOIN events t ON e.project=t.project AND e.trigger_id=t.event_id
        LEFT JOIN events m ON e.project=m.project AND e.evidence_id=m.event_id
        LEFT JOIN revisions r ON e.project=r.project AND e.rule_id=r.rule_id AND e.revision=r.revision
        LEFT JOIN incidents i ON e.project=i.project AND e.id=i.expectation_id
        WHERE e.project=%s AND {condition}=%s""",
            p,
            id,
        )
    )
    if not row["evidence_id"]:
        row["lateness"] = None
    iid = row["incident_id"]
    row["history"] = tx.all(
        "SELECT at,action,actor,reason FROM history WHERE project=%s AND incident_id=%s ORDER BY id",
        p,
        iid,
    )
    row["deliveries"] = tx.all(
        """SELECT j.id,j.kind,j.destination,j.sequence,j.state,j.last_error,
        a.started_at,a.finished_at,a.result,a.number FROM jobs j LEFT JOIN attempts a ON
        j.project=a.project AND j.id=a.delivery_id WHERE j.project=%s AND j.incident_id=%s
        ORDER BY j.sequence,j.destination,a.number""",
        p,
        iid,
    )
    row["monitoring"] = status(tx, p, destinations)
    if incident:
        row["expectation_id"] = row["id"]
        row["id"] = iid
        row["evidence_state"] = row["state"]
        row["state"] = row["incident_state"]
    return row
