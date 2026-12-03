"""FastAPI app: JSON API + static pages.

Run:  .venv/Scripts/python.exe -m uvicorn fructus.app:app --app-dir src --port 8077
Pages: /docs is the site's own guide (how it works, markets). The API reference FastAPI generates from the type hints
below lives at /docs/api (moved off /docs so the guide could have that address).

The app reads Postgres through the read views (v_events, v_versions, v_statements, v_issuers, v_checks).
Its only write is a review decision: it appends the decision, then runs the matcher for that one
company, exactly as the pipeline would.

Where the raw archive is not present (the hosted copy: the archive stays on the machine that runs the
pipeline), filing pages show the stored context around each quote and link to the document on sec.gov.
"""

from __future__ import annotations

import re
import secrets
import statistics
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import sec
from .db import connect, one, rows
from .settings import ARCHIVE_ENABLED, RAW_DIR, REVIEW_KEY, companies, markets

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="fructus", description="Dividend lifecycles from primary filings", docs_url="/docs/api", redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@contextmanager
def db():
    """One connection per request, closed afterwards (read-only requests never commit anything)."""
    con = connect()
    try:
        yield con
    finally:
        con.close()


def have_archive() -> bool:
    return ARCHIVE_ENABLED and RAW_DIR.exists()


PAGES = {"/": "explorer.html", "/review": "review.html", "/calendar": "calendar.html", "/forecasts": "forecasts.html",
         "/docs": "docs.html"}
for _path, _file in PAGES.items():
    app.add_api_route(_path, (lambda f=_file: FileResponse(STATIC / f)), include_in_schema=False)

# Overview and Markets were merged into /docs (D-035); old links and bookmarks still land in the right place
OLD_PAGES = {"/overview": "/docs", "/markets": "/docs#markets"}
for _path, _target in OLD_PAGES.items():
    app.add_api_route(_path, (lambda t=_target: RedirectResponse(t, status_code=301)), include_in_schema=False)


@app.get("/company/{ticker}", include_in_schema=False)
def company_page(ticker: str):
    return FileResponse(STATIC / "company.html")


@app.get("/filing/{accession}", include_in_schema=False)
def filing_page(accession: str):
    return FileResponse(STATIC / "filing.html")


@app.get("/health")
def health() -> dict:
    """Liveness for the deploy script and the proxy: the database answers and the schema is there."""
    with db() as con:
        return {"ok": True, "events": one(con, "SELECT COUNT(*) FROM events"),
                "migrations": [r["version"] for r in rows(con, "SELECT version FROM schema_migrations ORDER BY version")]}


# ---------------------------------------------------------------- source documents

def _filing(con, accession: str) -> dict:
    f = rows(con, "SELECT f.*, i.ticker, i.cik FROM filings f JOIN v_issuers i USING (issuer_id) WHERE accession=%s", (accession,))
    if not f:
        raise HTTPException(404, "unknown filing")
    return f[0]


@app.get("/api/filings/{accession}")
def filing_detail(accession: str) -> dict:
    """Filing metadata, every statement extracted from it, and a passage of text around each statement's
    quote, so a reviewer sees the words in context."""
    with db() as con:
        f = _filing(con, accession)
        sts = rows(con, """SELECT s.*, COALESCE(s.slot, s.dividend_type) AS kind,
                                  CASE s.status WHEN 'company_forecast' THEN 'forecast' ELSE s.status END AS status,
                                  (SELECT v.event_id FROM event_versions v WHERE v.statement_id = s.statement_id AND v.change <> 'retracted'
                                     AND NOT EXISTS (SELECT 1 FROM event_versions r WHERE r.event_id=v.event_id AND r.statement_id=v.statement_id
                                                     AND r.change='retracted' AND r.seq > v.seq) LIMIT 1) AS event_id,
                                  m.outcome AS match_outcome, m.rule AS match_rule
                           FROM statements s LEFT JOIN match_log m USING (statement_id)
                           WHERE s.accession=%s ORDER BY s.method, s.superseded_at NULLS FIRST, s.ordinal""", (accession,))
    raw = sec.submission(f["cik"], accession) if have_archive() else None
    text = sec.filing_text(f["cik"], accession)[0] if raw is not None else ""
    for s in sts:
        s["id"] = s["statement_id"]
        pos = sec.locate(text, s["quote"]) if text else -1
        if pos >= 0:
            s["passage"], s["passage_start"] = text[max(0, pos - 700): pos + 900], max(0, pos - 700)
        else:
            s["passage"], s["passage_start"] = s["context"], None
    sec_folder = f"https://www.sec.gov/Archives/edgar/data/{f['cik']}/{accession.replace('-', '')}/"
    docs = [{k: d[k] for k in ("sequence", "type", "filename", "description")} | {"chars": len(d["body"])}
            for d in sec.documents(raw)] if raw else []
    events = sorted({s["event_id"] for s in sts if s["event_id"]})
    lineage = {
        "source_url": sec.submission_url(f["cik"], accession),
        "accepted_at": f["accepted_at"], "fetched_at": f["fetched_at"],
        "archive": {"path": str(sec.raw_path(f["cik"], accession).relative_to(sec.RAW_DIR.parent.parent)).replace("\\", "/"),
                    "present": raw is not None, "bytes": f["raw_bytes"],
                    "verified": None if f["raw_verified"] is None else int(f["raw_verified"]), "archived_at": f["archived_at"],
                    "hosted": not have_archive()},
        "sha256": f["sha256"], "text": {"chars": f["n_chars"] or len(text)},
        "extractors": sorted({s["extractor"] for s in sts}),
        "statements": len(sts), "statements_used": sum(1 for s in sts if s["event_id"]), "events": events,
    }
    return {"filing": f, "statements": sts, "text_chars": len(text), "sec_index": f"{sec_folder}{accession}-index.htm",
            "has_original": bool(f["url"]), "documents": docs, "primary": f["url"].rsplit("/", 1)[-1], "lineage": lineage}


