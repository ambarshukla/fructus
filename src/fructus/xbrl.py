"""Per-share dividends from issuers' XBRL (SEC company facts API). US filers only: 20-F filers report
under IFRS with less consistent per-share dividend tagging.

Append-only: each fact is stored once per filing that reported it (`xbrl_facts`, unique key), so a
later re-report of the same period (a restatement after a split, say) is a new row beside the first.

Two uses:
  1. reconciliation: does the text-extracted history agree with what the issuer tagged? (checks.py)
  2. gap filling: some issuers never put the declaration in a press release. For each fiscal quarter,
     the value from the FIRST filing that reported it becomes an 'xbrl' statement, knowable from the
     day it was filed. The matcher uses it to confirm the quarter's text events, or creates an event
     when the text found none. It has no filing row of its own: it points at its fact.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone

from . import sec
from .db import Run, connect, money, rows
from .settings import companies

XBRL_EXTRACTOR = "xbrl@companyfacts"


def load_xbrl(tickers: list[str] | None = None, log=print) -> None:
    con = connect()
    issuer = {r["ticker"]: r["issuer_id"] for r in rows(con, "SELECT issuer_id, ticker FROM v_issuers")}
    with Run(con, "xbrl") as run:
        tot_f = tot_s = 0
        for c in companies():
            if c["market"] != "US" or (tickers and c["ticker"] not in tickers):
                continue
            iid = issuer[c["ticker"]]
            facts = sec.company_facts(c["cik"]).get("facts", {}).get("us-gaap", {})
            n = 0
            for concept in sec.DIVIDEND_CONCEPTS:
                for unit, items in facts.get(concept, {}).get("units", {}).items():
                    for it in items:
                        n += con.execute(
                            """INSERT INTO xbrl_facts (issuer_id, concept, unit, period_start, period_end, value, form, filed, accession)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                            (iid, concept, unit, it.get("start"), it["end"], money(it["val"]), it.get("form"), it["filed"], it["accn"])).rowcount
            k = xbrl_statements(con, iid, c, run.id)
            con.commit()
            tot_f, tot_s = tot_f + n, tot_s + k
            log(f"xbrl {c['ticker']:6} new facts={n} new quarterly statements={k}")
        run.summary = {"new_facts": tot_f, "new_statements": tot_s}


def xbrl_statements(con, issuer_id: int, c: dict, run_id: int | None) -> int:
    """One statement per fiscal quarter, from the first filing that reported it. Quarters that already
    have one are skipped (ON CONFLICT on the fact), so this only ever adds."""
    lo = str(min(w[0] for w in c["windows"]))
    facts = rows(con, """SELECT * FROM xbrl_facts WHERE issuer_id=%s AND concept='CommonStockDividendsPerShareDeclared'
                         AND unit='USD/shares' AND period_start IS NOT NULL ORDER BY period_end, filed, fact_id""", (issuer_id,))
    first: dict[tuple, dict] = {}
    for f in facts:
        days = (date.fromisoformat(f["period_end"]) - date.fromisoformat(f["period_start"])).days
        if 80 <= days <= 100 and f["period_start"] >= lo:
            first.setdefault((f["period_start"], f["period_end"]), f)
    n = 0
    for (start, end), f in first.items():
        # knowledge time: the filing day (company facts give the date only); end of that day, New York, to be safe
        known = datetime.combine(date.fromisoformat(f["filed"]), time(23, 59), tzinfo=timezone.utc)
        n += con.execute(
            """INSERT INTO statements (issuer_id, method, fact_id, extractor, ordinal, known_at, dividend_type, status, amount,
                   currency, unit, period_start, period_end, quote, grounded)
               VALUES (%s,'xbrl',%s,%s,1,%s,'regular','declared',%s,'USD','per_share',%s,%s,%s,NULL)
               ON CONFLICT DO NOTHING""",
            (issuer_id, f["fact_id"], XBRL_EXTRACTOR, known, money(f["value"]), start, end,
             f"XBRL us-gaap:CommonStockDividendsPerShareDeclared = {f['value']} for {start}..{end} "
             f"(first filed {f['filed']}, {f['form']} {f['accession']})")).rowcount
    return n
