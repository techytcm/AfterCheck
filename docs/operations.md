# Installation and incident operations

## First installation

Start with the [local demo](../README.md). It uses private generated secrets, a loopback API, one worker, a test receiver and PostgreSQL 17. Docker [dependency conditions](https://docs.docker.com/compose/how-tos/startup-order/) gate migration on database health and the other services on migration success. Bootstrap stores read-only files in a mode-0700 directory. Each service sees only the files it needs via read-only mounts. The demo database role owns this synthetic database. Never expose its port or reuse its credentials in production.

For Podman on a host with podman-compose, use `./scripts/bootstrap`, `podman-compose up -d --build`, then `podman-compose exec -T api python scripts/demo.py`. Leave the SELinux shared-file labels on the individual demo mounts. The demo script runs inside the API container.

For a controlled installation, build the single server image with `docker build -t localhost/aftercheck:local .`. Use separate service definitions or a process supervisor for external PostgreSQL. Set mode explicitly and remove all demo receiver settings. Use the same pinned release and schema in each process.

| Variable | Purpose |
| --- | --- |
| AFTERCHECK_MODE | Defaults to production. Local enables read-only docs. Demo additionally allows the two literal local capture URLs |
| DATABASE_URL_FILE | Mount a full psycopg URL, e.g. `postgresql+psycopg://service:REPLACE@db.internal/aftercheck?sslmode=verify-full&sslrootcert=/run/secrets/db-ca.crt`. URL-encode credentials. File takes precedence over DATABASE_URL |
| POOL_SIZE | 1–64, default 8 per process, zero overflow. Reserve additional database connections for migration and CLI |
| BIND, PORT | API socket, default 127.0.0.1 and 8000. Use a private network for non-loopback binds |
| TRUSTED_PROXY | Explicit trusted ingress IP or comma-separated addresses for Uvicorn. Required for production API. Never trust arbitrary forwarded headers |
| BODY_LIMIT | Maximum bytes, default 32768. Apply a corresponding proxy limit |
| DESTINATIONS | Same project-to-destination mapping for API, CLI and worker. Default empty. Provide actual delivery secrets only to workers |
| AFTERCHECK_ACTOR | Set to the individual authenticated local operator ID for CLI auditing |

Mount secrets outside the build context via [service-scoped files](https://docs.docker.com/compose/how-tos/use-secrets/) or a secret manager. Use a migration owner and a separate runtime role with only needed table and sequence privileges. Run the CLI under an authorized admin account. Keep database DDL and administrative key writes out of producer applications. The runtime must read the schema version. Run the following commands in the respective service environments.

```sh
aftercheck migrate
aftercheck project production --freshness-seconds 1800
aftercheck rule production examples/rule.json
aftercheck issue production --events payment.success --out /run/private/payment.key
aftercheck issue production --events course.enrolled --out /run/private/enrollment.key
aftercheck issue production --scopes read,operate,rules --out /run/private/operator.key
aftercheck issue production --scopes metrics --out /run/private/metrics.key
aftercheck api
# Separate process, one or more replicas
aftercheck worker
```

Use a different project for staging. Initial project creation sets the optional project-wide inactivity threshold in seconds. A key issued without scope flags can only ingest. Omit the event allowlist only for a producer authorized to assert all event types. Keys are handed off once to a new mode-0600 file. Never commit those files, put them into an image or distribute them to browsers. Keep proxy, process and monitoring logs free of query strings, raw authorization headers, payloads, signing keys and database URLs. Disable sensitive trace capture and exception-local collection.

## HTTPS boundary and rate limits

Only permit the ingress proxy to reach API sockets. Terminate HTTPS with a valid certificate. Overwrite untrusted forwarded headers. Isolate production PostgreSQL and use verified server TLS. The supplied [nginx example](nginx.conf.example) enforces request size and a shared per-IP rate limit before dispatch to multiple API replicas. Adapt host names, trusted IPs, certificates and capacity. Use a common enforcing ingress across replicas, or a distributed rate limiter across multiple gateways. Block direct access to the backend. Provide matching problem responses for proxy errors. Keep infrastructure endpoints on a private network. Production disables docs and rejects plaintext project requests. No cross-origin access is configured. Monitor credentials and logs using [OWASP REST guidance](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html) and [logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html).

## Notifications

Example `DESTINATIONS` JSON for one authorized project

```json
{
  "production": {
    "operations": {"type":"webhook","url":"https://alerts.example.org/aftercheck","secret":"ALERT_SIGNING"},
    "mail": {"type":"smtp","host":"smtp.example.org","port":465,"user":"service","from":"monitor@example.org","to":"oncall@example.org","secret":"SMTP_PASSWORD"}
  }
}
```

Replace example domains. Mount `ALERT_SIGNING_FILE` with at least 32 random secret characters and `SMTP_PASSWORD_FILE` in the worker only. The secret fields name configuration variables. SMTP uses authenticated implicit TLS. Restrict worker egress with a firewall or network policy to approved hosts, IPs and ports, including DNS resolution controls. Do not allow access to metadata services or arbitrary internal endpoints. Follow [outbound request guidance](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html). Use dedicated endpoints without embedded credentials, query strings or redirects. Do not reassign destination names to different recipients while jobs remain. Reload all replicas after configuration changes. An empty mapping disables delivery and leaves incidents queryable. See [signing and duplicate handling](contract.md#receivers).

## Runbooks

| Symptom or change | Procedure |
| --- | --- |
| Database unavailable | Check readiness and PostgreSQL availability, certificate, permissions, space, pool pressure and version. Stop unsafe writes. Keep producer rows queued. Retry the same IDs after readiness returns and reconcile the affected period |
| Stale workers | Run `aftercheck worker-health` and `aftercheck status production`. A heartbeat older than 30 seconds flags a gap. Inspect schema compatibility, destinations, database waits and process logs. Restart workers. Pending deadlines persist |
| Growing backlog | Inspect `aftercheck_oldest_due_seconds`, pending counts, retry counts, delivery failures and notification latency. Fix slow destinations, add worker replicas and budget pool connections. Recheck lag after draining |
| Missing evidence | Inspect the timeline and producer activity. Check the source and outbox before acting. An acknowledgement records ownership. Manual resolution requires a reason and leaves missing evidence visible |
| Failed destination | List `/v1/deliveries?state=failed`, verify TLS, allowlist, time skew and rotation. Compare ID and sequence with receiver records. Repair configuration before an audited retry. Never infer successful receipt from a timeout |
| Key lost or exposed | List safe prefixes with `aftercheck keys production`. Run `aftercheck rotate production PREFIX --out /run/private/next.key`, update and verify the consuming service, then `aftercheck revoke production PREFIX`. Rotation copies scopes and leaves the old credential valid during handoff. Revoke immediately on confirmed compromise. Verify old requests fail on all replicas. There is no recovery endpoint |
| Upgrade | Back up, rehearse on an isolated clone, stop old replicas, apply `aftercheck migrate` once and verify readiness before starting matching replicas. The schema head is `002_integrity`. The first migration creates the ledger. The second protects immutable data and adds a delivery body snapshot. Roll back by restoring a compatible backup and previous image together |
| Cleanup | Run `aftercheck cleanup production --days 120` to preview the next 500 eligible references. Add `--apply` to remove that batch. Repeat until drained, or schedule from a trusted maintenance host |

Project status reports recent activity, worker age, evidence gaps, disabled alerting, failed jobs and oldest pending lag. Without a threshold or observation producer freshness is unknown. Without a worker heartbeat worker freshness is unknown. Readiness only covers database and migration compatibility. Metrics combine per-process ingestion, conflict and replay counters with per-project database gauges. Scrape each process for counters and avoid summing identical database gauges. Detection lag is the maximum over retained incidents. Structured request logs include status, elapsed time and request ID.

## Retention and backups

Operational retention is independent of rule timeout. Earlier evidence matches up to 30 days before a trigger. One observation per name and reference still applies after that window. Investigate older evidence manually. Cleanup requires at least 90 days since last activity and preserves active and overdue checks, their references, and ready, leased or failed jobs. This conservatively retains manual resolutions without evidence. Cleanup removes eligible workflow groups with their events, matching checks and completed histories. Deduplication lasts at least 90 days and continues until deletion. Reusing expired IDs can create new work. Keep source IDs unique permanently. Project coverage advances past removed receipts. Audit records and rule definitions remain. Restrict and rotate backups separately since they can retain deleted data.

Use PostgreSQL tools matching your server. For the demo use a private destination and never add dumps to source control.

```sh
umask 077
docker compose exec -T db pg_dump -U aftercheck -Fc aftercheck > .secrets/demo.dump
./scripts/restore-check
```

For production, encrypt backups, keep secrets separately and rehearse restoration regularly. On a separate network-disabled host with no API or worker service, create a new empty database and restore using `pg_restore --exit-on-error --no-owner --no-acl -d isolated backup.dump`. Check schema, row counts, IDs, deadlines and timelines. Reapply correct grants and review potentially restored revoked credentials. Never connect the restored worker to real destinations during inspection.

Fence the old primary before cutover. Compare retained jobs against receiver logs by logical ID and highest applied incident sequence. Resolve ambiguous SMTP acceptance with the operator. Preserve receiver deduplication records. Reconcile payments around the recovery point, flag lost intervals as inconclusive and reset continuous project coverage to the new known-good start if a gap exists. Review the restored key list against later revocations before admitting clients. Only then restore destination secrets, allow egress and start workers in stages. Watch for repeated deliveries and delayed incidents.
