"""Known-answer workload. Run from the checkout against a disposable local cluster."""

import argparse
import json
import multiprocessing
import os
import platform
import random
import resource
import secrets
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from sqlalchemy.engine import make_url

from aftercheck_server import auth, domain, storage
from aftercheck_server.models import Event, Rule
from aftercheck_server.notifications import destinations

PROJECT = "benchmark"
URL = "http://127.0.0.1:18080"


def chunk(args):
    items, token = args
    config = destinations()
    latencies = []
    with httpx.Client(
        base_url=URL, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        for i, missing, early, replay in items:
            ref = f"line-{i}"
            paid = dict(event_id=f"pay-{i}", event="payment.success", reference=ref)
            enrolled = dict(event_id=f"enroll-{i}", event="course.enrolled", reference=ref)
            events = [paid] if missing else [enrolled, paid] if early else [paid, enrolled]
            if replay:
                events.append(paid)
            for j, event in enumerate(events):
                start = time.perf_counter()
                if token:
                    resp = client.post("/v1/events", json=event)
                    assert resp.status_code == (200 if j == 2 else 201), resp.status_code
                    receipt = resp.json()
                else:
                    receipt = storage.transaction(domain.ingest, PROJECT, Event(**event), config)
                latencies.append(1000 * (time.perf_counter() - start))
                assert receipt["replayed"] == (j == 2)
    return latencies


def profile(nums):
    ordered = sorted(nums)
    return {f"p{n}": round(ordered[int((len(nums) - 1) * n / 100)], 3) for n in (50, 95, 99)}


def process(stack, log, *args):
    proc = subprocess.Popen([sys.executable, *args], stdout=log, stderr=log)

    def stop():
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    stack.callback(stop)
    return proc


def wait_for(check, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if check():
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise RuntimeError("Timed out, inspect local benchmark log")


def run(args, stack):
    large = args.profile == "full"
    n, omit, early, replay = (100000, 500, 10000, 1000) if large else (400, 2, 40, 4)
    numbers = list(range(n))
    rng = random.Random(1042)
    rng.shuffle(numbers)
    missing = set(numbers[:omit])
    first = set(numbers[omit : omit + early])
    retries = set(numbers[omit + early : omit + early + replay])
    output = Path("benchmark-results") / (args.profile + "-" + uuid4().hex[:8])
    output.mkdir(parents=True)
    print(output, flush=True)
    manifest = output / "missing.json"
    manifest.write_text(json.dumps(sorted(f"line-{i}" for i in missing)))
    work = [(i, i in missing, i in first, i in retries) for i in range(n)]
    log = stack.enter_context((output / "services.log").open("w"))
    directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    key = directory / "signing"
    key.write_text(secrets.token_hex(32))
    os.environ.update(
        AFTERCHECK_MODE="demo",
        BENCH_SIGNING_FILE=str(key),
        RECEIVER_KEYS=str(key),
        BIND="127.0.0.1",
        PORT="18081",
        CAPTURE_DB=str(directory / "received.sqlite"),
        DESTINATIONS=json.dumps(
            {
                PROJECT: {
                    "sink": {
                        "type": "webhook",
                        "url": "http://127.0.0.1:18081/hook",
                        "secret": "BENCH_SIGNING",
                    }
                }
            }
        ),
    )
    storage.migrate()
    storage.transaction(auth.project, PROJECT, "benchmark")
    token = storage.transaction(auth.issue, PROJECT, "benchmark", ["ingest"], [])
    storage.transaction(
        domain.create_rule,
        PROJECT,
        "benchmark",
        Rule(
            trigger="payment.success",
            expect="course.enrolled",
            name="Known omissions",
            timeout_seconds=10 if large else 2,
        ),
    )
    receiver = process(stack, log, "examples/webhook_receiver/receiver.py")
    worker = process(stack, log, "-c", "from aftercheck_server.worker import run;run()")
    client = stack.enter_context(httpx.Client(trust_env=False))

    def captured():
        return client.get("http://127.0.0.1:18081/received").json()

    wait_for(lambda: captured() == [] and receiver.poll() is None)
    if not large:
        api = process(
            stack,
            log,
            "-m",
            "uvicorn",
            "aftercheck_server.api:app",
            "--port",
            "18080",
            "--no-access-log",
        )
        wait_for(
            lambda: client.get(URL + "/health/ready").status_code == 200 and api.poll() is None
        )
    with ProcessPoolExecutor(
        args.concurrency, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        start = time.perf_counter()
        responses = pool.map(
            chunk, [(work[i : i + 100], "" if large else token) for i in range(0, n, 100)]
        )
        times = [t for group in responses for t in group]
        elapsed = time.perf_counter() - start

    def rows(q):
        return storage.transaction(lambda tx: tx.all(q))

    wait_for(
        lambda: (
            worker.poll() is None
            and not rows("SELECT 1 FROM expectations WHERE state='pending' LIMIT 1")
            and not rows("SELECT 1 FROM jobs WHERE state IN ('leased','ready') LIMIT 1")
        ),
        90,
    )
    incidents = rows("""SELECT e.reference,extract(epoch from i.detected_at-e.due_at)*1000 lag
        FROM incidents i JOIN expectations e ON e.project=i.project AND i.expectation_id=e.id""")
    actual = {r["reference"] for r in incidents}
    expected = set(json.loads(manifest.read_text()))
    jobs = rows("SELECT * FROM jobs")
    sink = captured()
    report = dict(
        python=platform.python_version(),
        system=platform.platform(),
        cpu_count=os.cpu_count(),
        postgres=rows("SHOW server_version")[0]["server_version"],
        seed=1042,
        profile=args.profile,
        transport="domain transactions" if large else "HTTP",
        concurrency=args.concurrency,
        payments=n,
        early=early,
        replays=replay,
        requests=len(times),
        stored=rows("SELECT count(*) n FROM events")[0]["n"],
        seconds=round(elapsed, 3),
        requests_per_second=round(len(times) / elapsed, 2),
        latency_ms=profile(times),
        detection_ms=profile([float(r["lag"]) for r in incidents]) if incidents else {},
        driver_maxrss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        incidents=len(incidents),
        missing=sorted(expected - actual),
        unexpected=sorted(actual - expected),
        duplicate_incidents=len(incidents) - len(actual),
        duplicates=len(jobs)
        - len({(j["incident_id"], j["sequence"], j["destination"]) for j in jobs}),
        notifications=len(jobs),
        received=len(sink),
    )
    (output / "result.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    assert actual == expected == {r["reference"] for r in sink}
    assert report["stored"] == 2 * n - omit and len(times) == 2 * n - omit + replay
    assert len(incidents) == len(jobs) == len(sink) == omit and all(
        j["state"] == "sent" for j in jobs
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", choices=["ci", "full"], default="ci")
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    url = make_url(os.environ["DATABASE_URL"])
    host = url.host or url.query.get("host", "")
    if host not in ("localhost", "127.0.0.1") and not str(host).startswith("/"):
        raise SystemExit("Local database required")
    name = "acbench_" + uuid4().hex
    with psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True
    ) as admin:
        admin.execute("CREATE DATABASE " + name)
        try:
            os.environ["DATABASE_URL"] = url.set(database=name).render_as_string(
                hide_password=False
            )
            os.environ.pop("DATABASE_URL_FILE", None)
            with ExitStack() as stack:
                run(args, stack)
        finally:
            storage.engine().dispose()
            admin.execute("DROP DATABASE " + name + " WITH (FORCE)")
