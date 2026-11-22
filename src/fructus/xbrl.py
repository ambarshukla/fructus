"""Per-share dividends from issuers' XBRL (SEC company facts API). US filers only: 20-F filers report
under IFRS with less consistent per-share dividend tagging.

Two uses:
  1. reconciliation: does the text-extracted history agree with what the issuer tagged? (checks.py)
  2. gap filling: some issuers never put the declaration in a press release. For each fiscal quarter,
     the value from the FIRST filing that reported it becomes an 'xbrl' statement. The resolver uses it
     only when the text found no event for that quarter. Dates are unknown; knowledge time = filed date.
"""

from __future__ import annotations

from datetime import date

from . import sec
from .db import connect, rows
from .settings import companies


def load_xbrl(tickers: list[str] | None = None, log=print) -> None:
    con = connect()
    for c in companies():
        if c["market"] != "US" or (tickers and c["ticker"] not in tickers):
            continue
        facts = sec.company_facts(c["cik"]).get("facts", {}).get("us-gaap", {})
        con.execute("DELETE FROM xbrl WHERE ticker=?", (c["ticker"],))
        n = 0
        for concept in sec.DIVIDEND_CONCEPTS:
            for unit, items in facts.get(concept, {}).get("units", {}).items():
                for it in items:
                    con.execute("INSERT INTO xbrl VALUES (?,?,?,?,?,?,?,?,?)",
                                (c["ticker"], concept, it.get("start"), it["end"], it["val"], unit,
                                 it.get("form"), it.get("filed"), it.get("accn")))
                    n += 1
        con.commit()
        k = xbrl_statements(con, c)
        log(f"xbrl {c['ticker']:6} facts={n} quarterly statements={k}")


def xbrl_statements(con, c: dict) -> int:
    ticker = c["ticker"]
    con.execute("DELETE FROM statements WHERE ticker=? AND method='xbrl'", (ticker,))
    lo = str(min(w[0] for w in c["windows"]))
    facts = rows(con, """SELECT * FROM xbrl WHERE ticker=? AND concept='CommonStockDividendsPerShareDeclared'
                         AND period_start IS NOT NULL ORDER BY period_end, filed""", (ticker,))
    first: dict[tuple, dict] = {}
    for f in facts:
        days = (date.fromisoformat(f["period_end"]) - date.fromisoformat(f["period_start"])).days
        if 80 <= days <= 100 and f["period_start"] >= lo:
            first.setdefault((f["period_start"], f["period_end"]), f)
    n = 0
    for (start, end), f in first.items():
        acc = f["accession"]
        if not con.execute("SELECT 1 FROM filings WHERE accession=?", (acc,)).fetchone():
            con.execute("INSERT INTO filings (accession,ticker,cik,form,filing_date,title,url,mentions_dividend) VALUES (?,?,?,?,?,?,?,0)",
                        (acc, ticker, c["cik"], f["form"] or "10-Q", f["filed"], f"{f['form']} XBRL facts",
                         f"https://www.sec.gov/Archives/edgar/data/{c['cik']}/{acc.replace('-', '')}/{acc}-index.htm"))
        con.execute(
            "INSERT INTO statements (accession,ticker,method,kind,status,amount,currency,unit,quote,grounded,confidence,"
            "period_start,period_end,extractor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'xbrl@companyfacts')",
            (acc, ticker, "xbrl", "regular", "declared", f["value"], "USD", "per_share",
             f"XBRL us-gaap:CommonStockDividendsPerShareDeclared = {f['value']} for {start}..{end} (first filed {f['filed']}, {f['form']})",
             1, 0.9, start, end))
        n += 1
    con.commit()
    return n
