"""Synchronous route functions run in FastAPI's thread pool."""

import html
import json
import os
import time
from collections import Counter
from contextlib import asynccontextmanager
from threading import Lock
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from . import auth, domain, notifications, queries
from .models import Event, Identifier, Name, Reason, Receipt, Revision, Rule
from .storage import HEAD, Problem, engine, mode, required, transaction

counts: Counter[str] = Counter()
mutex = Lock()


@asynccontextmanager
async def lifespan(app):
    engine()
    if mode() == "production" and (
        not os.getenv("TRUSTED_PROXY") or "*" in os.environ["TRUSTED_PROXY"]
    ):
        raise ValueError("Production requires a trusted TLS proxy")
    if not targets:
        print(json.dumps({"warning": "Alerting disabled"}), flush=True)
    yield
    engine().dispose()


app = FastAPI(
    title="AfterCheck",
    version="0.1.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None if mode() == "production" else "/openapi.json",
    lifespan=lifespan,
    responses={
        s: {
            "description": "Problem details",
            "content": {
                "application/problem+json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            k: {"type": "integer" if k == "status" else "string"}
                            for k in ["status", "title", "code", "detail", "request_id"]
                        },
                    }
                }
            },
        }
        for s in (401, 403, 404, 409, 413, 422, 429, 503)
    },
)
targets = notifications.destinations()
Number = Annotated[int, Path(ge=1, lt=2**63)]
Filters = Annotated[queries.Filter, Query()]


def error(request, status, code, detail):
    headers = {}
    if status in (429, 503):
        headers["Retry-After"] = "2"
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        {
            "title": code.replace("_", " "),
            "code": code,
            "status": status,
            "detail": detail,
            "request_id": request.state.id,
        },
        status,
        headers,
        media_type="application/problem+json",
    )


@app.exception_handler(Problem)
async def problem(request, exc):
    if exc.status == 409:
        with mutex:
            counts["conflicts"] += 1
    return error(request, exc.status, exc.code, exc.detail)


@app.exception_handler(RequestValidationError)
async def validation(request, exc):
    return error(
        request, 422, "invalid_request", "Check fields, identifiers, durations and timestamps"
    )


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return error(request, exc.status_code, "http_error", "Request rejected")


@app.middleware("http")
async def boundary(request: Request, call_next):
    request.state.id = str(uuid4())
    start = time.monotonic()
    try:
        if (
            mode() == "production"
            and request.url.scheme != "https"
            and not request.url.path.startswith("/health/")
        ):
            raise Problem(403, "tls_required", "TLS required")
        if request.headers.get("origin") and request.url.path.startswith("/v1/"):
            raise Problem(403, "browser_forbidden", "Use a server-side integration")
        if len(request.headers.getlist("authorization")) > 1:
            raise Problem(401, "unauthorized", "Send one bearer credential")
        size = 0
        limit = int(os.getenv("BODY_LIMIT", "32768"))
        chunks = []
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise Problem(413, "too_large", "Request exceeds size limit")
            chunks.append(chunk)
        request._body = b"".join(chunks)
        result = await call_next(request)
    except Problem as exc:
        result = await problem(request, exc)
    except (psycopg.Error, SQLAlchemyError):
        result = error(request, 503, "storage_unavailable", "Retry with the original event ID")
    except (ValueError, RecursionError, OverflowError):
        result = error(request, 422, "invalid_request", "Invalid input")
    except Exception as exc:
        print(json.dumps({"request_id": request.state.id, "error": type(exc).__name__}), flush=True)
        result = error(request, 500, "internal_error", "Request failed")
    result.headers["X-Request-ID"] = request.state.id
    result.headers["Cache-Control"] = "no-store"
    result.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    print(
        json.dumps(
            {
                "request_id": request.state.id,
                "status": result.status_code,
                "ms": round((time.monotonic() - start) * 1000, 2),
            }
        ),
        flush=True,
    )
    return result


def execute(req, permission, fn, event=None):
    def work(tx):
        if req.method == "GET":
            tx.query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        p, actor = auth.authorize(tx, req.headers.get("authorization", ""), permission, event)
        return fn(tx, p, actor)

    return transaction(work)


if mode() != "production":

    @app.get("/docs", include_in_schema=False, response_class=HTMLResponse)
    def docs():
        spec = app.openapi()
        routes = "".join(
            f"<li>{method.upper()} {path}</li>"
            for path, methods in spec["paths"].items()
            for method in methods
        )
        schemas = "".join(
            f"<details><summary>{name}</summary><pre>{html.escape(json.dumps(schema, indent=2))}</pre></details>"
            for name, schema in spec["components"]["schemas"].items()
        )
        return f"<!doctype html><title>AfterCheck API</title><h1>AfterCheck v1</h1>Read-only reference. Use a backend client. <a href='/openapi.json'>OpenAPI JSON</a><ul>{routes}</ul>{schemas}"


