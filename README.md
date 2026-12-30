# AfterCheck

A payment succeeded five minutes ago. Has the student actually received the course?

AfterCheck records evidence from your backend, checks each deadline, and keeps a timeline when evidence is missing. A missing enrollment event could mean a broken enrollment process, a disconnected sender, or a delay. An operator can investigate, acknowledge the incident and see when evidence arrives. AfterCheck never grants access, replays business actions, or moves money.

**Author** · techytcm · [MIT](LICENSE) · Python, FastAPI and PostgreSQL

Deploying the Docker image on Render? Follow the [Render setup guide](docs/render.md) to connect PostgreSQL, migrate the schema and start the worker. The local Compose database stays on your machine.

```mermaid
sequenceDiagram
    participant P as Payment service
    participant A as AfterCheck API
    participant D as PostgreSQL
    participant W as Worker
    participant E as Enrollment service
    P->>A: payment.success after commit
    A->>D: Store event and deadline atomically
    A-->>P: Receipt after commit
    W->>D: Check due reference under lock
    opt Evidence missing after deadline
        W->>D: Open incident and queue alert
        W->>W: Deliver signed notification
    end
    E->>A: course.enrolled after commit
    A->>D: Match evidence and record any recovery
```

## Try the local demo

From a clean checkout with Docker Engine, Docker Compose v2 and a POSIX shell, run the following commands. The image build needs registry and package access. The running demo uses a local receiver and synthetic data.

```sh
./scripts/bootstrap
docker compose up -d --build
./scripts/demo
```

Bootstrap preserves existing secrets in a private directory. The API listens on [127.0.0.1:8000](http://127.0.0.1:8000/docs) with a read-only schema browser. Set `AFTERCHECK_PORT` before Compose startup to change the host port. No database port is published. PostgreSQL keeps its data in a named volume. The local receiver's capture file lasts only for its container session.

The demo creates separate references, waits for a three-second deadline and checks both signed notifications and the identical retry. It prints a timeline command with the actual incident ID. For a fresh volume the first incident normally has ID 1.

```sh
docker compose exec api aftercheck incidents demo
docker compose exec api aftercheck timeline demo 1
docker compose exec api python -c "import httpx; print(httpx.get('http://receiver:8081/received').json())"
docker compose exec api aftercheck worker-health
docker compose stop
docker compose up -d
```

An illustrative timeline for a five-minute rule follows.

| UTC | What the operator sees |
| --- | --- |
| 12:00:00 | Payment received for `order-1042-line-1` under rule 1 revision 1 |
| 12:05:00 | Enrollment due |
| 12:05:02 | Evidence missing, incident opened, detection delay 2 s |
| 12:05:03 | Opening webhook accepted |
| 12:05:20 | Operator acknowledged |
| 12:06:00 | Enrollment received 60 s late, incident resolved, recovery queued |

Rerun the demo safely. `docker compose down` keeps the data volume. To **erase only the disposable demo volume**, first verify the Compose project and that it contains no real data, then use `docker compose down -v`. Keep the corresponding secrets for any retained volume.

## Connect a backend

Create one project per environment. The CLI is a trusted database administration tool. This local example creates a project, installs the five-minute [rule](examples/rule.json), then transfers scoped credentials once from container tmpfs into a private directory. Use the same procedure with a new filename for every new credential.

```sh
docker compose exec -T api aftercheck project courses --freshness-seconds 900
docker compose exec -T api aftercheck rule courses examples/rule.json
docker compose exec -T api aftercheck issue courses --events payment.success --out /tmp/pay.key
docker compose exec -T api aftercheck issue courses --events course.enrolled --out /tmp/enroll.key
docker compose exec -T api aftercheck issue courses --scopes read,operate,rules --out /tmp/ops.key
umask 077
for name in pay enroll ops; do
  docker compose cp "api:/tmp/$name.key" ".secrets/$name.key"
  docker compose exec -T api unlink "/tmp/$name.key"
done
```

Build the standalone client wheel with [uv](https://docs.astral.sh/uv/) and install it into your application's Python environment.

```sh
uv sync --locked
uv run python -m build --no-isolation sdk/python
python -m pip install sdk/python/dist/aftercheck-*.whl
export AFTERCHECK_URL=http://127.0.0.1:8000
export PAYMENT_KEY_FILE="$PWD/.secrets/pay.key"
export ENROLLMENT_KEY_FILE="$PWD/.secrets/enroll.key"
```

For a local walkthrough the two backend calls can run in sequence. In deployment give each service only its own credential. Supply a stable ID from each committed business record. Send the enrollment event only after access exists.

```python
import os
from pathlib import Path
from aftercheck import AfterCheck

url = os.environ["AFTERCHECK_URL"]
with AfterCheck(url, Path(os.environ["PAYMENT_KEY_FILE"]).read_text().strip()) as client:
    client.track(
        event="payment.success",
        event_id="payment-1042-line-1-paid",
        reference="order-1042-line-1",
        metadata={"course_id": "python-101"},
    )

# In the enrollment service after its independent transaction commits
with AfterCheck(url, Path(os.environ["ENROLLMENT_KEY_FILE"]).read_text().strip()) as client:
    client.track(
        event="course.enrolled", event_id="enrollment-8831-created", reference="order-1042-line-1"
    )
```

An exception after commit must leave the purchase intact. A process can exit between commit and a direct call. Use the [persistent sender example](docs/integrations.md) to close that gap. For a website, the browser calls your own authenticated business endpoint. Project keys belong only on trusted servers. Keep private identifiers, secrets and student information out of metadata.

## Find payments missing from monitoring

The offline command needs only normalized CSV exports and the installed server CLI. It works without an API, cloud account or database. The cutoff asserts coverage of both exports.

```sh
uv run aftercheck reconcile courses \
  --payments examples/reconciliation/payments.csv \
  --enrollments examples/reconciliation/enrollments.csv \
  --as-of 2026-04-15T12:00:00Z --timeout 5m --output findings.json
```

The sample exits 1. Order 701 matched, 702 is missing and 703 is within its window. Read the [reconciliation guide](docs/reconciliation.md) for coverage, live comparison and WooCommerce/Tutor LMS mapping.

## Limits and operations

- Each reference covers one workflow occurrence, such as one purchased course line. Repeated fulfillment needs distinct references. Live timers use receipt time. An unseen payment cannot start a live timer.
- Earlier outcomes can match for 30 days. Replay protection lasts at least 90 days. Cleanup advances the live comparison boundary. Webhooks can repeat or fail permanently.
- PostgreSQL is the sole shared dependency. The API, migration command, worker and CLI share one image. The Python client requires HTTPX. No dashboard or cloud service is needed.
- See the [API and delivery contract](docs/contract.md), [design and concurrency notes](docs/design.md), [installation and operations guide](docs/operations.md), [verification and benchmark instructions](CONTRIBUTING.md), and [security policy](SECURITY.md). The supplied Compose configuration is for an isolated local demo. Follow the production guide before accepting real traffic.