@app.get("/api/filings/{accession}/verify")
def verify_filing(accession: str) -> dict:
    """Recompute the SHA-256 of the archived raw submission and compare it with the hash recorded at
    first read. Proves the archive is the document the extractors saw."""
    with db() as con:
        f = _filing(con, accession)
    raw = sec.submission(f["cik"], accession) if have_archive() else None
    if raw is None:
        return {"archived": False, "match": None, "recorded": f["sha256"]}
    now = sec.sha256(raw)
    return {"archived": True, "match": now == f["sha256"], "recorded": f["sha256"], "computed": now, "bytes": len(raw),
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


@app.get("/filings/{accession}/raw", include_in_schema=False)
def filing_raw(accession: str):
    """Download the archived complete submission, exactly as SEC served it (gzip)."""
    with db() as con:
        f = _filing(con, accession)
    p = sec.raw_path(f["cik"], accession)
    if not p.exists():
        return RedirectResponse(sec.submission_url(f["cik"], accession))
    return FileResponse(p, media_type="application/gzip", filename=f"{accession}.txt.gz")


_IMG = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".png": "image/png"}
_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; font-src data:"


@app.get("/filings/{accession}/doc/{filename}", include_in_schema=False)
def filing_document(accession: str, filename: str):
    """One document from the archived submission, for a sandboxed iframe (see v1 notes in DECISIONS D-015)."""
    import html as _html
    with db() as con:
        f = _filing(con, accession)
    raw = sec.submission(f["cik"], accession) if have_archive() else None
    if raw is None:
        raise HTTPException(404, "not archived here")
    doc = next((d for d in sec.documents(raw) if d["filename"].lower() == filename.lower()), None)
    if doc is None:
        raise HTTPException(404, "no such document in this filing")
    ext = Path(filename).suffix.lower()
    if ext in _IMG:
        return Response(sec.uudecode(doc["body"]), media_type=_IMG[ext], headers={"Cache-Control": "max-age=86400"})
    body = doc["body"]
    if ext in (".htm", ".html") or re.search(r"(?i)<html|<body|<div|<p[ >]", body[:5000]):
        base = f'<base href="/filings/{accession}/doc/">'
        body = re.sub(r"(?i)<head[^>]*>", lambda m: m.group(0) + base, body, count=1) if re.search(r"(?i)<head", body) else base + body
    else:
        body = f"<pre style='white-space:pre-wrap;font:13px monospace'>{_html.escape(body)}</pre>"
    return HTMLResponse(body, headers={"Content-Security-Policy": _CSP, "X-Content-Type-Options": "nosniff"})


@app.get("/api/filings/{accession}/text", response_class=PlainTextResponse)
def filing_text(accession: str) -> str:
    """The full plain text extracted from the filing: exactly what the extractors read (archive only)."""
    with db() as con:
        f = _filing(con, accession)
    if not have_archive() or sec.submission(f["cik"], accession) is None:
        raise HTTPException(404, "the full text is kept with the raw archive, which is not on this server; "
                                 "the passages around each statement are shown on the Extracted tab")
    return sec.filing_text(f["cik"], accession)[0]


