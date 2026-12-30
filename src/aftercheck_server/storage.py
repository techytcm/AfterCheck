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

Row = dict[str, Any]
HEAD = "002_integrity"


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


@lru_cache
def engine():
    url = make_url(secret("DATABASE_URL")).set(drivername="postgresql+psycopg")
    if mode() == "production" and (
        not url.password or url.query.get("sslmode") != "verify-full" or not url.host
    ):
        raise ValueError("Production requires authenticated verify-full PostgreSQL")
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
