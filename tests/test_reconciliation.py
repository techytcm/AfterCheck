import json
from pathlib import Path

from aftercheck_server import cli, reconcile


def run(tmp_path, *extra):
    output = tmp_path / "results"
    args = cli.parser().parse_args(
        [
            "reconcile",
            "courses",
            "--payments",
            "examples/reconciliation/payments.csv",
            "--enrollments",
            "examples/reconciliation/enrollments.csv",
            "--as-of",
            "2026-04-15T12:00:00Z",
            "--timeout",
            "5m",
            "--output",
            str(output),
            *extra,
        ]
    )
    result = cli.run(args)
    return result, json.loads(output.read_text())


def test_examples(tmp_path):
    code, data = run(tmp_path)
    assert code == 1
    assert [row["result"] for row in data["findings"]] == ["matched", "missing", "within_window"]
    for args in [
        ("--incomplete",),
        ("--enrollments-through", "2026-04-15T11:00:00Z"),
        ("--payments", "absent.csv"),
        ("--compare-live",),
    ]:
        code, data = run(tmp_path, *args)
        assert code == 2 and data["summary"]["coverage"] == "inconclusive"


def test_categories(tmp_path):
    def rows(name, extra):
        p = tmp_path / name
        p.write_text((Path("examples/reconciliation") / name).read_text() + extra)
        return str(p)

    p = rows(
        "payments.csv",
        """pay-704,r4,s,c,2026-04-15T11:00:00Z,paid
pay-704,r4,s,c,2026-04-15T11:00:00Z,paid
pay-705,r5,s,c,2026-04-15T11:00:00Z,paid
pay-706,r6,s,c,2026-04-15T11:00:00Z,refunded
pay-707,r7,s,c,2026-04-15T11:00:00Z,cancelled
pay-708,r8,s,c,2026-04-15T11:00:00Z,paid
pay-709,r8,s,c,2026-04-15T11:00:00Z,paid
""",
    )
    e = rows(
        "enrollments.csv",
        """r4,s,c,2026-04-15T11:05:01Z
r5,other,c,2026-04-15T11:05:00Z
other,s,c,2026-04-15T11:01:00Z
""",
    )
    code, data = run(tmp_path, "--payments", p, "--enrollments", e)
    assert code == 1
    assert all(
        data["summary"]["counts"][c] == 1
        for c in (
            "late",
            "identity_conflict",
            "refunded",
            "cancelled",
            "ambiguous",
            "duplicate",
            "unexplained_enrollment",
        )
    )
    Path(e).write_text("broken")
    assert run(tmp_path, "--enrollments", e)[0] == 2


def test_compare(client):
    p = {"at": 4000000000, "event_id": "payment", "ref": "order"}
    assert reconcile.compare((client, 4000000001, "first"), p) == "unknown"
    assert reconcile.compare((client, 99, "first"), p) == "trigger_absent"
    assert (
        client.post(
            "/v1/events",
            json={"event_id": "payment", "event": "payment.success", "reference": "order"},
        ).status_code
        == 201
    )
    assert reconcile.compare((client, 99, "first"), p) == "recorded"
    assert reconcile.compare((client, 99, "first"), p | {"ref": "other"}) == "unknown"
    assert reconcile.compare((client, 99, "first"), p | {"event_id": "wrong"}) == "unknown"
    client.headers.pop("Authorization")
    assert reconcile.compare((client, 99, "first"), p) == "unknown"
