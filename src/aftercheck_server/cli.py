import argparse
import json
import os
import sys
from pathlib import Path

from . import auth, domain, maintenance, notifications, queries, reconcile, storage
from .models import Revision, Rule


def parser():
    root = argparse.ArgumentParser(prog="aftercheck")
    commands = root.add_subparsers(dest="command", required=True)
    api = commands.add_parser("api")
    api.add_argument(
        "--migrate",
        action="store_true",
        help="Apply migrations before serving on a single instance",
    )
    for name in ("migrate", "worker", "worker-health"):
        commands.add_parser(name)
    for name in (
        "project",
        "issue",
        "keys",
        "rotate",
        "revoke",
        "rule",
        "revise",
        "timeline",
        "incidents",
        "cleanup",
        "status",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("project")
        sub.add_argument(
            "--actor",
            default=os.getenv("AFTERCHECK_ACTOR") or os.getenv("USER") or f"uid-{os.getuid()}",
        )
        if name == "project":
            sub.add_argument("--freshness-seconds", type=int)
        if name in ("rotate", "revoke"):
            sub.add_argument("prefix")
        if name in ("rotate", "issue"):
            sub.add_argument("--out", type=Path, required=True)
        if name == "issue":
            sub.add_argument("--scopes", default="ingest")
            sub.add_argument("--events", default="")
        if name in ("rule", "revise"):
            sub.add_argument("file", type=Path)
        if name in ("revise", "timeline"):
            sub.add_argument("id", type=int)
        if name == "cleanup":
            sub.add_argument("--days", type=int, default=90)
            sub.add_argument("--apply", action="store_true")
    courses = (
        commands.add_parser("reconcile")
        .add_subparsers(required=True, dest="kind")
        .add_parser("courses")
    )
    for flag in ("payments", "enrollments", "as-of", "timeout", "output"):
        courses.add_argument("--" + flag, required=True)
    for flag in ("payments-through", "enrollments-through", "confirm-project"):
        courses.add_argument("--" + flag)
    for flag in ("compare-live", "incomplete"):
        courses.add_argument("--" + flag, action="store_true")
    return root


def admin(tx, args):
    cmd = args.command
    if cmd == "worker-health":
        return tx.all(
            "SELECT id,seen_at,clock_timestamp()-seen_at age FROM workers ORDER BY seen_at DESC LIMIT 20"
        )
    p, actor = args.project, args.actor
    if cmd == "project":
        return auth.project(tx, p, actor, args.freshness_seconds)
    if cmd == "keys":
        return tx.all(
            "SELECT prefix,scopes,events,issued_at,revoked_at FROM api_keys WHERE project=%s ORDER BY issued_at",
            p,
        )
    if cmd in ("issue", "rotate"):
        if cmd == "rotate":
            key = storage.required(
                tx.one(
                    "SELECT scopes,events FROM api_keys WHERE project=%s AND prefix=%s AND revoked_at IS NULL FOR UPDATE",
                    p,
                    args.prefix,
                )
            )
            scopes, events = key["scopes"], key["events"]
            tx.audit(p, actor, "rotate", args.prefix)
        else:
            scopes = args.scopes.split(",")
            events = args.events.split(",") if args.events else []
        token = auth.issue(tx, p, actor, scopes, events)
        with os.fdopen(os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(token + "\n")
        return {"issued": token.split(".")[0], "old_key_active": cmd == "rotate"}
    if cmd == "revoke":
        auth.revoke(tx, p, actor, args.prefix)
        return {"revoked": args.prefix}
    if cmd == "rule":
        return domain.create_rule(tx, p, actor, Rule.model_validate_json(args.file.read_bytes()))
    if cmd == "revise":
        return domain.revise(
            tx, p, actor, args.id, Revision.model_validate_json(args.file.read_bytes())
        )
    if cmd == "cleanup":
        return maintenance.cleanup(tx, p, actor, args.days, args.apply)
    if cmd == "status":
        return queries.status(tx, p, notifications.destinations())
    if cmd == "incidents":
        return queries.listing(tx, p, "incidents", queries.Filter())
    return queries.timeline(tx, p, args.id, notifications.destinations(), True)


def run(args):
    if args.command == "migrate":
        storage.migrate()
    elif args.command == "api":
        import uvicorn

        storage.engine()
        trusted = storage.trusted_proxy()
        render_web = os.getenv("RENDER") == "true" and os.getenv("RENDER_SERVICE_TYPE") == "web"
        if args.migrate:
            storage.migrate()
        uvicorn.run(
            "aftercheck_server.api:app",
            host=os.getenv("BIND", "0.0.0.0" if render_web else "127.0.0.1"),
            port=int(os.getenv("PORT", "10000" if render_web else "8000")),
            proxy_headers=bool(trusted),
            forwarded_allow_ips=trusted,
            access_log=False,
            timeout_graceful_shutdown=20,
        )
    elif args.command == "worker":
        from .worker import run as worker

        worker()
    elif args.command == "reconcile":
        return reconcile.run(args)
    else:
        result = storage.transaction(admin, args)
        if args.command == "timeline":
            print(f"Incident #{args.id} · {result['reference']} · {result['state']}")
            print(f"{result['triggered_at']}  {result['trigger']} ({result['trigger_id']})")
            print(
                f"{result['due_at']}  {result['expect']} due · rule {result['rule_id']} revision {result['revision']}"
            )
            for row in result["history"]:
                print(row["at"], row["action"], row["actor"], row["reason"] or "")
            print(
                "Evidence",
                result["evidence_id"],
                result["evidence_at"],
                "delay (s)",
                result["detection_delay_seconds"],
                "lateness (s)",
                result["lateness"],
            )
            for job in result["deliveries"]:
                print(
                    job["started_at"],
                    job["kind"],
                    job["destination"],
                    job["state"],
                    job["result"] or "unconfirmed",
                )
            print("Monitoring", json.dumps(result["monitoring"], default=str))
        else:
            print(json.dumps(result, default=str, indent=2))
    return 0


def main():
    try:
        raise SystemExit(run(parser().parse_args()))
    except storage.Problem as exc:
        print(exc.code, exc.detail, file=sys.stderr)
    except storage.ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
    except Exception as exc:
        print(
            type(exc).__name__,
            "Operation failed. Check input, configuration and database readiness.",
            file=sys.stderr,
        )
    raise SystemExit(2)
