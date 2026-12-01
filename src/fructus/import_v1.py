"""One-time move from the v1 SQLite database to Postgres (decision D-021). Safe to re-run: adds nothing twice.

Carried over, because it cannot be rebuilt from the raw archive:
  filings              the evidence register: accession, acceptance time, SHA-256 at first read, archive status
  LLM statements       23 readings by the local model (about a minute each), plus the 3 filings it returned nothing for
  XBRL facts           as fetched from SEC (also re-fetchable, but this keeps them as first seen)
  live projections     the 22 Nov 2026 forecast set: the start of the live ledger, which must never be re-made

NOT carried over, because it is rebuilt by the normal pipeline from the archive:
  rule statements      `pipeline reextract` reads every archived filing with the current rules
  events / versions    `pipeline match` replays every statement in the order it became public
  review items         `pipeline llm --compare-only` compares rule and LLM readings again (v1 had no decisions)
  checks, backtests    derived; recomputed with a run id

Not imported at all: v1's 148 placeholder filings rows for XBRL facts (they were never downloaded).
"""

from __future__ import annotations

import json
import sqlite3

from .db import Run, connect, migrate, money, rows
from .ingest import write_statements
from .settings import SQLITE_PATH


def run(log=print) -> dict:
    if not SQLITE_PATH.exists():
        raise SystemExit(f"no v1 database at {SQLITE_PATH}")
    old = sqlite3.connect(SQLITE_PATH)
    old.row_factory = sqlite3.Row
    con = connect()
    migrate(con, log)
    issuer = {r["ticker"]: r["issuer_id"] for r in rows(con, "SELECT issuer_id, ticker FROM v_issuers")}
    out = {}
    with Run(con, "import_v1") as run_:
        # ---- filings (real ones only: placeholders have no hash)
        n = 0
        for f in old.execute("SELECT * FROM filings WHERE sha256 IS NOT NULL ORDER BY accepted_at"):
            title = f["title"]
            items = None
            if title and all(p.strip().replace(".", "").isdigit() for p in title.split(",")):
                title, items = None, f["title"]   # v1 stored 8-K item codes in title when the filer gave no description
            n += con.execute(
                """INSERT INTO filings (accession, issuer_id, form, filing_date, accepted_at, title, items, url, sha256, n_chars,
                       mentions_dividend, fetched_at, raw_bytes, raw_verified, archived_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (f["accession"], issuer[f["ticker"]], f["form"], f["filing_date"], f["accepted_at"], title, items, f["url"],
                 f["sha256"], f["n_chars"], bool(f["mentions_dividend"]), f["fetched_at"], f["raw_bytes"],
                 None if f["raw_verified"] is None else bool(f["raw_verified"]), f["archived_at"])).rowcount
        out["filings"] = n
        con.commit()

        # ---- LLM readings, with the filing's acceptance time as knowledge time
        from . import sec
        n = 0
        accs = [r["accession"] for r in old.execute("SELECT DISTINCT accession FROM statements WHERE method='llm'")]
        empty = [r["accession"] for r in old.execute("SELECT DISTINCT accession FROM review WHERE reason='llm: no output'")]
        for acc in accs + [a for a in empty if a not in accs]:
            f = rows(con, "SELECT f.accession, f.issuer_id, f.accepted_at, i.cik FROM filings f JOIN issuers i USING (issuer_id) "
                          "WHERE accession=%s", (acc,))[0]
            sts = [dict(r) for r in old.execute("SELECT * FROM statements WHERE accession=? AND method='llm' ORDER BY id", (acc,))]
            extractor = sts[0]["extractor"] if sts else "llm@qwen2.5-coder:7b"
            text, _ = sec.filing_text(f["cik"], acc)
            n += write_statements(con, accession=acc, issuer_id=f["issuer_id"], known_at=f["accepted_at"], method="llm",
                                  extractor=extractor, items=sts, text=text, run_id=run_.id,
                                  grounded=[bool(s["grounded"]) for s in sts])
            con.commit()
        out["llm_statements"] = n

        # ---- XBRL facts
        n = 0
        for x in old.execute("SELECT * FROM xbrl"):
            n += con.execute(
                """INSERT INTO xbrl_facts (issuer_id, concept, unit, period_start, period_end, value, form, filed, accession)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (issuer[x["ticker"]], x["concept"], x["unit"], x["period_start"], x["period_end"], money(x["value"]),
                 x["form"], x["filed"], x["accession"])).rowcount
        out["xbrl_facts"] = n
        con.commit()

        # ---- the live forecast ledger (written once; scored later by predict, into projection_scores)
        n = 0
        for p in old.execute("SELECT * FROM projections WHERE mode='live' ORDER BY id"):
            # v1 statement ids mean nothing in v2; the accession still identifies the source
            sources = [s | {"statement_id": None} for s in json.loads(p["sources"] or "[]")]
            n += con.execute(
                """INSERT INTO projections (run_id, mode, issuer_id, series, made_at, base_anchor, horizon, model, chosen, amount,
                       amount_lo, amount_hi, currency, anchor_type, anchor_date, anchor_lo, anchor_hi, record_date, ex_date,
                       announce_date, why, sources, code_version)
                   VALUES (%s,'live',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (run_.id, issuer[p["ticker"]], p["cls"], p["made_at"], p["base_anchor"], p["horizon"], p["model"], bool(p["chosen"]),
                 money(p["amount"]), money(p["amount_lo"]), money(p["amount_hi"]), p["currency"], p["anchor_type"], p["anchor_date"],
                 p["anchor_lo"], p["anchor_hi"], p["record_date"], p["ex_date"], p["announce_date"], p["why"] or "[]",
                 json.dumps(sources), p["code_version"])).rowcount
        out["live_projections"] = n
        con.commit()
        run_.summary = out
    log(f"import_v1: {out}")
    return out
