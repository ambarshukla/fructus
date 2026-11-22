"""Ingest: list filings in each company's windows, fetch text, screen for dividends, run the rule extractor.

Idempotent: a filing already in the database is skipped unless --refresh. Raw text is cached by sec.py.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from . import rules, sec
from .db import connect
from .settings import CODE_VERSION, companies

US_ITEMS = {"8.01", "2.02", "7.01"}  # other events, results of operations, Reg FD
# UK filers title their 6-Ks; these titles never carry a dividend declaration.
UK_NOISE = re.compile(
    r"TRANSACTION IN OWN SHARES|DIRECTOR|PDMR|TOTAL VOTING RIGHTS|GRANT OF AWARDS|BLOCK LISTING|"
    r"HOLDING\(?S\)? IN COMPANY|FORM 8\.3|NOTIFICATION OF MAJOR|ISSUE OF|PRICING|NOTES|REDEMPTION|"
    r"PUBLICATION OF (?:PROSPECTUS|SUPPLEMENT|FINAL TERMS)|BOND|DEBT|SECURITIES|COUPON|CAPITAL INSTRUMENT|"
    r"BOARD CHANGE|APPOINTMENT|STATEMENT RE|DIRECTORATE|RESULT OF TENDER|MTN|NEW MATERIAL CONTRACT|EXCHANGE OFFER",
    re.I,
)
DIVIDEND_HINT = re.compile(r"dividend", re.I)


def wanted(company: dict, f: dict) -> bool:
    if f.get("form") in ("10-Q", "10-K"):
        return True
    if company["form"] == "8-K":
        items = set(filter(None, f["items"].split(",")))
        return not items or bool(items & US_ITEMS)
    if company["market"] == "UK" and f["title"] and UK_NOISE.search(f["title"]):
        return False
    return True


def write_rule_statements(con, accession: str, ticker: str, extracted: list) -> int:
    """Replace a filing's rule statements. Each row records the code version that produced it."""
    con.execute("DELETE FROM statements WHERE accession=? AND method='rule'", (accession,))
    for st in extracted:
        d = st.as_dict()
        con.execute(
            "INSERT INTO statements (accession,ticker,method,kind,status,amount,currency,unit,ex_date,record_date,"
            "pay_date,quote,grounded,confidence,extractor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (accession, ticker, "rule", d["kind"], d["status"], d["amount"], d["currency"], d["unit"], d["ex_date"],
             d["record_date"], d["pay_date"], d["quote"], 1, d["confidence"], f"rules@{CODE_VERSION}"))
    return len(extracted)


def ingest(tickers: list[str] | None = None, refresh: bool = False, log=print) -> dict:
    con = connect()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary = {}
    for c in companies():
        if tickers and c["ticker"] not in tickers:
            continue
        listed = sec.filings(c["cik"], c["form"], c["windows"])
        if c["market"] == "US":
            # periodic reports carry declarations some issuers never put in an 8-K
            for form in ("10-Q", "10-K"):
                listed += sec.filings(c["cik"], form, c["windows"])
            listed.sort(key=lambda f: f["filing_date"])
        todo = [f for f in listed if wanted(c, f)]
        have = {r[0] for r in con.execute("SELECT accession FROM filings WHERE ticker=?", (c["ticker"],))}
        n_new = n_div = n_stmt = 0
        for f in todo:
            if f["accession"] in have and not refresh:
                continue
            try:
                text, digest = sec.filing_text(c["cik"], f["accession"])
            except Exception as e:  # keep going; one bad document shouldn't stop the run
                log(f"  ! {c['ticker']} {f['accession']}: {e}")
                continue
            mentions = bool(DIVIDEND_HINT.search(text))
            # extract BEFORE opening the write transaction: on a large annual report this takes seconds,
            # and holding the lock that long blocks the API and a concurrent LLM run
            extracted = rules.extract(text, c["market"]) if mentions else []
            raw = sec.submission(c["cik"], f["accession"])   # archived by filing_text on first fetch
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            con.execute(
                "INSERT OR REPLACE INTO filings (accession,ticker,cik,form,filing_date,accepted_at,title,url,sha256,n_chars,"
                "mentions_dividend,fetched_at,raw_bytes,raw_verified,archived_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f["accession"], c["ticker"], c["cik"], f["form"], f["filing_date"], f["accepted_at"],
                 f["title"] or f["items"], f["url"], digest, len(text), int(mentions), now,
                 len(raw) if raw else None, (int(sec.sha256(raw) == digest) if raw else None), now if raw else None),
            )
            n_new += 1
            if mentions:
                n_div += 1
                n_stmt += write_rule_statements(con, f["accession"], c["ticker"], extracted)
            con.commit()
        summary[c["ticker"]] = {"listed": len(listed), "screened": len(todo), "fetched": n_new,
                                "mention_dividend": n_div, "statements": n_stmt}
        log(f"{c['ticker']:6} listed={len(listed):4} screened={len(todo):4} fetched={n_new:4} "
            f"dividend_docs={n_div:4} statements={n_stmt:4}")
    con.execute("INSERT INTO runs (step, started_at, finished_at, detail) VALUES (?,?,?,?)",
                ("ingest", started, datetime.now(timezone.utc).isoformat(timespec="seconds"), str(summary)))
    con.commit()
    return summary


def reparse(log=print) -> int:
    """Re-run the rule extractor over cached text (after improving rules). No network."""
    con = connect()
    cos = {c["ticker"]: c for c in companies()}
    n = 0
    # commit per filing: one long transaction would lock out a concurrent ingest or LLM run
    for f in con.execute("SELECT accession, ticker, cik FROM filings WHERE mentions_dividend=1").fetchall():
        text, _ = sec.filing_text(f["cik"], f["accession"])
        extracted = rules.extract(text, cos[f["ticker"]]["market"])
        n += write_rule_statements(con, f["accession"], f["ticker"], extracted)
        con.commit()
    log(f"reparsed: {n} rule statements")
    from .llm import rereview
    rereview(con, log)
    return n
