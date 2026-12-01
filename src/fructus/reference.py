"""Reference data: issuers, their securities (identified by FIGI), and share splits.

Issuers are keyed on the SEC CIK, which never changes; the ticker is an attribute of a security
(tickers do change: FB became META). `config/companies.yaml` is the source for which companies are
tracked; this module makes the database agree with it, adding what is new and never removing
anything (a company dropped from the config keeps its history).

FIGI (Financial Instrument Global Identifier) comes from the free OpenFIGI mapping API. CIK
identifies the issuer; FIGI identifies the instrument, which matters here because most of the
foreign issuers are followed through their US ADRs, a different instrument from the home-market
ordinary share the dividend is declared on. Three levels are stored: the listing FIGI, the
composite (country-level) FIGI and the share-class FIGI.

A ticker OpenFIGI cannot map is recorded as `not_found`, not treated as an error: the page shows it.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import httpx

from .db import connect, migrate, rows
from .settings import companies

OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"
JOBS_PER_REQUEST = 10          # the keyless limit (100 with a key)
SECONDS_BETWEEN_REQUESTS = 3   # keyless: 25 requests a minute; stay well under it


def sync_issuers(con, log=print) -> dict:
    """Insert issuers, primary securities and splits from companies.yaml. Idempotent."""
    n_new = n_split = 0
    for c in companies():
        r = con.execute(
            """INSERT INTO issuers (cik, name, market, filer_form, look_for, windows, match_window_days)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (cik) DO UPDATE SET name=EXCLUDED.name, look_for=EXCLUDED.look_for, windows=EXCLUDED.windows,
                   match_window_days=EXCLUDED.match_window_days, updated_at=now()
                 WHERE (issuers.name, issuers.look_for, issuers.windows, issuers.match_window_days)
                       IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.look_for, EXCLUDED.windows, EXCLUDED.match_window_days)
               RETURNING issuer_id, (xmax = 0) AS inserted""",
            (c["cik"], c["name"], c["market"], c["form"], c.get("look_for"),
             json.dumps([[str(a), str(b)] for a, b in c["windows"]]), c.get("match_window_days"))).fetchone()
        issuer_id = r["issuer_id"] if r else con.execute("SELECT issuer_id FROM issuers WHERE cik=%s", (c["cik"],)).fetchone()["issuer_id"]
        n_new += bool(r and r["inserted"])
        con.execute("""INSERT INTO securities (issuer_id, ticker, exch_code, is_primary) VALUES (%s, %s, 'US', true)
                       ON CONFLICT (ticker, exch_code) DO NOTHING""", (issuer_id, c["ticker"]))
        for sp in c.get("splits", []) or []:
            cur = con.execute("""INSERT INTO splits (issuer_id, effective_date, ratio, source, source_accession)
                                 VALUES (%s, %s, %s, 'config', %s) ON CONFLICT (issuer_id, effective_date) DO NOTHING""",
                              (issuer_id, str(sp["date"]), sp["ratio"], sp.get("accession")))
            n_split += cur.rowcount
    con.commit()
    log(f"reference: {len(companies())} companies in config, {n_new} new issuers, {n_split} new splits")
    return {"new_issuers": n_new, "new_splits": n_split}


def _post(jobs: list[dict]) -> list[dict]:
    headers = {"Content-Type": "application/json"}
    if os.environ.get("OPENFIGI_API_KEY"):
        headers["X-OPENFIGI-APIKEY"] = os.environ["OPENFIGI_API_KEY"]
    for attempt in range(3):
        r = httpx.post(OPENFIGI_URL, json=jobs, headers=headers, timeout=30)
        if r.status_code == 429:   # rate limited: wait for the window to roll over, then retry
            time.sleep(15 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("OpenFIGI kept answering 429 (rate limit)")


def pick(matches: list[dict]) -> tuple[dict | None, str]:
    """Choose the instrument from OpenFIGI's matches for a US ticker. Equity only; prefer the
    composite-level line (exchCode 'US'). More than one distinct instrument left = ambiguous."""
    eq = [m for m in matches if m.get("marketSector") == "Equity"]
    if not eq:
        return None, "not_found"
    us = [m for m in eq if m.get("exchCode") == "US"] or eq
    distinct = {m.get("compositeFIGI") or m["figi"] for m in us}
    return us[0], "mapped" if len(distinct) == 1 else "ambiguous"


def map_figis(con, refresh: bool = False, log=print) -> dict:
    """Look up FIGIs for primary securities not looked up yet (or all, with refresh)."""
    todo = rows(con, "SELECT security_id, ticker, exch_code FROM securities WHERE is_primary"
                + ("" if refresh else " AND figi_checked_at IS NULL") + " ORDER BY ticker")
    tally = {"mapped": 0, "not_found": 0, "ambiguous": 0}
    for i in range(0, len(todo), JOBS_PER_REQUEST):
        chunk = todo[i:i + JOBS_PER_REQUEST]
        if i:
            time.sleep(SECONDS_BETWEEN_REQUESTS)
        answers = _post([{"idType": "TICKER", "idValue": s["ticker"], "exchCode": s["exch_code"]} for s in chunk])
        now = datetime.now(timezone.utc)
        for s, a in zip(chunk, answers, strict=True):
            m, status = pick(a.get("data") or [])
            tally[status] += 1
            con.execute("""UPDATE securities SET figi=%s, composite_figi=%s, share_class_figi=%s, security_type=%s,
                              figi_name=%s, figi_status=%s, figi_checked_at=%s WHERE security_id=%s""",
                        (m and m["figi"], m and m.get("compositeFIGI"), m and m.get("shareClassFIGI"),
                         m and (m.get("securityType2") or m.get("securityType")), m and m.get("name"), status, now, s["security_id"]))
            log(f"  figi {s['ticker']:6} {status:9} {m and m['figi'] or ''} {m and m.get('securityType') or ''}")
        con.commit()
    log(f"figi: {tally}")
    return tally


def run(refresh: bool = False, log=print) -> None:
    con = connect()
    migrate(con, log)
    sync_issuers(con, log)
    map_figis(con, refresh, log)
