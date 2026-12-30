# Development and verification

Use Python 3.12, uv 0.12.19, a **disposable local** PostgreSQL 17 cluster with database creation permission, Node.js 22, OpenSSL and curl. Keep credentials in a protected shell or secret file. Set `DATABASE_URL` to the local PostgreSQL URL and `AFTERCHECK_MODE=local`. The test suite creates and drops its own random database. Tests using PostgreSQL skip when the variable is absent. A skipped database suite does not constitute a release check.

```sh
uv sync --locked
uv run ruff format
uv run ruff format --check
uv run ruff check
uv run mypy
uv run aftercheck migrate
uv run python -m build --no-isolation
uv run python -m build --no-isolation sdk/python
uv run python scripts/check_artifacts.py
uv venv .venv-sdk --python 3.12
uv pip install --python .venv-sdk/bin/python sdk/python/dist/*.whl
SDK_PYTHON="$PWD/.venv-sdk/bin/python" RUN_BROWSER=1 uv run pytest -q
docker compose build
./scripts/bootstrap
docker compose up -d --build
./scripts/demo
./scripts/restore-check
docker compose down
```

Chrome is required for `RUN_BROWSER=1`. Set `CHROME_BIN` if needed. Chrome runs with an isolated temporary profile. Test ports 8090, 18132, 18080 and 18081 must be free. Run the benchmark separately from tests. The restore check compares a quiet synthetic demo with a fresh, network-disabled server and removes the temporary dump and restore container. Keep the source quiescent during the check.

## Benchmarks

```sh
uv run python benchmarks/run.py --profile ci --concurrency 4
uv run python benchmarks/run.py --profile full --concurrency 4
```

Both profiles use seed 1042, real PostgreSQL time, a dedicated temporary database, one worker and a local signature-checking receiver. Each writes a precomputed omission manifest, process log and JSON measurements under ignored `benchmark-results/`. The driver compares exact references, stored counts, incident duplication, logical job duplication and received notifications. It exits nonzero on mismatch. These tests use synthetic events only.

| Profile | Payments | Enrollments | Early | Replays | Omissions | Path |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| ci | 400 | 398 | 40 | 4 | 2 | HTTP, 2 s deadline |
| full | 100000 | 99500 | 10000 | 1000 | 500 | Direct service transactions, 10 s deadline |

The full profile checks database behavior at scale. It bypasses HTTP and credential verification. Pairs run consecutively per client. No transport retries are enabled. The driver times submissions with a monotonic performance counter, including client process startup in total throughput and excluding the subsequent worker drain. Latencies are measured per submission. Detection lag comes from stored timestamps. Maximum RSS covers the driver on Linux. Record OS, CPU model, memory and runtime versions alongside results. Avoid drawing capacity conclusions from a single machine or the direct profile.

## Change process

Include migration and rollback guidance for schema changes. Test both clean installs and upgrades. Keep the SDK independent from server packages. Update `uv.lock` deliberately with `uv lock` and review dependency and license changes. Add failure and isolation tests for each new transition. CI validates builds and the local demo. Distribution, deployment and release publication are manual.
