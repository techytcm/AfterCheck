import json
import signal
import time
from threading import Event
from uuid import uuid4

from .domain import deadlines
from .notifications import destinations, send_one
from .storage import HEAD, transaction


def heartbeat(tx, id):
    if tx.one("SELECT version_num FROM alembic_version")["version_num"] != HEAD:
        raise RuntimeError("Schema mismatch")
    tx.query(
        """INSERT INTO workers VALUES(%s,clock_timestamp())
        ON CONFLICT(id) DO UPDATE SET seen_at=excluded.seen_at""",
        id,
    )


def run():
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    config = destinations(worker=True)
    id = str(uuid4())
    print(json.dumps({"worker": id, "alerting": bool(config)}), flush=True)
    last = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() - last > 3:
                transaction(heartbeat, id)
                last = time.monotonic()
            count = transaction(deadlines, config)
            if count:
                print(json.dumps({"worker": id, "evaluated": count}), flush=True)
            if not send_one(config) and not count:
                stop.wait(0.25)
        except Exception as exc:
            print(json.dumps({"worker": id, "error": type(exc).__name__}), flush=True)
            stop.wait(1)
