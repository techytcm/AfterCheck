"""Deployment checks without any Render credentials."""

import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from aftercheck_server import cli, storage


@pytest.fixture
def render(monkeypatch):
    for name in ("DATABASE_URL_FILE", "DATABASE_URL", "TRUSTED_PROXY", "BIND", "PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_SERVICE_TYPE", "web")
    monkeypatch.setenv("AFTERCHECK_MODE", "production")
    return monkeypatch


@pytest.mark.parametrize("value", ["", "DATABASE_URL=hidden-value", "postgres://db:badport/db"])
def test_bad_url_fails_before_listening_and_redacts_secrets(render, value):
    result = subprocess.run(
        [sys.executable, "-c", "from aftercheck_server.cli import main; main()", "api"],
        env=os.environ | {"DATABASE_URL": value},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "DATABASE_URL" in result.stderr
    assert "hidden-value" not in result.stderr
    assert "Traceback" not in result.stderr


def test_external_database_requires_verification(render):
    render.setenv("DATABASE_URL", "postgres://app:synthetic@dpg-id.region-postgres.render.com/db")
    url = storage.database_url()
    assert url.drivername == "postgresql+psycopg"
    assert url.query == {"sslmode": "verify-full", "sslrootcert": "system"}
    render.setenv(
        "DATABASE_URL",
        "postgresql://app:synthetic@pg.example/db?sslmode=require&sslrootcert=/run/ca.crt",
    )
    assert storage.database_url().query == {"sslmode": "verify-full", "sslrootcert": "/run/ca.crt"}
    render.setenv("DATABASE_URL", "postgresql://app:synthetic@dpg-id/db")
    with pytest.raises(storage.ConfigurationError, match="External Database URL"):
        storage.database_url()


def test_render_web_startup(render):
    render.setenv("PORT", "11333")
    with (
        patch.object(storage, "engine"),
        patch.object(storage, "migrate") as migrate,
        patch("uvicorn.run") as serve,
    ):
        for invalid in ("", "*"):
            render.setenv("TRUSTED_PROXY", invalid)
            with pytest.raises(storage.ConfigurationError, match="TRUSTED_PROXY"):
                cli.run(cli.parser().parse_args(["api", "--migrate"]))
        migrate.assert_not_called()
        serve.assert_not_called()
        render.setenv("TRUSTED_PROXY", "192.0.2.4")
        cli.run(cli.parser().parse_args(["api", "--migrate"]))
        migrate.assert_called_once()
        assert serve.call_args.kwargs["host"] == "0.0.0.0"
        assert serve.call_args.kwargs["port"] == 11333
        assert serve.call_args.kwargs["forwarded_allow_ips"] == "192.0.2.4"
        render.delenv("RENDER")
        cli.run(cli.parser().parse_args(["api"]))
        assert serve.call_args.kwargs["host"] == "127.0.0.1"
        migrate.assert_called_once()