@app.get("/filings/{accession}/original", include_in_schema=False)
def filing_original(accession: str):
    """The primary document as filed, for a sandboxed frame: from the archive when present, otherwise
    fetched once from SEC (identified by SEC_USER_AGENT, rate-limited) and cached."""
    with db() as con:
        f = _filing(con, accession)
    if have_archive() and sec.raw_path(f["cik"], accession).exists():
        return RedirectResponse(f"/filings/{accession}/doc/{f['url'].rsplit('/', 1)[-1]}")
    raw = sec.primary_document(f["cik"], accession, f["url"])
    folder = f["url"].rsplit("/", 1)[0] + "/"
    body = raw.decode("utf-8", errors="replace")
    if f["url"].lower().endswith(".txt"):
        import html as _html
        body = f"<pre style='white-space:pre-wrap;font:13px monospace'>{_html.escape(body)}</pre>"
    base = f'<base href="{folder}">'
    body = re.sub(r"(?i)<head[^>]*>", lambda m: m.group(0) + base, body, count=1) if re.search(r"(?i)<head", body) else base + body
    csp = "default-src 'none'; img-src https://www.sec.gov data:; style-src 'unsafe-inline'; font-src data:"
    return HTMLResponse(body, headers={"Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- predictions

def _latest_run(con, step: str) -> int | None:
    return one(con, "SELECT MAX(run_id) FROM runs WHERE step=%s AND status='ok'", (step,))


PROJ_SELECT = """SELECT p.projection_id AS id, p.*, p.series AS cls, i.ticker, i.market, s.outcome, s.actual_amount, s.actual_anchor,
                        s.actual_status, s.actual_event_id, s.ape, s.days_err, s.amount_in_range, s.date_in_range
                 FROM projections p JOIN v_issuers i USING (issuer_id)
                 LEFT JOIN LATERAL (SELECT * FROM projection_scores x WHERE x.projection_id = p.projection_id
                                    ORDER BY x.run_id DESC LIMIT 1) s ON true"""


def _proj(r: dict) -> dict:
    r["outcome"] = r.get("outcome") or "open"
    return r


@app.get("/api/projections/{ticker}")
def projections(ticker: str) -> dict:
    """Latest live projections for a company (chosen model plus the alternatives), its risk scorecard,
    and how the chosen model has scored for this company in the latest backtest."""
    t = ticker.upper()
    with db() as con:
        iid = one(con, "SELECT issuer_id FROM v_issuers WHERE ticker=%s", (t,))
        if iid is None:
            raise HTTPException(404, "unknown ticker")
        last = one(con, "SELECT MAX(made_at) FROM projections WHERE mode='live' AND issuer_id=%s", (iid,))
        # current only if the latest projection day included this company: when the model stops projecting it
        # (Boeing, once its preferred-stock rows were withdrawn), its older projections are history, not "next"
        latest_day = one(con, "SELECT MAX(made_at) FROM projections WHERE mode='live'")
        current = last is not None and last == latest_day
        ps = [_proj(r) for r in rows(con, PROJ_SELECT + " WHERE p.mode='live' AND p.issuer_id=%s AND p.made_at=%s "
                                     "ORDER BY p.series, p.horizon, p.chosen DESC, p.model", (iid, last))] if current else []
        pr = _latest_run(con, "predict")
        risk = rows(con, "SELECT * FROM risk_scores WHERE mode='live' AND issuer_id=%s AND run_id=%s", (iid, pr))
        bt = rows(con, PROJ_SELECT + " WHERE p.mode='backtest' AND p.chosen AND p.issuer_id=%s AND p.run_id=%s", (iid, pr))
        ledger = [_proj(r) for r in rows(con, PROJ_SELECT + """ WHERE p.mode='live' AND p.chosen AND p.issuer_id=%s AND p.made_at<%s
                                                               ORDER BY p.made_at DESC, p.horizon LIMIT 40""", (iid, last or "9999-12-31"))]
    sc = [r for r in bt if r["outcome"] == "scored" and r["ape"] is not None]
    track = {"n": len(sc), "median_ape": statistics.median([r["ape"] for r in sc]) if sc else None,
             "median_abs_days": statistics.median([abs(r["days_err"]) for r in sc]) if sc else None,
             "amount_coverage": sum(bool(r["amount_in_range"]) for r in sc) / len(sc) if sc else None,
             "date_coverage": sum(bool(r["date_in_range"]) for r in sc) / len(sc) if sc else None,
             "missed": sum(1 for r in bt if r["outcome"] in ("cancelled", "suspended"))}
    return {"made_at": last if current else latest_day, "projections": ps, "risk": risk[0] if risk else None, "track_record": track, "ledger": ledger}


@app.get("/api/forecasts")
def forecasts_summary() -> dict:
    """The scoreboard: latest backtest summary, the history of runs, the risk backtest, and the live ledger."""
    with db() as con:
        runs_ = rows(con, """SELECT r.run_id AS id, r.finished_at AS run_at, r.code_version, e.summary
                             FROM runs r JOIN eval_summaries e USING (run_id) ORDER BY r.run_id""")
        pr = _latest_run(con, "predict")
        risk_bt = rows(con, """SELECT i.ticker, r.as_of, r.score, r.level, r.adverse_12m, r.adverse_detail FROM risk_scores r
                               JOIN v_issuers i USING (issuer_id) WHERE r.mode='backtest' AND r.run_id=%s ORDER BY i.ticker, r.as_of""", (pr,))
        risk_live = rows(con, """SELECT i.ticker, r.score, r.level, r.details FROM risk_scores r JOIN v_issuers i USING (issuer_id)
                                 WHERE r.mode='live' AND r.run_id=%s ORDER BY r.score DESC""", (pr,))
        ledger = rows(con, f"SELECT COALESCE(outcome, 'open') AS outcome, COUNT(*) AS n FROM ({PROJ_SELECT} WHERE p.mode='live' AND p.chosen) x "
                           "GROUP BY 1")
    latest = runs_[-1] if runs_ else None
    history = [{"id": r["id"], "run_at": r["run_at"], "code_version": r["code_version"], **(r["summary"].get("headline") or {}),
                "risk": r["summary"].get("risk")} for r in runs_]
    by_ticker: dict[str, list] = {}
    for r in risk_bt:
        by_ticker.setdefault(r["ticker"], []).append(r)
    adverse = []
    for t_, rs in by_ticker.items():
        seen = set()
        for r in rs:
            for part in (r["adverse_detail"] or "").split("; "):
                if part and part not in seen:
                    seen.add(part)
                    when = part.split(":")[0]
                    before = [x for x in rs if x["as_of"] < when]
                    prior = before[-1] if before else None
                    adverse.append({"ticker": t_, "event": part, "level_before": prior["level"] if prior else None,
                                    "score_before": prior["score"] if prior else None, "as_of_before": prior["as_of"] if prior else None})
    return {"latest": latest, "history": history, "risk_live": risk_live, "adverse": sorted(adverse, key=lambda a: a["event"]),
            "ledger": ledger}


@app.get("/api/forecasts/backtest")
def backtest_rows(ticker: str | None = None, market: str | None = None, chosen_only: bool = True, limit: int = 300) -> list[dict]:
    """Individual backtest forecasts from the latest run, with their outcome and reasons, newest first."""
    with db() as con:
        q, args = PROJ_SELECT + " WHERE p.mode='backtest' AND p.run_id=%s AND s.outcome IS NOT NULL", [_latest_run(con, "predict")]
        if chosen_only:
            q += " AND p.chosen"
        if ticker:
            q, args = q + " AND i.ticker=%s", args + [ticker.upper()]
        if market:
            q, args = q + " AND i.market=%s", args + [market]
        q += " ORDER BY p.made_at DESC, i.ticker, p.horizon LIMIT %s"
        return rows(con, q, tuple(args + [min(limit, 2000)]))


# ---------------------------------------------------------------- calendar

@app.get("/api/calendar")
def calendar(month: str, market: str | None = None) -> list[dict]:
    """Every dated milestone (announced, ex, record, pay) falling in a month (YYYY-MM), across companies,
    plus the latest live projections (chosen model)."""
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise HTTPException(422, "month must be YYYY-MM")
    lo = f"{month}-01"
    with db() as con:
        evs = rows(con, """SELECT e.*, i.name, EXISTS (SELECT 1 FROM event_versions v JOIN statements s USING (statement_id)
                                                       WHERE v.event_id=e.id AND s.method='xbrl') AS has_xbrl
                           FROM v_events e JOIN v_issuers i USING (issuer_id)
                           WHERE %(lo)s::date IN (date_trunc('month', e.ex_date), date_trunc('month', e.record_date),
                                                  date_trunc('month', e.pay_date), date_trunc('month', e.first_seen))""", {"lo": lo})
        last = one(con, "SELECT MAX(made_at) FROM projections WHERE mode='live'")
        proj = rows(con, PROJ_SELECT + " WHERE p.mode='live' AND p.chosen AND p.made_at=%s AND date_trunc('month', p.anchor_date)=%s::date",
                    (last, lo)) if last else []
        names = {r["ticker"]: r["name"] for r in rows(con, "SELECT ticker, name FROM v_issuers")}
    out = []
    for e in evs:
        if market and e["market"] != market:
            continue
        for what, d in (("announced", e["first_seen"]), ("ex", e["ex_date"]), ("record", e["record_date"]), ("pay", e["pay_date"])):
            if d and d[:7] == month:
                out.append({"date": d, "what": what, "derived": what == "ex" and bool(e["ex_date_derived"]),
                            "ticker": e["ticker"], "name": e["name"], "market": e["market"], "event_id": e["id"],
                            "kind": e["kind"], "status": e["status"], "amount": e["amount"], "currency": e["currency"]})
    for p in proj:
        if market and p["market"] != market:
            continue
        out.append({"date": p["anchor_date"], "what": "projected", "derived": False, "ticker": p["ticker"], "name": names.get(p["ticker"]),
                    "market": p["market"], "event_id": None, "kind": "regular", "status": "projected", "amount": p["amount"],
                    "currency": p["currency"], "window": f"{p['anchor_lo']}..{p['anchor_hi']}", "anchor_type": p["anchor_type"]})
    order = ["announced", "ex", "record", "pay", "projected"]
    return sorted(out, key=lambda x: (x["date"], x["ticker"], order.index(x["what"])))


# ---------------------------------------------------------------- companies and events

def _company(con, ticker: str) -> dict:
    c = rows(con, "SELECT * FROM v_issuers WHERE ticker=%s", (ticker.upper(),))
    if not c:
        raise HTTPException(404, "unknown ticker")
    c = c[0]
    c["form"] = c["filer_form"]
    c["splits"] = [{"date": s["effective_date"], "ratio": s["ratio"], "source": s["source"]}
                   for s in rows(con, "SELECT * FROM splits WHERE issuer_id=%s ORDER BY effective_date", (c["issuer_id"],))]
    # every listing: the primary (US line or ADR) first, then the home-market ordinary share
    c["listings"] = rows(con, """SELECT ticker, exch_code, is_primary, figi, composite_figi, share_class_figi, security_type, figi_status
                                 FROM securities WHERE issuer_id=%s ORDER BY is_primary DESC, exch_code""", (c["issuer_id"],))
    c["coverage_note"] = _coverage_note(c["ticker"])
    return c


def _coverage_note(ticker: str) -> str | None:
    """What the SEC filings do and don't carry for this company, written by hand in companies.yaml (`coverage_note`)
    from the reconciliation of 2 Dec 2026 (decision D-030). Read from the config, not the database: it is editorial."""
    return next((c.get("coverage_note") for c in companies() if c["ticker"] == ticker), None)


@app.get("/api/companies")
def list_companies() -> list[dict]:
    with db() as con:
        cos = rows(con, "SELECT * FROM v_issuers ORDER BY market <> 'US', market, ticker")
        stats = {r["ticker"]: r for r in rows(con, """
            SELECT ticker, COUNT(*) AS events, COUNT(*) FILTER (WHERE dividend_type='special') AS specials,
                   COUNT(*) FILTER (WHERE status='cancelled') AS cancelled,
                   MIN(COALESCE(pay_date, record_date, first_seen)) AS first_date, MAX(COALESCE(pay_date, record_date, first_seen)) AS last_date
            FROM v_events GROUP BY ticker""")}
        susp = {r["issuer_id"]: r["n"] for r in rows(con, "SELECT issuer_id, COUNT(*) AS n FROM policy_actions WHERE withdrawn_at IS NULL GROUP BY 1")}
        docs = {r["issuer_id"]: r for r in rows(con, """SELECT issuer_id, COUNT(*) AS filings, COUNT(*) FILTER (WHERE mentions_dividend)
                                                       AS dividend_filings FROM filings GROUP BY 1""")}
        warns = {r["ticker"]: r["n"] for r in rows(con, "SELECT ticker, COUNT(*) AS n FROM v_checks WHERE result IN ('warn','fail') GROUP BY 1")}
        review = {r["issuer_id"]: r["n"] for r in rows(con, """SELECT issuer_id, COUNT(*) AS n FROM review_items r WHERE superseded_at IS NULL
                                                             AND NOT EXISTS (SELECT 1 FROM review_decisions d WHERE d.review_id=r.review_id) GROUP BY 1""")}
        latest = {}
        for r in rows(con, """SELECT ticker, amount, currency, kind, pay_date, quarter_end FROM v_events WHERE amount IS NOT NULL
                              AND dividend_type IN ('regular','variable','unknown') AND status IN ('paid','declared')
                              ORDER BY COALESCE(pay_date, record_date, quarter_end, first_seen)"""):   # undated (XBRL-only) by its quarter
            latest[r["ticker"]] = r
    out = []
    for c in cos:
        t = c["ticker"]
        s = {k: v for k, v in (stats.get(t) or {}).items() if k != "ticker"}
        out.append({"ticker": t, "name": c["name"], "market": c["market"], "form": c["filer_form"], "cik": c["cik"],
                    "look_for": c["look_for"], "windows": c["windows"], "figi": c["figi"], "security_type": c["security_type"],
                    **s, "suspended": susp.get(c["issuer_id"], 0),
                    **{k: v for k, v in (docs.get(c["issuer_id"]) or {}).items() if k != "issuer_id"},
                    "issues": warns.get(t, 0), "review_open": review.get(c["issuer_id"], 0), "latest": latest.get(t)})
    return out


VERSIONS_SQL = """
    SELECT v.event_id, v.seq, v.known_at, v.known_at_ts, v.change, v.change_type, v.match_rule, v.match_score, v.linked_by,
           s.statement_id, s.method, COALESCE(s.slot, s.dividend_type) AS kind,
           CASE s.status WHEN 'company_forecast' THEN 'forecast' ELSE s.status END AS status, s.amount, s.currency,
           s.ex_date, s.record_date, s.pay_date, s.quote, s.extractor, s.superseded_at,
           COALESCE(s.accession, x.accession) AS accession, f.form, COALESCE(f.url, '') AS url, f.title
    FROM v_versions v JOIN statements s USING (statement_id) LEFT JOIN filings f ON f.accession = s.accession
    LEFT JOIN xbrl_facts x ON x.fact_id = s.fact_id
    JOIN events e USING (event_id) WHERE e.issuer_id=%s AND s.superseded_at IS NULL ORDER BY v.event_id, v.seq"""


@app.get("/api/companies/{ticker}")
def company_detail(ticker: str, as_of: str | None = None) -> dict:
    """Events with full version history. `as_of` (YYYY-MM-DD) replays what was public on that date:
    versions filed later are dropped and each event is rebuilt from the versions that remain.
    Dividend suspensions (issuer-level, not dividends) are listed among the events with kind 'policy'."""
    with db() as con:
        c = _company(con, ticker)
        iid = c["issuer_id"]
        # how far the scanned filings reach: "nothing since" is only a fact up to this date
        c["last_filing"] = one(con, "SELECT MAX(filing_date)::text FROM filings WHERE issuer_id=%s", (iid,))
        evs = rows(con, "SELECT * FROM v_events WHERE issuer_id=%s ORDER BY COALESCE(ex_date, pay_date, record_date, first_seen)", (iid,))
        vers = rows(con, VERSIONS_SQL, (iid,))
        checks = rows(con, "SELECT * FROM v_checks WHERE issuer_id=%s", (iid,))
        pr = _latest_run(con, "predict")
        fc = rows(con, PROJ_SELECT + """ WHERE p.mode='backtest' AND p.run_id=%s AND p.issuer_id=%s AND s.actual_event_id IS NOT NULL
                                         AND p.model IN ('annual_raise', 'no_change')""", (pr, iid)) if pr else []
        pol = rows(con, """SELECT p.policy_id, p.action, (p.first_known_at AT TIME ZONE 'America/New_York')::date AS first_seen,
                                  v.statement_id, (v.known_at AT TIME ZONE 'America/New_York')::date AS known_at, s.quote, s.method,
                                  s.accession, f.form, f.url, f.title
                           FROM policy_actions p JOIN policy_versions v USING (policy_id) JOIN statements s USING (statement_id)
                           JOIN filings f ON f.accession = s.accession WHERE p.issuer_id=%s AND p.withdrawn_at IS NULL
                             AND s.superseded_at IS NULL ORDER BY p.policy_id, v.known_at""", (iid,))
    by_ev: dict[int, list] = {}
    for v in vers:
        by_ev.setdefault(v["event_id"], []).append(v)
    for e in evs:
        e["versions"] = by_ev.get(e["id"], [])
        e["checks"] = [k for k in checks if k["event_id"] == e["id"]]
        e["forecasts"] = [{"model": f["model"], "horizon": f["horizon"], "predicted": f["amount"], "actual": f["actual_amount"],
                           "made_at": f["made_at"]} for f in fc if f["actual_event_id"] == e["id"]]
    policies: dict[int, dict] = {}
    for p in pol:
        x = policies.setdefault(p["policy_id"], {
            "id": f"p{p['policy_id']}", "kind": "policy", "status": p["action"], "amount": None, "currency": None, "ticker": c["ticker"],
            "market": c["market"], "ex_date": None, "record_date": None, "pay_date": None, "first_seen": p["first_seen"],
            "n_versions": 0, "versions": [], "checks": [], "forecasts": []})
        x["versions"].append({"seq": len(x["versions"]) + 1, "known_at": p["known_at"], "change": p["action"], "statement_id": p["statement_id"],
                              "method": p["method"], "status": p["action"], "amount": None, "quote": p["quote"], "accession": p["accession"],
                              "form": p["form"], "url": p["url"], "title": p["title"], "kind": "policy"})
        x["n_versions"] = len(x["versions"])
    evs = sorted(evs + list(policies.values()), key=lambda e: e["ex_date"] or e["pay_date"] or e["record_date"] or e.get("quarter_end") or e["first_seen"])
    if as_of:
        evs = [x for x in (_as_of(e, as_of, c["market"]) for e in evs) if x]
    return {"company": c, "market": markets()[c["market"]], "events": evs,
            "company_checks": [k for k in checks if k["event_id"] is None or k["check_name"] in ("coverage_gap", "xbrl_recon")],
            "as_of": as_of}


def _as_of(e: dict, as_of: str, market: str) -> dict | None:
    vs = [v for v in e["versions"] if v["known_at"] <= as_of]
    if not vs:
        return None
    e = dict(e)
    e["versions"] = vs
    if e["kind"] == "policy":
        return e
    status, amount = None, None
    e["ex_date"] = e["record_date"] = e["pay_date"] = None
    last = {}   # a reading counts unless its last version on this event is a retraction (order-aware, D-032)
    for v in sorted(vs, key=lambda v: v["seq"]):
        last[v["statement_id"]] = v["change_type"]
    retracted = {sid for sid, ch in last.items() if ch == "retracted"}
    for v in vs:  # replay in knowledge-time order
        if v["statement_id"] in retracted or v["change_type"] in ("restated_for_split", "retracted"):
            continue
        if v["method"] == "xbrl" and len(vs) > 1:
            continue  # a quarterly total confirming the text, not a new fact about this event
        if v["status"] in ("cancelled", "suspended"):
            status = "cancelled"
            continue
        if status == "cancelled":
            continue
        firm = v["status"] not in ("forecast", "proposed")
        if v["amount"] is not None and (firm or status in (None, "forecast", "proposed")):
            amount = v["amount"]
        if firm:
            status = "declared"
        elif status in (None, "forecast", "proposed"):
            status = v["status"]
        for k in ("ex_date", "record_date", "pay_date"):
            if v[k]:
                e[k] = v[k]
    if not e["ex_date"] and e["record_date"]:
        from .matcher import derive_ex
        e["ex_date"], e["ex_date_derived"] = derive_ex(market, e["record_date"]), True
    e["amount"] = amount
    if status == "declared" and e["pay_date"] and e["pay_date"] < as_of:
        status = "paid"
    e["status"] = status or "declared"
    e["forecasts"] = [f for f in e["forecasts"] if f["made_at"] <= as_of]
    return e


@app.get("/api/markets")
def list_markets() -> dict:
    return markets()


# ---------------------------------------------------------------- review queue (human in the loop)

REVIEW_SQL = """
    SELECT r.review_id AS id, r.*, i.ticker, f.filing_date, f.url, f.form, f.title, r.detail AS reason,
           d.decision, d.decided_at, d.note, d.target_event_id
    FROM review_items r JOIN v_issuers i USING (issuer_id) LEFT JOIN filings f USING (accession)
    LEFT JOIN LATERAL (SELECT * FROM review_decisions x WHERE x.review_id = r.review_id
                       ORDER BY x.decided_at DESC, x.decision_id DESC LIMIT 1) d ON true
    WHERE r.superseded_at IS NULL"""


@app.get("/api/review")
def review_queue(status: Literal["open", "decided", "all"] = "open", kind: Literal["all", "extraction", "match"] = "all") -> list[dict]:
    where = {"open": " AND d.decision IS NULL", "decided": " AND d.decision IS NOT NULL", "all": ""}[status]
    if kind != "all":
        where += f" AND r.kind='{kind}'"
    with db() as con:
        items = rows(con, REVIEW_SQL + where + " ORDER BY f.filing_date DESC NULLS LAST, r.review_id")
        ids = [it["id"] for it in items] or [0]
        sts = rows(con, """SELECT x.review_id, x.role, s.statement_id AS id, s.method, s.amount, s.currency, s.unit, s.ex_date,
                                  s.record_date, s.pay_date, s.quote, s.grounded, s.extractor, s.known_at, s.ordinal,
                                  COALESCE(s.slot, s.dividend_type) AS kind,
                                  CASE s.status WHEN 'company_forecast' THEN 'forecast' ELSE s.status END AS status,
                                  COALESCE(s.accession, xf.accession) AS accession
                           FROM review_item_statements x JOIN statements s USING (statement_id)
                           LEFT JOIN xbrl_facts xf ON xf.fact_id = s.fact_id WHERE x.review_id = ANY(%s) ORDER BY s.method, s.ordinal""", (ids,))
        cands = rows(con, """SELECT c.review_id, c.score, c.why, e.* FROM review_item_candidates c JOIN v_events e ON e.id = c.event_id
                             WHERE c.review_id = ANY(%s) ORDER BY c.score DESC, e.id""", (ids,))
    for it in items:
        it["statements"] = [s for s in sts if s["review_id"] == it["id"]]
        it["candidates"] = [c for c in cands if c["review_id"] == it["id"]]
    return items


class Decision(BaseModel):
    decision: Literal["accept_rule", "accept_llm", "reject_both", "link", "new_event", "ignore"]
    target_event_id: int | None = None
    note: str | None = None


@app.post("/api/review/{item_id}")
def decide(item_id: int, d: Decision, x_review_key: str = Header(default="")) -> dict:
    """Append a reviewer's decision, then run the matcher (and checks) for that company so it takes effect.
    A later decision on the same item replaces this one; both stay on record.

    A decision changes what every visitor sees, so it needs the reviewer key (D-036). Without a key configured
    the server refuses every decision: a forgotten setting leaves the site read-only, never open."""
    if not REVIEW_KEY:
        raise HTTPException(403, "Review decisions are switched off on this server.")
    if not secrets.compare_digest(x_review_key.encode(), REVIEW_KEY.encode()):
        raise HTTPException(403, "That reviewer key is not right.")
    from .checks import run_checks
    from .matcher import match_issuer
    with db() as con:
        item = rows(con, "SELECT r.*, i.ticker, i.market, i.match_window_days FROM review_items r JOIN v_issuers i USING (issuer_id) "
                         "WHERE review_id=%s AND superseded_at IS NULL", (item_id,))
        if not item:
            raise HTTPException(404, "no such open review item")
        it = item[0]
        allowed = {"extraction": ("accept_rule", "accept_llm", "reject_both"), "match": ("link", "new_event", "ignore")}[it["kind"]]
        if d.decision not in allowed:
            raise HTTPException(422, f"a {it['kind']} item takes one of {allowed}")
        if d.decision == "link":
            ok = one(con, "SELECT 1 FROM events WHERE event_id=%s AND issuer_id=%s AND status <> 'merged'", (d.target_event_id, it["issuer_id"]))
            if not ok:
                raise HTTPException(422, "link needs target_event_id: an event of the same company")
        con.execute("INSERT INTO review_decisions (review_id, decision, target_event_id, note) VALUES (%s,%s,%s,%s)",
                    (item_id, d.decision, d.target_event_id if d.decision == "link" else None, (d.note or "")[:500] or None))
        con.commit()
        tally = match_issuer(con, it, None, log=lambda *a: None)
        run_checks(con, [it["ticker"]], log=lambda *a: None)
    return {"ok": True, "matched": tally}


# ---------------------------------------------------------------- status

@app.get("/api/status")
def status() -> dict:
    with db() as con:
        n = lambda sql: one(con, sql)  # noqa: E731
        return {
            "filings": n("SELECT COUNT(*) FROM filings"),
            "dividend_filings": n("SELECT COUNT(*) FROM filings WHERE mentions_dividend"),
            "statements_rule": n("SELECT COUNT(*) FROM statements WHERE method='rule' AND superseded_at IS NULL"),
            "statements_llm": n("SELECT COUNT(*) FROM statements WHERE method='llm' AND superseded_at IS NULL"),
            "statements_xbrl": n("SELECT COUNT(*) FROM statements WHERE method='xbrl'"),
            "events": n("SELECT COUNT(*) FROM v_events"),
            "review_open": n(f"SELECT COUNT(*) FROM ({REVIEW_SQL} AND d.decision IS NULL) x"),
            "matching": rows(con, "SELECT outcome, rule, COUNT(*) AS n FROM match_log GROUP BY 1, 2 ORDER BY 1, 3 DESC"),
            "checks": rows(con, "SELECT check_name, result, COUNT(*) AS n FROM v_checks GROUP BY 1, 2 ORDER BY 1, 2"),
            "runs": rows(con, "SELECT step, started_at, finished_at, status FROM runs ORDER BY run_id DESC LIMIT 8"),
            "today": date.today().isoformat(),
        }