@app.get("/health/live")
def live():
    return {"live": True}


@app.get("/health/ready")
def ready():
    if not transaction(
        lambda tx: tx.one("SELECT 1 FROM alembic_version WHERE version_num=%s", HEAD)
    ):
        raise Problem(503, "schema_mismatch", "Migrations required")
    return {"ready": True}


@app.post(
    "/v1/events", response_model=Receipt, status_code=201, responses={200: {"model": Receipt}}
)
def post_event(request: Request, response: Response, event: Event):
    result = execute(
        request, "ingest", lambda tx, p, a: domain.ingest(tx, p, event, targets), event
    )
    response.status_code = 200 if result["replayed"] else 201
    with mutex:
        counts["replays" if result["replayed"] else "ingested"] += 1
    return result


@app.get("/v1/events/{event_id}")
def get_event(request: Request, event_id: Identifier):
    return execute(request, "read", lambda tx, p, a: queries.event_detail(tx, p, event_id))


@app.get("/v1/observation")
def observation(request: Request, reference: Identifier, event: Name):
    """Confirm identity and coverage together in a single read snapshot."""

    def lookup(tx, p, actor):
        row = tx.one(
            "SELECT event_id FROM events WHERE project=%s AND reference=%s AND event=%s",
            p,
            reference,
            event,
        )
        coverage = tx.one("SELECT coverage_from FROM projects WHERE project=%s", p)
        return {"project": p, "event_id": row and row["event_id"], **coverage}

    return execute(request, "read", lookup)


@app.post("/v1/rules", status_code=201)
def create_rule(request: Request, rule: Rule):
    return execute(request, "rules", lambda tx, p, a: domain.create_rule(tx, p, a, rule))


@app.get("/v1/rules/{id}")
def get_rule(request: Request, id: Number):
    return execute(
        request,
        "read",
        lambda tx, p, a: required(
            tx.one("SELECT * FROM current_rules WHERE project=%s AND id=%s", p, id)
        ),
    )


@app.patch("/v1/rules/{id}")
def revise(request: Request, id: Number, patch: Revision):
    return execute(request, "rules", lambda tx, p, a: domain.revise(tx, p, a, id, patch))


def collection(name):
    @app.get("/v1/" + name, name="list_" + name)
    def index(request: Request, filters: Filters):
        return execute(request, "read", lambda tx, p, a: queries.listing(tx, p, name, filters))


for name in ("rules", "expectations", "incidents", "deliveries"):
    collection(name)


@app.get("/v1/expectations/{id}")
def check(request: Request, id: Number):
    return execute(request, "read", lambda tx, p, a: queries.timeline(tx, p, id, targets))


@app.get("/v1/incidents/{id}")
def incident(request: Request, id: Number):
    return execute(request, "read", lambda tx, p, a: queries.timeline(tx, p, id, targets, True))


@app.post("/v1/incidents/{id}/acknowledge")
def acknowledge(request: Request, id: Number):
    return execute(request, "operate", lambda tx, p, a: domain.action(tx, p, a, id, None, targets))


@app.post("/v1/incidents/{id}/resolve")
def resolve(request: Request, id: Number, body: Reason):
    return execute(
        request, "operate", lambda tx, p, a: domain.action(tx, p, a, id, body.reason, targets)
    )


@app.post("/v1/deliveries/{id}/retry")
def retry(request: Request, id: UUID, body: Reason):
    return execute(
        request, "operate", lambda tx, p, a: notifications.retry_failed(tx, p, a, id, body.reason)
    )


@app.get("/v1/status")
def status(request: Request):
    return execute(request, "read", lambda tx, p, a: queries.status(tx, p, targets))


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request):
    def snapshot(tx, p, a):
        data = queries.status(tx, p, targets)
        values = tx.one(
            """SELECT count(*) FILTER(WHERE state='pending') pending,
            count(*) FILTER(WHERE state='overdue') overdue FROM expectations WHERE project=%s""",
            p,
        )
        values.update(
            tx.one(
                """SELECT coalesce(sum(greatest(attempts-1,0)),0) retries,
            count(*) FILTER(WHERE state='failed') failed FROM jobs WHERE project=%s""",
                p,
            )
        )
        values["detection_lag_seconds"] = tx.one(
            """SELECT coalesce(max(extract(epoch from i.detected_at-e.due_at)),0) lag
            FROM incidents i JOIN expectations e ON e.project=i.project AND i.expectation_id=e.id
            WHERE i.project=%s""",
            p,
        )["lag"]
        values["oldest_due_seconds"] = data["lag_seconds"]
        values["worker_age_seconds"] = data["worker_age_seconds"] if data["worker_seen"] else "NaN"
        with mutex:
            values.update({k + "_total": counts[k] for k in ("ingested", "replays", "conflicts")})
        return "".join(f"aftercheck_{k} {v}\n" for k, v in values.items())

    return execute(request, "metrics", snapshot)
