from .storage import required


def cleanup(tx, p, actor, days, apply):
    if not 90 <= days <= 36500:
        raise ValueError("Retention must be 90–36500 days")
    required(tx.one("SELECT project FROM projects WHERE project=%s", p))
    candidates = tx.all(
        """SELECT reference FROM workflows w WHERE project=%s
        AND last_seen<statement_timestamp()-%s*interval '1 day'
        AND NOT EXISTS (SELECT FROM expectations e WHERE e.project=w.project
            AND e.reference=w.reference AND e.state IN ('pending','overdue'))
        AND NOT EXISTS (SELECT FROM expectations e JOIN incidents i
            ON i.project=e.project AND i.expectation_id=e.id JOIN jobs j
            ON j.project=i.project AND j.incident_id=i.id
            WHERE e.project=w.project AND e.reference=w.reference AND j.state IN ('leased','ready','failed'))
        ORDER BY last_seen LIMIT 500 FOR UPDATE OF w SKIP LOCKED""",
        p,
        days,
    )
    if apply and candidates:
        refs = [row["reference"] for row in candidates]
        tx.query(
            """UPDATE projects SET coverage_from=greatest(coverage_from,
            (SELECT max(received_at)+interval '1 microsecond' FROM events WHERE project=%s AND reference=ANY(%s)))
            WHERE project=%s""",
            p,
            refs,
            p,
        )
        tx.query("DELETE FROM workflows WHERE project=%s AND reference=ANY(%s)", p, refs)
        tx.audit(p, actor, "cleanup", len(refs), f"{days} days")
    return {"eligible": len(candidates), "deleted": len(candidates) if apply else 0}
