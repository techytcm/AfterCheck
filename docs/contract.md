# v1 API and notification contract

Trusted servers send JSON with `Authorization: Bearer <project-key>` over HTTPS. Project selection comes from the verified key. The API rejects cross-origin browser requests and duplicate authorization headers. No keys in paths, query strings, cookies or request bodies. The CLI administers projects outside the API. Local mode exposes a read-only [schema browser](http://127.0.0.1:8000/docs) and `/openapi.json`. Production removes both.

## Routes

| Method and path | Scope | Behavior |
| --- | --- | --- |
| POST /v1/events | ingest | Append an observation. A producer event allowlist can narrow this further |
| GET /v1/events/{event_id} | read | Original event and all current check links |
| GET /v1/observation | read | Lookup by exact reference and event query parameters with current coverage |
| POST /v1/rules | rules | Install the [rule format](../examples/rule.json) |
| GET /v1/rules, /v1/rules/{id} | read | Current immutable revision |
| PATCH /v1/rules/{id} | rules | Send current revision and changed fields, e.g. `{"revision":1,"enabled":false}` |
| GET /v1/expectations, /v1/expectations/{id} | read | Evidence state or timeline |
| GET /v1/incidents, /v1/incidents/{id} | read | Operational state and evidence timeline |
| POST /v1/incidents/{id}/acknowledge | operate | No body required |
| POST /v1/incidents/{id}/resolve | operate | Supply a nonempty reason, e.g. `{"reason":"Manually reviewed"}` |
| GET /v1/deliveries | read | Job state, attempts, destination name, last safe failure |
| POST /v1/deliveries/{id}/retry | operate | Failed jobs only. Supply an audit reason |
| GET /v1/status | read | Project, coverage, activity, freshness, worker, lag and alerting |
| GET /metrics | metrics | Protected Prometheus text. Restrict this scope to trusted operators |
| GET /health/live, /health/ready | none | Process health and database/schema readiness |

Collections return `items` and `next_cursor`. Supply that token as `cursor`, preserving the same filters. Ascending ID order, default 50, `limit` 1–100. Paging is a sequence of snapshots. Requery for newly created rows after a scan. Expectations, incidents and deliveries support `reference`, `state`, `rule_id`, and timezone-aware `since` inclusive and `until` exclusive on the check deadline. Incident state is open, acknowledged or resolved. Evidence state is pending, satisfied, overdue or recovered. Rule pairs are immutable. Rename, enable, disable or adjust the timeout through a revision. New terms affect future triggers only.

## Observations

```json
{"event_id":"payment-1042-line-1-paid","event":"payment.success","reference":"order-1042-line-1","metadata":{"course_id":"python-101"}}
```

Example response after the transaction commits

```json
{"event_id":"payment-1042-line-1-paid","reference":"order-1042-line-1","received_at":"2026-04-15T12:00:00Z","expectation_ids":[42],"replayed":false}
```

A new event returns 201. An identical retry returns 200 and `replayed: true` with the original links even if rules changed. An earlier unmatched outcome may initially have no links. The detailed GET includes later matches. Project plus reference plus event name identifies at most one observation. Project plus event ID identifies one immutable request. Never reuse a reference for another occurrence.

- Names match `^[a-z][a-z0-9_.-]{0,63}$`. IDs and references match `^[A-Za-z0-9_-][A-Za-z0-9_.~-]{0,127}$`. Matching is exact and case sensitive.
- The default body bound is 32768 bytes. Metadata allows up to 24 flat scalar fields, keys up to 64 characters and values up to 256 characters in string form. Send opaque values only. Avoid private or regulated data. Unknown fields and self-expectations are rejected.
- Omitted metadata becomes an empty object. Omitted producer timestamp and inline fields become null. Timezone-aware `occurred_at` is normalized to UTC at microsecond precision. Object order does not matter. PostgreSQL JSONB compares normalized values. Never use producer time to infer live deadlines.
- A key with both ingest and inline permissions may add `"expect":"shipment.created","timeout_seconds":300`. Supply both or neither. Seconds are integers from 1 through 31536000. Other enabled outcomes also apply. An identical configured pair creates a single check.

## Errors and compatibility

The API uses [problem details](https://www.rfc-editor.org/rfc/rfc9457) with `application/problem+json`, `status`, `title`, stable `code`, safe `detail` and `request_id`. Example codes include `event_id_conflict`, `observation_exists`, `inline_conflict`, `revision_conflict` and `storage_unavailable`.

| Status | Action |
| --- | --- |
| 401, 403 | Check credential, revocation, scopes, origin and TLS |
| 404 | Resource unavailable within this project |
| 409 | Inspect original data or current revision. Never change IDs to force acceptance |
| 413, 422 | Reduce body size or correct the input before resubmitting |
| 429 | Proxy throttle. Respect Retry-After |
| 503, network timeout, other 5xx | Durability may be unknown. Retry the same ID and body with bounded backoff |

Within v1 clients should ignore unknown response fields. Breaking contract changes require a new major route prefix. Database compatibility is tied to the migration head of the server image. Upgrade API and workers together.

## Receivers

The worker POSTs a UTF-8 JSON object containing project, delivery `id` (UUID), `incident_id`, integer `sequence`, `kind`, reference, trigger ID, expected event and decision timestamps. Kinds are `opened`, `late_arrival`, `resolved` and `recovered`. No metadata, credential, operator name or manual reason is sent.

1. Use the raw body before parsing. Check `AfterCheck-Timestamp` as decimal Unix seconds within 300 seconds of local time. Read `AfterCheck-Delivery` as the UUID string.
2. Compute HMAC-SHA256 with the UTF-8 signing secret over the ASCII timestamp, a period, ASCII delivery UUID, another period, then the exact body bytes. Compare `v1=` plus lowercase hexadecimal digest with `AfterCheck-Signature` using constant-time comparison. Verify the body ID matches the header. A new attempt is signed with current time and the same logical ID.
3. In one transaction deduplicate the delivery ID and ignore sequences at or below the highest applied for this project and incident. Return 2xx after durable acceptance, including duplicates. A resolved message can be the first observed message. Never reopen from a stale alert. See the [local capture implementation](../examples/webhook_receiver/receiver.py).
4. To rotate, install the new and old verification keys on the receiver, replace the worker secret file, restart workers if required by the mount mechanism and retire the old key after in-flight requests and tolerance have elapsed.

Requests have five-second I/O timeouts, verified TLS and no redirects. Network errors, 408, 429 and server errors can retry with exponential jitter, honoring integer Retry-After hints. Six failed attempts end a retry cycle. Other HTTP failures are terminal. Operator retry preserves the logical ID. Lease expiry can lead to additional attempts after crashes. Webhook acceptance and SMTP server acceptance do not prove a person saw an alert. SMTP readers should check current incident state for delayed mail.
