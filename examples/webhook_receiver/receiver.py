"""Loopback/demo network only. SQLite is local to the sample receiver."""

import hmac
import json
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def accept(db, keys, headers, body):
    ts = headers["AfterCheck-Timestamp"]
    id = headers["AfterCheck-Delivery"]
    if not ts or not id or abs(time.time() - int(ts)) > 300:
        return False
    signed = f"{ts}.{id}.".encode() + body
    if not any(
        hmac.compare_digest(
            "v1=" + hmac.digest(k.encode(), signed, "sha256").hex(),
            headers["AfterCheck-Signature"] or "",
        )
        for k in keys
        if k
    ):
        return False
    data = json.loads(body)
    if data["id"] != id:
        return False
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("""CREATE TABLE IF NOT EXISTS received
            (id TEXT PRIMARY KEY,project TEXT,incident INTEGER,seq INTEGER,body TEXT)""")
        c.execute(
            """INSERT OR IGNORE INTO received SELECT ?,?,?,?,? WHERE NOT EXISTS
            (SELECT 1 FROM received WHERE project=? AND incident=? AND seq>=?)""",
            (
                id,
                data["project"],
                data["incident_id"],
                data["sequence"],
                body.decode(),
                data["project"],
                data["incident_id"],
                data["sequence"],
            ),
        )
    return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if self.path != "/hook" or not 0 < n <= 16384:
                raise ValueError()
            self.connection.settimeout(5)
            keys = [Path(p).read_text().strip() for p in os.environ["RECEIVER_KEYS"].split(",")]
            ok = accept(self.server.db, keys, self.headers, self.rfile.read(n))
            self.send_response(204 if ok else 401)
        except (ValueError, KeyError, TypeError, TimeoutError):
            self.send_response(400)
        self.end_headers()

    def do_GET(self):
        if self.path != "/received":
            self.send_error(404)
            return
        with closing(sqlite3.connect(self.server.db)) as c:
            try:
                rows = [
                    json.loads(row[0])
                    for row in c.execute("SELECT body FROM received ORDER BY rowid DESC LIMIT 1000")
                ]
            except sqlite3.OperationalError:
                rows = []
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(rows).encode())


if __name__ == "__main__":
    server = ThreadingHTTPServer(
        (os.getenv("BIND", "127.0.0.1"), int(os.getenv("PORT", "18081"))), Handler
    )
    server.db = os.getenv("CAPTURE_DB", "capture.sqlite")

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with server:
        server.serve_forever()
