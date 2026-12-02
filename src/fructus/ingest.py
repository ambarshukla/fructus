"""Ingest: list filings in each company's windows, fetch text, screen for dividends, run the rule extractor.

Append-only. A filing already in the database is never fetched or written again: EDGAR submissions are
immutable once accepted, and the archive keeps the bytes we read (archive.py re-verifies them).

Statements are keyed by (accession, extractor, ordinal). `reextract` runs the CURRENT rule version over
filings it has not read yet; the statements an older version produced stay. The next `match` marks them
superseded and carries their links across, company by company, each in one transaction.

Raw text is cached by sec.py; nothing here needs the network except `ingest`.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from . import rules, sec
from .db import Run, connect, migrate, money, rows
from .settings import CODE_VERSION, RULES_VERSION, companies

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
CONTEXT_BEFORE, CONTEXT_AFTER = 700, 900


def wanted(company: dict, f: dict) -> bool:
    if f.get("form") in ("10-Q", "10-K"):
        return True
    if company["form"] == "8-K":
        items = set(filter(None, f["items"].split(",")))
        return not items or bool(items & US_ITEMS)
    if company["market"] == "UK" and f["title"] and UK_NOISE.search(f["title"]):
        return False
    return True


def home_codes() -> dict[int, str]:
    """CIK -> home-market securities code ("7203" for Toyota), for rules.extract's own_code."""
    return {c["cik"]: str(c["home"][0]) for c in companies() if c.get("home")}


def split_kind(kind: str | None) -> tuple[str, str | None]:
    """The extractors' single `kind` mixes the dividend's type with its slot in the year. Stored apart:
    'interim' -> ('regular', 'interim'); 'special' -> ('special', None)."""
    if kind in ("interim", "final"):
        return "regular", kind
    if kind in ("regular", "special", "variable"):
        return kind, None
    return "unknown", None


def store_status(status: str | None) -> str:
    """'forecast' from an extractor means the COMPANY's own forecast; renamed so it can't be confused
    with fructus's projections."""
    return {"forecast": "company_forecast"}.get(status or "mention", status or "mention")


def context_of(text: str, quote: str | None) -> str | None:
    pos = sec.locate(text, quote or "") if text else -1
    return text[max(0, pos - CONTEXT_BEFORE): pos + CONTEXT_AFTER] if pos >= 0 else None


