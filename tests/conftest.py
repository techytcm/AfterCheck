import os
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.engine import make_url

os.environ["AFTERCHECK_MODE"] = "local"
os.environ.pop("DESTINATIONS", None)
from fastapi.testclient import TestClient

from aftercheck_server import api, auth, storage


@pytest.fixture(scope="session")
def database():
    if not os.getenv("DATABASE_URL"):
        pytest.skip("Set DATABASE_URL to a disposable local PostgreSQL cluster")
    url = make_url(os.environ["DATABASE_URL"])
    if url.host not in ("localhost", "127.0.0.1") and not str(url.query.get("host", "")).startswith(
        "/"
    ):
        pytest.fail("Tests require local PostgreSQL")
    name = "actest_" + uuid4().hex
    with psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True
    ) as admin:
        admin.execute("CREATE DATABASE " + name)
        try:
            os.environ["DATABASE_URL"] = url.set(database=name).render_as_string(
                hide_password=False
            )
            os.environ.pop("DATABASE_URL_FILE", None)
            storage.migrate()
            storage.migrate()
            yield
        finally:
            storage.engine().dispose()
            storage.engine.cache_clear()
            os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
            admin.execute("DROP DATABASE " + name + " WITH (FORCE)")


@pytest.fixture
def client(database, monkeypatch):
    storage.transaction(lambda tx: tx.query("TRUNCATE projects,workers CASCADE"))
    for p in ["first", "second"]:
        storage.transaction(auth.project, p, "test", 60)
    monkeypatch.setattr(api, "targets", {"first": {"local": {}}})
    with TestClient(api.app) as c:
        c.headers.update(
            {
                "Authorization": "Bearer "
                + storage.transaction(auth.issue, "first", "test", list(auth.SCOPES), [])
            }
        )
        yield c
