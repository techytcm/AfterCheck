import os
import random
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

Row = dict[str, Any]
HEAD = "002_integrity"


class ConfigurationError(ValueError):
    """Safe to print. Never include an input URL or raw exception here."""


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str):
        self.status = status
        self.code = code
        self.detail = detail
        super().__init__(code)


def required(row):
    if not row:
        raise Problem(404, "not_found", "Resource unavailable in this project")
    return row


def secret(name):
    path = os.getenv(name + "_FILE")
    return Path(path).read_text().strip() if path else os.getenv(name, "")


def mode():
    value = os.getenv("AFTERCHECK_MODE", "production")
    if value not in {"production", "local", "demo"}:
        raise ValueError("Invalid mode")
    return value


def trusted_proxy():
    trusted = os.getenv("TRUSTED_PROXY", "").strip()
    if "*" in trusted or (mode() == "production" and not trusted):
        raise ConfigurationError("Set TRUSTED_PROXY to the trusted TLS proxy IPs or CIDRs.")
    return trusted


def database_url():
    raw = secret("DATABASE_URL").strip()
    if not raw:
        raise ConfigurationError("Set DATABASE_URL or DATABASE_URL_FILE to a PostgreSQL URL.")
    try:
        url = make_url(raw)
    except (ArgumentError, ValueError):
        raise ConfigurationError(
            "Invalid DATABASE_URL. Paste only the PostgreSQL URL, without quotes or a variable name."
        ) from None
    if url.get_backend_name() not in {"postgres", "postgresql"}:
        raise ConfigurationError("DATABASE_URL must use PostgreSQL.")
    url = url.set(drivername="postgresql+psycopg")
    if mode() == "production" and os.getenv("RENDER") == "true":
        if url.host and url.host.startswith("dpg-") and "." not in url.host:
            raise ConfigurationError(
                "Render's internal PostgreSQL hostname cannot verify the server certificate. "
                "Use the External Database URL in DATABASE_URL."
            )
        # Managed database URLs often omit libpq parameters. Always authenticate
        # the server and preserve an explicitly configured private CA bundle.
        url = url.update_query_dict(
            {
                "sslmode": "verify-full",
                "sslrootcert": url.query.get("sslrootcert", "system"),
            }
        )
    if mode() == "production" and (
        not url.password or url.query.get("sslmode") != "verify-full" or not url.host
    ):
        raise ConfigurationError("Production requires authenticated verify-full PostgreSQL")
    return url


@lru_cache
def engine():
    url = database_url()
    pool_size = int(os.getenv("POOL_SIZE", "8"))
    if not 1 <= pool_size <= 64:
        raise ValueError("POOL_SIZE must be between 1 and 64")
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=4,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 4,
            "options": "-c timezone=UTC -c statement_timeout=15000 -c lock_timeout=4000",
        },
    )


def migrate():
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    with engine().begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")


class Tx:
    def __init__(self, conn):
        self.cursor = conn.cursor(row_factory=dict_row)

    def query(self, sql, *values):
        return self.cursor.execute(sql, values)

    def one(self, sql, *values):
        return self.query(sql, *values).fetchone()

    def all(self, sql, *values):
        return self.query(sql, *values).fetchall()

    def audit(self, p, actor, action, target, reason=None):
        self.query(
            "INSERT INTO audit(project,actor,action,target,reason) VALUES(%s,%s,%s,%s,%s)",
            p,
            actor,
            action,
            str(target),
            reason,
        )


def transaction(fn, *args):
    for n in range(3):
        try:
            with engine().begin() as connection:
                tx = Tx(connection.connection.driver_connection)
                try:
                    return fn(tx, *args)
                finally:
                    tx.cursor.close()
        except (
            psycopg.errors.DeadlockDetected,
            psycopg.errors.SerializationFailure,
            psycopg.errors.LockNotAvailable,
        ):
            if n == 2:
                raise
            time.sleep(random.uniform(0.01, 0.05) * (n + 1))
