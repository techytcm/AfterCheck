# Deploy AfterCheck on Render

The [Docker web service](https://render.com/docs/docker) builds the repository Dockerfile. The PostgreSQL database and worker in `compose.yaml` run only when you use Compose. A successful image build by itself does not provision either resource.

## Set up PostgreSQL

1. In the Render dashboard choose **New → Postgres**. Choose the same region as your web service and wait for the database to become available. Check the plan before creating it. [Free databases expire after 30 days](https://render.com/docs/free).
2. From the database's **Connect** menu, copy the **External Database URL** into the web service's **Environment** settings as `DATABASE_URL`. Paste only the URL. Leave out quotes, the variable name and any `psql` command. Remove any stale `DATABASE_URL_FILE` setting, which takes precedence. Never commit, log or share the URL.
3. Limit database access to the necessary outbound IP ranges of the web service, worker and authorized administrative hosts. Use the full database hostname. Render's [internal connection certificates](https://render.com/docs/postgresql-creating-connecting) do not support hostname verification. On Render, AfterCheck uses `sslmode=verify-full` and the system trust store for production connections unless a custom CA file is specified.

An existing PostgreSQL database with a certificate trusted by the service also works. Use a separate database for AfterCheck and back it up before upgrading.

## Configure the existing web service

| Render setting | Value |
| --- | --- |
| Runtime | Docker, repository root, `./Dockerfile` |
| Docker Command for one web instance | `aftercheck api --migrate` |
| Health Check Path | `/health/ready` |
| `AFTERCHECK_MODE` | `production` (default) |
| `DATABASE_URL` | The full PostgreSQL URL saved above |
| `TRUSTED_PROXY` | The verified IP addresses or CIDRs of the ingress proxies that connect to this service, comma separated |

Render's [web ingress](https://render.com/docs/web-services) terminates HTTPS and forwards HTTP to the container. Use the [load balancer's private IP addresses or CIDRs](https://render.com/articles/fastapi-production-best-practices) for `TRUSTED_PROXY`. Confirm them for your service with Render if unknown. Your service's outbound IPs are for the database allowlist. They do not identify its incoming proxy. Avoid wildcard trust. Restrict private ingress to trusted services and configure shared rate limits before handling production traffic.

Leave `BIND` and `PORT` unset in the dashboard. On Render web services the CLI listens on `0.0.0.0` and the platform-assigned port. Remove overrides such as `BIND=127.0.0.1`. Keep the demo secrets and destination mapping out of production.

Save and deploy the latest commit. The single-instance command applies pending migrations before starting the server. It requires schema privileges. If your plan supports a [pre-deploy command](https://render.com/docs/deploys), prefer `aftercheck migrate` once per deploy and `aftercheck api` as the Docker Command, especially when scaling. Use a separate migration job with an owner account if runtime roles lack DDL privileges.

Check `https://YOUR-SERVICE.onrender.com/health/ready` for HTTP 200 and `{"ready":true}`. A healthy production API has no homepage or interactive docs. An unauthenticated HTTPS request to `/v1/status` should return 401. A `tls_required` response indicates that the proxy or forwarded protocol needs checking.

## Start monitoring

Create a [background worker](https://render.com/docs/background-workers) using the same repo, commit and Dockerfile. Set its Docker Command to `aftercheck worker` and supply the same `DATABASE_URL` and production mode. Verify the plan cost before creating it. Configure the same `DESTINATIONS` mapping on both services and provide delivery secrets only to the worker. With no destinations, incidents remain queryable. Without a running worker, missing evidence cannot trigger scheduled alerts.

Use the [operator guide](operations.md) for creating a project, installing rules, issuing keys to protected files and checking worker heartbeats. Keep project keys out of Render build logs and browsers.

## If a deploy fails

- **Invalid or missing DATABASE_URL** means startup stopped before any connection. Check the variable on the web service itself, even if the database exists in the same workspace.
- **Connection or migration error** means you should check the database status, external hostname, IP allowlist, certificate chain, owner permissions and credentials.
- **No open ports** can follow a startup exception. Inspect the first application error and verify the web command. Only the web service listens on a port.
- **Readiness returns 503** means the database or expected schema is unavailable. Check that migration and API use the same database and revision.
