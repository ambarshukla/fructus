"""Test database: a real Postgres (the behaviour under test is SQL: constraints, ON CONFLICT, views).

TEST_DATABASE_URL points at it (default: the local development container, database fructus_test,
created if missing). Each test starts from empty tables. If Postgres is not reachable the tests FAIL
rather than skip: a skipped test is not a passing test.
"""

from __future__ import annotations

import os

import psycopg
import pytest

TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://fructus:fructus_local@127.0.0.1:5436/fructus_test")
os.environ["DATABASE_URL"] = TEST_URL   # everything under test connects here, never to the dev database

from fructus import db  # noqa: E402


def _ensure_database() -> None:
    base, name = TEST_URL.rsplit("/", 1)
    try:
        psycopg.connect(TEST_URL).close()
    except psycopg.OperationalError:
        with psycopg.connect(base + "/postgres", autocommit=True) as c:
            c.execute(f'CREATE DATABASE "{name}"')


@pytest.fixture(scope="session")
def schema():
    _ensure_database()
    con = db.connect(TEST_URL)
    con.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    con.commit()
    db.migrate(con, log=lambda *a: None)
    con.close()


TABLES = ("eval_summaries, projection_scores, projections, risk_scores, risk_signals, check_results, review_decisions, "
          "review_item_candidates, review_item_statements, review_items, match_log, policy_versions, policy_actions, "
          "event_versions, events, extractions, statements, xbrl_facts, filings, splits, securities, issuers, runs")


@pytest.fixture
def con(schema):
    c = db.connect(TEST_URL)
    c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    c.commit()
    yield c
    c.close()


class World:
    """Builds issuers, filings and statements for a test, with readable defaults."""

    def __init__(self, con):
        self.con = con
        self.n = 0

    def issuer(self, ticker="TEST", market="US", window=None, splits=()) -> dict:
        r = self.con.execute("""INSERT INTO issuers (cik, name, market, filer_form, windows, match_window_days)
                                VALUES (%s, %s, %s, '8-K', '[["2000-01-01", "2099-12-31"]]', %s) RETURNING issuer_id""",
                             (1000 + self.n, f"{ticker} Inc", market, window)).fetchone()
        self.n += 1
        self.con.execute("INSERT INTO securities (issuer_id, ticker, exch_code, is_primary) VALUES (%s, %s, 'US', true)", (r["issuer_id"], ticker))
        for when, ratio in splits:
            self.con.execute("INSERT INTO splits (issuer_id, effective_date, ratio, source) VALUES (%s,%s,%s,'test')", (r["issuer_id"], when, ratio))
        self.con.commit()
        return {"issuer_id": r["issuer_id"], "ticker": ticker, "market": market, "match_window_days": window}

    def statement(self, iss: dict, known: str, *, amount=0.25, pay=None, record=None, status="declared", kind="regular",
                  currency="USD", method="rule") -> int:
        """One filing accepted at `known` (YYYY-MM-DD, 16:00 UTC) carrying one statement."""
        self.n += 1
        acc = f"0000000000-00-{self.n:06d}"
        self.con.execute("""INSERT INTO filings (accession, issuer_id, form, filing_date, accepted_at, url, sha256, mentions_dividend, fetched_at)
                            VALUES (%s,%s,'8-K',%s,%s,'https://example.invalid/doc.htm','test-hash',true,now())""",
                         (acc, iss["issuer_id"], known, known + "T16:00:00Z"))
        slot = kind if kind in ("interim", "final") else None
        dtype = "regular" if slot else kind
        sid = self.con.execute(
            """INSERT INTO statements (issuer_id, method, accession, extractor, ordinal, known_at, dividend_type, slot, status, amount,
                   currency, unit, record_date, pay_date, quote) VALUES (%s,%s,%s,'test@1',1,%s,%s,%s,%s,%s,%s,'per_share',%s,%s,'q')
               RETURNING statement_id""",
            (iss["issuer_id"], method, acc, known + "T16:00:00Z", dtype, slot, status, amount, currency, record, pay)).fetchone()["statement_id"]
        self.con.commit()
        return sid


@pytest.fixture
def world(con):
    return World(con)