def write_statements(con, *, accession: str, issuer_id: int, known_at, method: str, extractor: str,
                     items: list[dict], text: str, run_id: int | None, grounded: list[bool | None] | None = None) -> int:
    """Insert one reading of a filing by one extractor. Returns the number of NEW rows (0 if this
    extractor already read the filing). Older readings stay in force until the matcher supersedes them
    (matcher.supersede_older_readings)."""
    done = con.execute("INSERT INTO extractions (accession, extractor, n_statements, run_id) VALUES (%s,%s,%s,%s) "
                       "ON CONFLICT DO NOTHING", (accession, extractor, len(items), run_id)).rowcount
    if not done:
        return 0
    for i, d in enumerate(items, 1):
        dtype, slot = split_kind(d.get("kind"))
        con.execute(
            """INSERT INTO statements (issuer_id, method, accession, extractor, ordinal, code_version, known_at, dividend_type,
                   slot, status, amount, currency, unit, ex_date, record_date, pay_date, quote, context, grounded)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (issuer_id, method, accession, extractor, i, CODE_VERSION, known_at, dtype, slot, store_status(d.get("status")),
             money(d.get("amount")), d.get("currency"), d.get("unit"), d.get("ex_date"), d.get("record_date"),
             d.get("pay_date"), d.get("quote"), context_of(text, d.get("quote")),
             grounded[i - 1] if grounded else True))
    # The older reading of this filing is NOT marked superseded here: the matcher does that, per company, in
    # the same transaction as carrying the new reading across, so the site never sees a half re-read company.
    return len(items)


def ingest(tickers: list[str] | None = None, log=print) -> dict:
    con = connect()
    migrate(con, log)
    issuer = {r["ticker"]: r for r in rows(con, "SELECT issuer_id, ticker, cik FROM v_issuers")}
    summary, codes = {}, home_codes()
    with Run(con, "ingest") as run:
        for c in companies():
            if tickers and c["ticker"] not in tickers:
                continue
            iid = issuer[c["ticker"]]["issuer_id"]
            listed = sec.filings(c["cik"], c["form"], c["windows"])
            if c["market"] == "US":
                # periodic reports carry declarations some issuers never put in an 8-K
                for form in ("10-Q", "10-K"):
                    listed += sec.filings(c["cik"], form, c["windows"])
                listed.sort(key=lambda f: f["filing_date"])
            todo = [f for f in listed if wanted(c, f)]
            have = {r["accession"] for r in rows(con, "SELECT accession FROM filings WHERE issuer_id=%s", (iid,))}
            n_new = n_div = n_stmt = 0
            for f in todo:
                if f["accession"] in have:
                    continue
                try:
                    text, digest = sec.filing_text(c["cik"], f["accession"])
                except Exception as e:  # keep going; one bad document shouldn't stop the run
                    log(f"  ! {c['ticker']} {f['accession']}: {e}")
                    continue
                mentions = bool(DIVIDEND_HINT.search(text))
                extracted = [s.as_dict() for s in rules.extract(text, c["market"], codes.get(c["cik"]))] if mentions else []
                raw = sec.submission(c["cik"], f["accession"])   # archived by filing_text on first fetch
                now = datetime.now(timezone.utc)
                con.execute(
                    """INSERT INTO filings (accession, issuer_id, form, filing_date, accepted_at, title, items, url, sha256, n_chars,
                           mentions_dividend, fetched_at, raw_bytes, raw_verified, archived_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (f["accession"], iid, f["form"], f["filing_date"], f["accepted_at"], f["title"] or None, f["items"] or None,
                     f["url"], digest, len(text), mentions, now, len(raw) if raw else None,
                     (sec.sha256(raw) == digest) if raw else None, now if raw else None))
                n_new += 1
                if mentions:
                    n_div += 1
                    n_stmt += write_statements(con, accession=f["accession"], issuer_id=iid, known_at=f["accepted_at"],
                                               method="rule", extractor=RULES_VERSION, items=extracted, text=text, run_id=run.id)
                con.commit()   # one filing = one unit of work
            summary[c["ticker"]] = {"listed": len(listed), "screened": len(todo), "fetched": n_new,
                                    "mention_dividend": n_div, "statements": n_stmt}
            log(f"{c['ticker']:6} listed={len(listed):4} screened={len(todo):4} new={n_new:4} "
                f"dividend_docs={n_div:4} statements={n_stmt:4}")
        run.summary = {"new_filings": sum(s["fetched"] for s in summary.values()),
                       "new_statements": sum(s["statements"] for s in summary.values())}
    return summary


def reextract(log=print) -> int:
    """Run the current rule version over every dividend filing it has not read yet. No network.
    After a change to rules.py this reads everything again; otherwise it does nothing."""
    con = connect()
    todo = rows(con, """SELECT f.accession, f.issuer_id, f.accepted_at, i.cik, i.market FROM filings f JOIN issuers i USING (issuer_id)
                        WHERE f.mentions_dividend AND NOT EXISTS
                          (SELECT 1 FROM extractions x WHERE x.accession=f.accession AND x.extractor=%s)
                        ORDER BY f.accepted_at""", (RULES_VERSION,))
    n, codes = 0, home_codes()
    with Run(con, "reextract") as run:
        for f in todo:
            text, _ = sec.filing_text(f["cik"], f["accession"])
            items = [s.as_dict() for s in rules.extract(text, f["market"], codes.get(f["cik"]))]
            n += write_statements(con, accession=f["accession"], issuer_id=f["issuer_id"], known_at=f["accepted_at"],
                                  method="rule", extractor=RULES_VERSION, items=items, text=text, run_id=run.id)
            con.commit()
        run.summary = {"extractor": RULES_VERSION, "filings": len(todo), "statements": n}
    log(f"reextract: {RULES_VERSION} read {len(todo)} filings, {n} statements")
    return n
