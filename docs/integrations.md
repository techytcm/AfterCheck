# Backend integrations

Use a fresh project per environment and the [saved rule](../examples/rule.json). Use persisted IDs from committed records. The payment and enrollment services can submit independently and in either order. The server does not generate producer IDs or retry business actions.

## Standalone SDK

Install the [locally built wheel](../README.md#connect-a-backend). The SDK provides pooled `AfterCheck` and `AsyncAfterCheck` context managers, `close()` and `aclose()`. Configure `base_url`, `api_key`, `timeout` (default 5 seconds per I/O operation), and `retries` (default 2, range 0–5). Use `retries=0` to let your own outbox control scheduling. Only loopback development may use plaintext HTTP. Clients ignore environment proxies, verify TLS and refuse redirects.

Send a positive integer number of seconds or an integer immediately followed by lowercase `s`, `m`, `h` or `d`. No whitespace, leading zero, decimal, compound duration or sign. The maximum is 365 days. Inline example for a trusted server with an inline-enabled key

```python
import os
from aftercheck import AfterCheck, AfterCheckError

with AfterCheck(os.environ["AFTERCHECK_URL"], os.environ["AFTERCHECK_INLINE_KEY"]) as client:
    try:
        receipt = client.track(
            event="order.paid",
            reference="order-2873",
            event_id="order-2873-paid",
            expect="shipment.created",
            timeout="5m",
        )
    except AfterCheckError as exc:
        print(exc.status, exc.code)
```

This sends 300 seconds. `Conflict` and `Unavailable` derive from `AfterCheckError`. On 408, 429, server errors and transport failures the client retries the same serialized request with jitter. A Retry-After beyond 30 seconds is handed back as `Unavailable.retry_after` for later scheduling. Do not log request objects or exception locals. Fetch production keys from a runtime secret manager or use `Path("/run/secrets/producer").read_text().strip()` from a protected read-only mount. Never expose them in frontend variables, app downloads, browser credentials or public build configuration.

## Runnable equivalents

For synthetic backend-only practice set `AFTERCHECK_URL` to the local service origin, `AFTERCHECK_API_KEY` to a disposable ingestion credential allowed to emit both demo events, and `AFTERCHECK_INLINE_KEY` to a separate credential with ingest and inline scopes. In production split credentials by event as shown in the README. The following examples intentionally reuse the same IDs and payloads, so subsequent calls should replay.

```sh
python examples/sync.py
python examples/async_example.py
sh examples/send.sh
node examples/send.mjs
```

**Node.js server only** applies to the JavaScript example. Use Node 22 or later. Never bundle this module for the frontend.

## Persistent course sender

From the README integration with distinct payment and enrollment key files, use a new example database and set an application-only test session for the synthetic student. This loopback exercise uses SQLite on the producer side. Run the server in a second shell with the same working directory, database and session.

```sh
export COURSE_SESSION="$(python -c 'import secrets; print(secrets.token_hex(24))')"
export COURSE_DB="$PWD/.secrets/course.sqlite"
python examples/course_platform/app.py pay
AFTERCHECK_URL=http://127.0.0.1:1 python examples/course_platform/app.py send
python examples/course_platform/app.py send
python examples/course_platform/app.py serve
```

The first sender exits 1 with the purchase committed and the outbox pending. The next invocation drains it. In a shell with the same session and file variables simulate the authenticated browser and restart the sender.

```sh
curl -fsS -X POST -H 'X-Course-Action: enroll' --cookie "session=$COURSE_SESSION" http://127.0.0.1:8090/enroll
python examples/course_platform/app.py send
python examples/course_platform/app.py send
```

The form sends only the application action. The example authenticates a synthetic session, verifies a paid purchase for that student and derives the enrollment reference from the database. It ignores supplied event data. A payment success page has no power to emit an event. Use your application's actual session, CSRF protection and access policy in production. Each business change and its outbound record commit in a single local transaction. A separate sender emits only committed records. If the sender crashes after the HTTP commit and before marking its row sent, the same event ID is reused. A direct SDK call alone cannot close the gap between the business commit and process exit. Use a supervised sender and backoff for persistent failures.
