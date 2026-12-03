"""Append-only storage: migrations, statement readings, review decisions, the forecast ledger."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fructus import app as app_module
from fructus import db
from fructus.app import app
from fructus.db import rows
from fructus.ingest import write_statements
from fructus.matcher import match_issuer


def test_migrations_apply_once_and_refuse_edits(con, tmp_path, monkeypatch):
    assert db.migrate(con, log=lambda *a: None) == []
    con.execute("UPDATE schema_migrations SET checksum='edited' WHERE version='001_schema_v2'")
    con.commit()
    with pytest.raises(RuntimeError, match="edited after it was applied"):
        db.migrate(con, log=lambda *a: None)
    con.rollback()
    import hashlib
    sql = (db.MIGRATIONS_DIR / "001_schema_v2.sql").read_text(encoding="utf-8")
    con.execute("UPDATE schema_migrations SET checksum=%s WHERE version='001_schema_v2'", (hashlib.sha256(sql.encode()).hexdigest(),))
    con.commit()


def test_money_is_exact(con, world):
    iss = world.issuer()
    sid = world.statement(iss, "2024-01-10", amount=db.money(0.21), pay="2024-02-15")
    assert str(con.execute("SELECT amount FROM statements WHERE statement_id=%s", (sid,)).fetchone()["amount"]) == "0.210000"


def test_a_reading_is_written_once_and_a_new_version_supersedes(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-10")   # creates a filing we can re-read
    acc = rows(con, "SELECT accession FROM filings")[0]["accession"]
    items = [{"kind": "regular", "status": "declared", "amount": 0.25, "currency": "USD", "pay_date": "2024-02-15", "quote": "q"}]
    args = dict(accession=acc, issuer_id=iss["issuer_id"], known_at="2024-01-10T16:00:00Z", method="rule", items=items, text="", run_id=None)
    assert write_statements(con, extractor="rules@a", **args) == 1
    assert write_statements(con, extractor="rules@a", **args) == 0          # same version: nothing added
    assert write_statements(con, extractor="rules@b", **args) == 1          # new version: added beside it
    con.commit()
    # both readings are in force until the matcher runs; then the older one is superseded, in its transaction
    assert rows(con, "SELECT count(*) AS n FROM statements WHERE accession=%s AND superseded_at IS NULL AND extractor LIKE 'rules@%%'",
                (acc,))[0]["n"] == 2
    match_issuer(con, iss, None, log=lambda *a: None)
    got = rows(con, "SELECT extractor, superseded_at IS NOT NULL AS superseded FROM statements WHERE accession=%s AND extractor LIKE 'rules@%%'"
               " ORDER BY extractor", (acc,))
    assert [(g["extractor"], g["superseded"]) for g in got] == [("rules@a", True), ("rules@b", False)]


def test_check_constraints_reject_typos(con, world):
    iss = world.issuer()
    with pytest.raises(Exception, match="check"):
        world.statement(iss, "2024-01-10", status="declard")
    con.rollback()


KEY = {"X-Review-Key": "test-key"}   # committing a decision needs the reviewer key (D-036)


def test_review_decision_link_then_change_mind(con, world, monkeypatch):
    monkeypatch.setattr(app_module, "REVIEW_KEY", "test-key")
    iss = world.issuer(market="UK")
    world.statement(iss, "2021-01-10", amount=0.1735, status="company_forecast")
    run = lambda: match_issuer(con, iss, None, log=lambda *a: None)  # noqa: E731
    run()
    sid = world.statement(iss, "2021-02-04", amount=0.1665, pay="2021-03-29")
    run()
    [item] = rows(con, "SELECT review_id FROM review_items")
    [ev] = rows(con, "SELECT event_id FROM events")
    client = TestClient(app)
    r = client.post(f"/api/review/{item['review_id']}", json={"decision": "link", "target_event_id": ev["event_id"]}, headers=KEY)
    assert r.status_code == 200, r.text
    assert float(rows(con, "SELECT amount FROM events")[0]["amount"]) == 0.1665
    # the reviewer changes their mind: it was a different dividend after all
    r = client.post(f"/api/review/{item['review_id']}", json={"decision": "new_event"}, headers=KEY)
    assert r.status_code == 200, r.text
    evs = rows(con, "SELECT event_id, amount FROM events ORDER BY event_id")
    assert [e["amount"] for e in evs] == [0.1735, 0.1665]
    changes = [v["change"] for v in rows(con, "SELECT change FROM event_versions WHERE statement_id=%s ORDER BY recorded_at, seq", (sid,))]
    assert changes == ["amended", "retracted", "new"]                     # nothing deleted, every step on record
    assert len(rows(con, "SELECT * FROM review_decisions")) == 2


def test_review_rejects_a_link_to_another_company(con, world, monkeypatch):
    monkeypatch.setattr(app_module, "REVIEW_KEY", "test-key")
    a, b = world.issuer("AAA", market="UK"), world.issuer("BBB", market="UK")
    world.statement(a, "2021-01-10", amount=0.17, status="company_forecast")
    world.statement(b, "2021-01-10", amount=0.30, pay="2021-02-01")
    for i in (a, b):
        match_issuer(con, i, None, log=lambda *a: None)
    world.statement(a, "2021-02-04", amount=0.16, pay="2021-03-29")
    match_issuer(con, a, None, log=lambda *a: None)
    [item] = rows(con, "SELECT review_id FROM review_items")
    other = rows(con, "SELECT event_id FROM events WHERE issuer_id=%s", (b["issuer_id"],))[0]["event_id"]
    r = TestClient(app).post(f"/api/review/{item['review_id']}", json={"decision": "link", "target_event_id": other}, headers=KEY)
    assert r.status_code == 422


def test_live_forecast_of_the_day_is_kept_as_first_made(con, world):
    from fructus.predict import write_projections
    iss = world.issuer()
    run_id = con.execute("INSERT INTO runs (step) VALUES ('predict') RETURNING run_id").fetchone()["run_id"]
    p = {"issuer_id": iss["issuer_id"], "cls": "regular", "made_at": "2026-11-22", "base_anchor": "2026-11-01", "horizon": 1,
         "model": "no_change", "chosen": 1, "amount": 0.25, "currency": "USD", "why": [], "sources": []}
    assert write_projections(con, run_id, "live", [p]) == 1
    assert write_projections(con, run_id, "live", [p | {"amount": 0.99}]) == 0
    assert float(rows(con, "SELECT amount FROM projections")[0]["amount"]) == 0.25


def test_api_health_and_pages(con, world):
    world.issuer()
    client = TestClient(app)
    assert client.get("/health").json()["ok"] is True
    assert client.get("/api/companies").status_code == 200
    assert client.get("/api/companies/TEST").status_code == 200
    assert client.get("/api/companies/NOPE").status_code == 404
    assert client.get("/review").status_code == 200


def test_a_retired_issuer_leaves_every_view_but_keeps_its_rows(con, world):
    """D-038: retiring a company hides it from v_issuers (and so from v_events and every page); nothing is deleted."""
    iss = world.issuer("RET", market="UK")
    world.statement(iss, "2021-01-10", amount=0.30, pay="2021-02-01")
    match_issuer(con, iss, None, log=lambda *a: None)
    assert rows(con, "SELECT 1 FROM v_events WHERE ticker='RET'")
    con.execute("UPDATE issuers SET retired_at = now() WHERE issuer_id=%s", (iss["issuer_id"],))
    assert not rows(con, "SELECT 1 FROM v_issuers WHERE ticker='RET'")
    assert not rows(con, "SELECT 1 FROM v_events WHERE ticker='RET'")
    assert rows(con, "SELECT 1 FROM events WHERE issuer_id=%s", (iss["issuer_id"],))       # still there
    con.execute("UPDATE issuers SET retired_at = NULL WHERE issuer_id=%s", (iss["issuer_id"],))
    assert rows(con, "SELECT 1 FROM v_events WHERE ticker='RET'")                           # and back
