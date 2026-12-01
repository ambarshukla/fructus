"""Postgres storage.

The schema lives in numbered SQL files in `migrations/` (001_schema_v2.sql, 002_..., ...). `migrate()`
applies the ones not yet applied, each in its own transaction, and records them in
`schema_migrations` with a checksum. A file that changes after it was applied is an error, not a
silent re-run: a migration that already ran on the production database must never be edited, only
followed by a new one.

Types at the boundary. Postgres stores money as exact NUMERIC and dates as DATE / TIMESTAMPTZ. The
analysis code (matching, forecasting) predates that and works on ISO date strings and floats, so
`rows()` hands back dates as 'YYYY-MM-DD' strings and numbers as floats. Exactness is kept where it
matters, in storage and in comparisons done in SQL; writes pass Decimal (see `money()`).
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
DEFAULT_URL = "postgresql://fructus:fructus_local@127.0.0.1:5436/fructus"


def database_url() -> str:
    from . import settings  # noqa: F401  (loads .env)
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def connect(url: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    """A new connection. Callers commit explicitly: a pipeline step commits once per unit of work
    (one filing, one issuer), so a failure halfway leaves the database as it was before that unit."""
    return psycopg.connect(url or database_url(), row_factory=dict_row, autocommit=autocommit)


def migrate(con: psycopg.Connection, log=print) -> list[str]:
    # created only when missing, so a role without CREATE (the pipeline in production) can check for pending work
    if con.execute("SELECT to_regclass('schema_migrations') IS NULL AS missing").fetchone()["missing"]:
        con.execute("""CREATE TABLE schema_migrations (
                         version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())""")
    con.commit()
    done = {r["version"]: r["checksum"] for r in con.execute("SELECT version, checksum FROM schema_migrations")}
    con.commit()   # end the read's implicit transaction, so each `transaction()` below is a real one that commits
    applied = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(sql.encode()).hexdigest()
        if path.stem in done:
            if done[path.stem] != digest:
                raise RuntimeError(f"migration {path.name} was edited after it was applied: add a new migration instead")
            continue
        with con.transaction():
            con.execute(sql)
            con.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (path.stem, digest))
        applied.append(path.stem)
        log(f"migration applied: {path.name}")
    return applied


def _plain(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def rows(con: psycopg.Connection, sql: str, params: tuple | dict = ()) -> list[dict]:
    """Query results as plain dicts of str / float / int / bool / None (see the module docstring)."""
    return [{k: _plain(v) for k, v in r.items()} for r in con.execute(sql, params).fetchall()]


def one(con: psycopg.Connection, sql: str, params: tuple | dict = ()):
    """The first column of the first row, or None."""
    r = con.execute(sql, params).fetchone()
    return _plain(next(iter(r.values()))) if r else None


def money(x) -> Decimal | None:
    """A float from an extractor as an exact decimal. repr() gives the shortest string that round-trips,
    so 0.21 is stored as 0.21, not 0.2099999999999999922284388276239042170345783233642578125."""
    if x is None:
        return None
    return x if isinstance(x, Decimal) else Decimal(repr(float(x)))


class Run:
    """A pipeline step's row in `runs`. Use as a context manager: marks the run ok or failed.

    Every row a step derives carries this run_id, so any number on a page can be traced back to the
    run (and code version) that produced it."""

    def __init__(self, con: psycopg.Connection, step: str):
        from .settings import CODE_VERSION
        self.con, self.step = con, step
        self.id = con.execute("INSERT INTO runs (step, code_version) VALUES (%s, %s) RETURNING run_id",
                              (step, CODE_VERSION)).fetchone()["run_id"]
        con.commit()
        self.summary: dict = {}

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        import json
        if exc_type:
            self.con.rollback()
        self.con.execute("UPDATE runs SET finished_at=now(), status=%s, summary=%s WHERE run_id=%s",
                         ("failed" if exc_type else "ok", json.dumps(self.summary | ({"error": str(exc)} if exc else {})), self.id))
        self.con.commit()
