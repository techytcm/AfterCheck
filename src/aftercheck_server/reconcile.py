"""Offline export comparison. No live writes or server database required."""

import csv
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .models import ID
from .storage import secret

PAYMENTS = ["event_id", "reference", "student_id", "course_id", "paid_at", "status"]
ENROLLMENTS = ["reference", "student_id", "course_id", "enrolled_at"]


def timestamp(value):
    t = datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError("Missing timezone")
    return t.astimezone(UTC).timestamp()


def duration(value):
    m = re.fullmatch(r"([1-9][0-9]{0,7})([smhd])", value)
    if not m:
        raise ValueError("Invalid duration")
    seconds = int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]
    if seconds > 31536000:
        raise ValueError("Invalid duration")
    return seconds


def stage(db, file, paid, cutoff, counts):
    header = PAYMENTS if paid else ENROLLMENTS
    with open(file, encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != header:
            raise ValueError("Invalid CSV header")
        for fields in reader:
            try:
                row = dict(zip(header, fields, strict=True))
                at = timestamp(row["paid_at" if paid else "enrolled_at"])
                if at > cutoff:
                    continue
                if (
                    not all(fields)
                    or any(len(v) > 256 for v in fields)
                    or not re.fullmatch(ID, row["reference"])
                ):
                    raise ValueError()
                if paid and (
                    not re.fullmatch(ID, row["event_id"])
                    or row["status"] not in {"paid", "refunded", "cancelled"}
                ):
                    raise ValueError()
                result = db.execute(
                    "INSERT OR IGNORE INTO records VALUES(?,?,?,?,?,?,?)",
                    (
                        row["reference"],
                        int(paid),
                        row.get("event_id", ""),
                        row["student_id"],
                        row["course_id"],
                        at,
                        row.get("status", ""),
                    ),
                )
                if not result.rowcount:
                    counts["duplicate"] += 1
            except (ValueError, OverflowError):
                counts["malformed"] += 1


def live_client(stack, args):
    if not args.confirm_project:
        return None
    try:
        url = httpx.URL(os.environ["AFTERCHECK_URL"])
        if (
            url.userinfo
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or url.scheme == "http"
                and url.host in ("127.0.0.1", "localhost", "::1")
            )
        ):
            return None
        client = stack.enter_context(
            httpx.Client(
                base_url=url,
                timeout=4,
                trust_env=False,
                follow_redirects=False,
                headers={"Authorization": "Bearer " + secret("AFTERCHECK_API_KEY")},
            )
        )
        status = client.get("/v1/status").raise_for_status().json()
        if status["project"] != args.confirm_project or timestamp(args.as_of) > timestamp(
            status["server_time"]
        ):
            return None
        return client, timestamp(status["coverage_from"]), args.confirm_project
    except (httpx.HTTPError, ValueError, KeyError, OSError, TypeError):
        return None


def compare(live, payment):
    if not live or payment["at"] < live[1]:
        return "unknown"
    try:
        r = live[0].get("/v1/events/" + payment["event_id"])
        if r.status_code == 404 and r.json().get("code") == "not_found":
            observed = (
                live[0]
                .get(
                    "/v1/observation",
                    params={"reference": payment["ref"], "event": "payment.success"},
                )
                .raise_for_status()
                .json()
            )
            if (
                observed["project"] == live[2]
                and observed["event_id"] is None
                and timestamp(observed["coverage_from"]) <= payment["at"]
            ):
                return "trigger_absent"
            return "unknown"
        data = r.raise_for_status().json()
        if (
            data["event_id"] == payment["event_id"]
            and data["reference"] == payment["ref"]
            and data["event"] == "payment.success"
        ):
            return "recorded"
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return "unknown"


def classify(db, ref, timeout, cutoff, partial):
    rows = db.execute(
        "SELECT * FROM records WHERE ref=? ORDER BY paid DESC LIMIT 3", (ref,)
    ).fetchall()
    paid = [r for r in rows if r["paid"]]
    enrolled = [r for r in rows if not r["paid"]]
    if partial:
        return "inconclusive", None
    if len(paid) > 1 or len(enrolled) > 1:
        return "ambiguous", None
    if not paid:
        return "unexplained_enrollment", None
    p = paid[0]
    if db.execute(
        "SELECT 1 FROM records WHERE event_id=? AND ref<>? LIMIT 1", (p["event_id"], ref)
    ).fetchone():
        return "ambiguous", None
    if p["status"] != "paid":
        return p["status"], None
    due = p["at"] + timeout
    if not enrolled:
        return ("missing" if cutoff > due else "within_window"), p
    e = enrolled[0]
    if p["student"] != e["student"] or p["course"] != e["course"]:
        return "identity_conflict", p
    if e["at"] < p["at"]:
        return "ambiguous", p
    return ("late" if e["at"] > due else "matched"), p


def run(args):
    counts: Counter[str] = Counter()
    live_counts: Counter[str] = Counter()
    output = Path(args.output)
    if output.resolve() in {Path(args.payments).resolve(), Path(args.enrollments).resolve()}:
        raise ValueError("Output must be separate from inputs")
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        db = stack.enter_context(closing(sqlite3.connect(Path(directory) / "stage")))
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE records(ref,paid,event_id,student,course,at,status,
                PRIMARY KEY(ref,paid,event_id,student,course,at,status)) WITHOUT ROWID;
            CREATE INDEX event ON records(event_id);
        """)
        partial = args.incomplete
        try:
            cutoff = timestamp(args.as_of)
            timeout = duration(args.timeout)
            for path, paid, through in [
                (args.payments, True, args.payments_through),
                (args.enrollments, False, args.enrollments_through),
            ]:
                end = min(cutoff, timestamp(through)) if through else cutoff
                partial = partial or end < cutoff
                stage(db, path, paid, end, counts)
        except (OSError, UnicodeError, csv.Error, ValueError, OverflowError):
            counts["invalid_input"] += 1
            partial = True
            timeout = cutoff = 0
        partial = partial or bool(counts["malformed"])
        live = live_client(stack, args) if args.compare_live else None
        with tempfile.NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as out:
            stack.callback(Path(out.name).unlink, missing_ok=True)
            out.write('{"findings":[')
            for index, (ref,) in enumerate(
                db.execute("SELECT DISTINCT ref FROM records ORDER BY ref")
            ):
                result, payment = classify(db, ref, timeout, cutoff, partial)
                counts[result] += 1
                item = {"reference": ref, "result": result}
                if args.compare_live and payment:
                    item["live"] = compare(live, payment)
                    live_counts[item["live"]] += 1
                if index:
                    out.write(",")
                json.dump(item, out)
            unknown = partial or bool(live_counts["unknown"]) or (args.compare_live and not live)
            summary = {
                "coverage": "inconclusive" if unknown else "asserted",
                "as_of": args.as_of,
                "counts": counts,
                "live": live_counts,
            }
            out.write('],"summary":' + json.dumps(summary) + "}\n")
        os.replace(out.name, output)
        print("Coverage", summary["coverage"])
        for key, value in sorted(counts.items()):
            print(key, value)
        for key, value in sorted(live_counts.items()):
            print("live", key, value)
        if unknown:
            return 2
        return int(
            bool(
                live_counts["trigger_absent"]
                or set(counts) - {"matched", "within_window", "refunded", "cancelled"}
            )
        )
