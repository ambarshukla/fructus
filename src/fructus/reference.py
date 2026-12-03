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

Each issuer has one primary security, its US line (for a foreign issuer, the ADR), and, for a
foreign issuer, its home-market ordinary share (`home:` in companies.yaml). They are different
instruments with different share-class FIGIs: nothing in FIGI links an ADR to its ordinary share,
so the link here is the issuer they share.

OpenFIGI's mapping leaves out unlisted and delisted equities unless a job asks for them. A security
not found on the first pass is asked for again with `includeUnlistedEquities`; one still not found is
recorded as `not_found`, not treated as an error: the page shows it.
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
MAX_ATTEMPTS = 4


def sync_issuers(con, log=print) -> dict:
    """Insert issuers, primary securities and splits from companies.yaml. Idempotent."""
    n_new = n_split = 0
    for c in companies(include_retired=True):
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
        # retired from the site (D-038): kept in the tables, left out of v_issuers; clearing `retired` brings it back
        con.execute("""UPDATE issuers SET retired_at = CASE WHEN %s THEN COALESCE(retired_at, now()) END
                       WHERE issuer_id = %s AND (retired_at IS NULL) = %s""", (bool(c.get("retired")), issuer_id, bool(c.get("retired"))))
        con.execute("""INSERT INTO securities (issuer_id, ticker, exch_code, is_primary) VALUES (%s, %s, 'US', true)
                       ON CONFLICT (ticker, exch_code) DO NOTHING""", (issuer_id, c["ticker"]))
        if c.get("home"):   # the home-market ordinary share of an issuer followed through its ADR
            con.execute("""INSERT INTO securities (issuer_id, ticker, exch_code, is_primary) VALUES (%s, %s, %s, false)
                           ON CONFLICT (ticker, exch_code) DO NOTHING""", (issuer_id, str(c["home"][0]), c["home"][1]))
        for sp in c.get("splits", []) or []:
            cur = con.execute("""INSERT INTO splits (issuer_id, effective_date, ratio, source, source_accession)
                                 VALUES (%s, %s, %s, 'config', %s) ON CONFLICT (issuer_id, effective_date) DO NOTHING""",
                              (issuer_id, str(sp["date"]), sp["ratio"], sp.get("accession")))
            n_split += cur.rowcount
    con.commit()
    log(f"reference: {len(companies())} companies in config, {n_new} new issuers, {n_split} new splits")
    return {"new_issuers": n_new, "new_splits": n_split}


def _wait_seconds(status: int, headers, attempt: int) -> float:
    """How long to wait before the next request. On HTTP 429 OpenFIGI says so in `retry-after`
    (seconds); otherwise, if `ratelimit-remaining` shows the window used up, wait for `ratelimit-reset`.
    A missing header falls back to a growing pause."""
    def num(h: str) -> float | None:
        try:
            return float(headers[h])
        except (KeyError, ValueError):
            return None
    if status == 429:
        return (num("retry-after") or 15 * (attempt + 1)) + 1
    if num("ratelimit-remaining") == 0:
        return (num("ratelimit-reset") or 60) + 1
    return 0


def _post(jobs: list[dict], sleep=time.sleep) -> list[dict]:
    headers = {"Content-Type": "application/json"}
    if os.environ.get("OPENFIGI_API_KEY"):
        headers["X-OPENFIGI-APIKEY"] = os.environ["OPENFIGI_API_KEY"]
    for attempt in range(MAX_ATTEMPTS):
        r = httpx.post(OPENFIGI_URL, json=jobs, headers=headers, timeout=30)
        wait = _wait_seconds(r.status_code, r.headers, attempt)
        if r.status_code == 429:
            sleep(wait)
            continue
        r.raise_for_status()
        if wait:   # this answer used the window's last request: pause before the caller sends another
            sleep(wait)
        return r.json()
    raise RuntimeError("OpenFIGI kept answering 429 (rate limit)")


def pick(matches: list[dict], exch_code: str = "US") -> tuple[dict | None, str]:
    """Choose the instrument from OpenFIGI's matches for a ticker on one exchange code. Equity only;
    prefer the line on that code (for US, LN, JT … that is the country's composite line).
    More than one distinct instrument left = ambiguous."""
    eq = [m for m in matches if m.get("marketSector") == "Equity"]
    if not eq:
        return None, "not_found"
    same = [m for m in eq if m.get("exchCode") == exch_code] or eq
    distinct = {m.get("compositeFIGI") or m["figi"] for m in same}
    return same[0], "mapped" if len(distinct) == 1 else "ambiguous"


def _lookup(chunk: list[dict], unlisted: bool, post) -> list[tuple[dict | None, str]]:
    jobs = [{"idType": "TICKER", "idValue": s["ticker"], "exchCode": s["exch_code"]} for s in chunk]
    if unlisted:
        for j in jobs:
            j["includeUnlistedEquities"] = True
    return [pick(a.get("data") or [], s["exch_code"]) for s, a in zip(chunk, post(jobs), strict=True)]


def map_figis(con, refresh: bool = False, log=print, post=_post, pause: float = SECONDS_BETWEEN_REQUESTS) -> dict:
    """Look up FIGIs for securities never looked up or last found `not_found` (all of them, with refresh).
    Listed instruments first; whatever is not found is asked for again, unlisted ones included."""
    todo = rows(con, "SELECT security_id, ticker, exch_code FROM securities"
                + ("" if refresh else " WHERE figi_checked_at IS NULL OR figi_status = 'not_found'")
                + " ORDER BY ticker, exch_code")
    tally = {"mapped": 0, "not_found": 0, "ambiguous": 0}
    for i in range(0, len(todo), JOBS_PER_REQUEST):
        chunk = todo[i:i + JOBS_PER_REQUEST]
        if i:
            time.sleep(pause)
        found = _lookup(chunk, False, post)
        retry = [k for k, (_, st) in enumerate(found) if st == "not_found"]
        if retry:
            time.sleep(pause)
            for k, res in zip(retry, _lookup([chunk[k] for k in retry], True, post), strict=True):
                found[k] = res
        now = datetime.now(timezone.utc)
        for s, (m, status) in zip(chunk, found, strict=True):
            tally[status] += 1
            con.execute("""UPDATE securities SET figi=%s, composite_figi=%s, share_class_figi=%s, security_type=%s,
                              figi_name=%s, figi_status=%s, figi_checked_at=%s WHERE security_id=%s""",
                        (m and m["figi"], m and m.get("compositeFIGI"), m and m.get("shareClassFIGI"),
                         m and (m.get("securityType2") or m.get("securityType")), m and m.get("name"), status, now, s["security_id"]))
            log(f"  figi {s['ticker']:6} {s['exch_code']} {status:9} {m and m['figi'] or ''} {m and m.get('securityType') or ''}")
        con.commit()
    log(f"figi: {tally}")
    return tally


def run(refresh: bool = False, log=print) -> None:
    con = connect()
    migrate(con, log)
    sync_issuers(con, log)
    map_figis(con, refresh, log)
