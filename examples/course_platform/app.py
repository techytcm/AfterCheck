"""Synthetic single-student checkout and asynchronous outbox sender."""

import argparse
import os
import secrets
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aftercheck import AfterCheck, AfterCheckError


def connect():
    db = sqlite3.connect(os.getenv("COURSE_DB", "courses.sqlite"))
    db.executescript("""
        CREATE TABLE IF NOT EXISTS purchase(line TEXT PRIMARY KEY,student TEXT,enrolled INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS outbox(event_id TEXT PRIMARY KEY,event TEXT,reference TEXT,sent INTEGER DEFAULT 0);
    """)
    db.row_factory = sqlite3.Row
    return db


def payment():
    # Called only by the trusted payment processor after validating the synthetic sale.
    with closing(connect()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO purchase(line,student) VALUES('course-line-9','student-demo')"
        )
        db.execute(
            "INSERT OR IGNORE INTO outbox VALUES('sale-9','payment.success','course-line-9',0)"
        )


def enroll(student):
    with closing(connect()) as db, db:
        row = db.execute("SELECT line FROM purchase WHERE student=?", (student,)).fetchone()
        if not row:
            return False
        db.execute("UPDATE purchase SET enrolled=1 WHERE line=?", (row["line"],))
        db.execute(
            "INSERT OR IGNORE INTO outbox VALUES('access-9','course.enrolled',?,0)", (row["line"],)
        )
    return True


def drain():
    with closing(connect()) as db:
        for row in db.execute(
            "SELECT event_id,event,reference FROM outbox WHERE sent=0 ORDER BY rowid"
        ).fetchall():
            name = (
                "PAYMENT_KEY_FILE" if row["event"] == "payment.success" else "ENROLLMENT_KEY_FILE"
            )
            key = Path(os.environ[name]).read_text().strip()
            try:
                with AfterCheck(os.environ["AFTERCHECK_URL"], key, retries=0, timeout=2) as client:
                    receipt = client.track(**dict(row))
            except AfterCheckError:
                print("Pending. Run send again after restoring service.")
                return 1
            with db:
                db.execute("UPDATE outbox SET sent=1 WHERE event_id=?", (receipt["event_id"],))
            print(receipt["event_id"], receipt["expectation_ids"])
    return 0


class Browser(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(
            b"<button onclick=\"fetch('/enroll',{method:'POST',headers:{'X-Course-Action':'enroll'}}).then(r=>r.text()).then(t=>document.body.textContent=t)\">Enroll</button>"
        )

    def do_POST(self):
        password = os.environ["COURSE_SESSION"]
        if (
            self.path != "/enroll"
            or self.headers.get("X-Course-Action") != "enroll"
            or not password
            or not secrets.compare_digest(self.headers.get("Cookie", ""), "session=" + password)
        ):
            self.send_error(403)
            return
        ok = enroll("student-demo")
        self.send_response(200 if ok else 403)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Enrolled" if ok else b"Payment required")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["pay", "serve", "send"])
    action = parser.parse_args().action
    if action == "pay":
        payment()
    elif action == "serve":
        HTTPServer(("127.0.0.1", 8090), Browser).serve_forever()
    else:
        raise SystemExit(drain())
