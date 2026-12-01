"""Second-opinion extraction with a local LLM (Ollama), on the filings where rules are weakest.

Why not run the LLM on everything: a 7B model on a laptop takes ~30-60 s per document, and the
rules already handle the clean US press-release case. The LLM is spent where judgement helps:
  - non-US filings (pence vs pounds, interim vs final, forecasts, AGM proposals)
  - documents where the rules found a cancellation, suspension, forecast or proposal
  - documents where the rules found several amounts (fixed + variable, special + regular)

Controls on the LLM's output:
  grounding   the model must return the exact sentence it used; if that text is not in the
              filing (after normalising whitespace), the statement is marked ungrounded
  agreement   each LLM statement is compared with the rule statements for the same filing
  review      any disagreement or ungrounded output goes to the human review queue; nothing
              the LLM says reaches an event unless a reviewer accepts it
"""

from __future__ import annotations

import json
import re
from datetime import datetime

import httpx

from . import sec
from .db import Run, connect, rows
from .ingest import write_statements
from .settings import OLLAMA_MODEL, OLLAMA_URL

EXTRACTOR = "llm@" + OLLAMA_MODEL

PROMPT = """You extract dividend facts from a company filing. Return JSON only:
{"dividends": [{"kind": "regular|special|variable|interim|final|unknown",
  "status": "declared|proposed|approved|cancelled|suspended|forecast|mention",
  "amount": number or null, "currency": "USD|GBP|EUR|JPY|KRW|null",
  "unit": "per_share|per_ads", "ex_date": "YYYY-MM-DD or null", "record_date": "YYYY-MM-DD or null",
  "pay_date": "YYYY-MM-DD or null", "quote": "the exact sentence from the text you used"}]}
Rules:
- Only per-share dividends. Ignore totals in millions/billions and ignore share buybacks.
- Pence: 5.5p means amount 0.055 currency GBP. Cents: 25 cents means 0.25 USD.
- "quarterly" US dividends are kind "regular", not "interim". Use "interim"/"final" only if the text says so.
- status "mention" for past dividends cited for comparison.
- If a dividend is cancelled or suspended, include it with that status even if no amount is given.
- Copy the quote exactly from the text. Do not invent dates.

Text:
"""


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


_SIGNAL = re.compile(r"per (?:\w+ ){0,3}share|payable|record date|ex-dividend|cancel|suspend|declar|propos|forecast|interim|final", re.I)


def snippet(text: str, limit: int = 3500) -> str:
    """Sentences that mention a dividend AND carry a signal (amount, date word, status verb), plus the
    sentence after each, up to `limit` characters. Annual reports run to a million characters; the
    model only needs the few sentences that matter."""
    from .rules import split_sentences
    sents = [s for s in split_sentences(text) if len(s) < 700]
    keep: list[int] = []
    for i, s in enumerate(sents):
        if re.search(r"dividend", s, re.I) and _SIGNAL.search(s):
            keep.extend(j for j in (i, i + 1) if j < len(sents) and j not in keep)
    out, size = [], 0
    for j in keep:
        if size + len(sents[j]) > limit:
            break
        out.append(sents[j])
        size += len(sents[j]) + 1
    return "\n".join(out)


def ask(text: str, model: str = OLLAMA_MODEL) -> list[dict]:
    # num_predict caps output: a small model can loop on JSON and never stop
    r = httpx.post(f"{OLLAMA_URL}/api/generate", timeout=300, json={
        "model": model, "prompt": PROMPT + text, "format": "json", "stream": False,
        "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 600}})
    r.raise_for_status()
    try:
        data = json.loads(r.json()["response"])
    except json.JSONDecodeError:
        return []
    items = data.get("dividends", []) if isinstance(data, dict) else []
    return [i for i in items if isinstance(i, dict)]


def _num(x):
    try:
        return float(x) if x not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


def _ccy(x):
    x = str(x or "").strip().upper()
    return x if re.fullmatch(r"[A-Z]{3}", x) else None


def _date(x):
    return x if isinstance(x, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", x) else None


def candidates(con, tickers=None, budget=30) -> list[dict]:
    """Filings the LLM has not read yet, hardest first."""
    cand = rows(con, """
        SELECT f.accession, f.issuer_id, f.accepted_at, (f.accepted_at AT TIME ZONE 'America/New_York')::date AS filing_date,
               i.ticker, i.cik, i.market,
               COUNT(*) FILTER (WHERE s.status IN ('cancelled','suspended','company_forecast','proposed')) AS hard,
               COUNT(*) AS n
        FROM filings f JOIN v_issuers i USING (issuer_id)
        JOIN statements s ON s.accession=f.accession AND s.method='rule' AND s.superseded_at IS NULL
        WHERE NOT EXISTS (SELECT 1 FROM extractions x WHERE x.accession=f.accession AND x.extractor LIKE 'llm@%%')
        GROUP BY f.accession, i.ticker, i.cik, i.market""")
    out = []
    for r in cand:
        if tickers and r["ticker"] not in tickers:
            continue
        score = 3 * (r["hard"] > 0) + 2 * (r["market"] != "US") + (r["n"] > 2)
        if score:
            out.append(r | {"score": score})
    out.sort(key=lambda r: (-r["score"], r["filing_date"]))
    return out[:budget]


def run_llm(budget: int = 30, tickers=None, log=print) -> None:
    con = connect()
    todo = candidates(con, tickers, budget)
    log(f"llm: {len(todo)} filings queued (model {OLLAMA_MODEL})")
    with Run(con, "llm") as run:
        for i, f in enumerate(todo, 1):
            text, _ = sec.filing_text(f["cik"], f["accession"])
            t0 = datetime.now()
            try:
                items = ask(snippet(text))
            except Exception as e:
                log(f"  ! {f['ticker']} {f['accession']}: {e}")
                continue
            norm_text = _norm(text)
            clean = []
            for it in items:
                quote = str(it.get("quote") or "")[:600]
                clean.append({"kind": it.get("kind"), "status": it.get("status") if it.get("status") in STATUSES else "mention",
                              "amount": _num(it.get("amount")) if (_num(it.get("amount")) or 0) >= 0 else None,
                              "currency": _ccy(it.get("currency")),
                              "unit": it.get("unit") if it.get("unit") in ("per_share", "per_ads") else None,
                              "ex_date": _date(it.get("ex_date")), "record_date": _date(it.get("record_date")),
                              "pay_date": _date(it.get("pay_date")), "quote": quote,
                              # the WHOLE quote must appear in the filing (v1 checked only its first 120 characters)
                              "grounded": bool(quote) and _norm(quote) in norm_text})
            write_statements(con, accession=f["accession"], issuer_id=f["issuer_id"], known_at=f["accepted_at"], method="llm",
                             extractor=EXTRACTOR, items=clean, text=text, run_id=run.id, grounded=[c["grounded"] for c in clean])
            reasons = compare_filing(con, f["accession"], run.id)
            con.commit()
            log(f"  [{i}/{len(todo)}] {f['ticker']} {f['filing_date']} llm={len(clean)} "
                f"{'AGREE' if not reasons else '; '.join(reasons)} ({(datetime.now() - t0).total_seconds():.0f}s)")
        run.summary = {"filings": len(todo)}


STATUSES = ("declared", "proposed", "approved", "cancelled", "suspended", "forecast", "mention")


def compare_filing(con, accession: str, run_id: int | None) -> list[str]:
    """Compare the current rule reading of a filing with its LLM reading; open a review item for each
    disagreement not already open. Returns the reasons."""
    rule = rows(con, "SELECT * FROM statements WHERE accession=%s AND method='rule' AND superseded_at IS NULL ORDER BY ordinal", (accession,))
    llm = rows(con, "SELECT * FROM statements WHERE accession=%s AND method='llm' AND superseded_at IS NULL ORDER BY ordinal", (accession,))
    if not llm:
        return []
    reasons = compare(rule, llm)
    issuer_id = llm[0]["issuer_id"]
    for code, detail in reasons:
        # the same disagreement is already open, about the CURRENT readings (an item about superseded readings
        # is retired by the matcher's sweep, so it doesn't count)
        exists = con.execute("""SELECT 1 FROM review_items r WHERE r.kind='extraction' AND r.accession=%s AND r.detail=%s
                                AND r.superseded_at IS NULL AND NOT EXISTS (SELECT 1 FROM review_item_statements x
                                    JOIN statements s USING (statement_id) WHERE x.review_id=r.review_id AND s.superseded_at IS NOT NULL)""",
                             (accession, detail)).fetchone()
        if exists:
            continue
        rid = con.execute("""INSERT INTO review_items (kind, issuer_id, accession, reason_code, detail, run_id)
                             VALUES ('extraction', %s, %s, %s, %s, %s) RETURNING review_id""",
                          (issuer_id, accession, code, detail, run_id)).fetchone()["review_id"]
        for s in rule + llm:
            con.execute("INSERT INTO review_item_statements VALUES (%s,%s,%s)", (rid, s["statement_id"], s["method"]))
    return [d for _, d in reasons]


def compare_all(log=print) -> int:
    """Recompare every filing the LLM has read (no LLM calls): after a rule change, or after import."""
    con = connect()
    accs = [r["accession"] for r in rows(con, "SELECT DISTINCT accession FROM statements WHERE method='llm' ORDER BY accession")]
    with Run(con, "llm_compare") as run:
        n = sum(len(compare_filing(con, a, run.id)) for a in accs)
        con.commit()
        run.summary = {"filings": len(accs), "disagreements": n}
    log(f"llm compare: {len(accs)} LLM-read filings, {n} disagreements")
    return n


def _key(s: dict) -> tuple:
    return (round(s["amount"], 4) if s["amount"] is not None else None, s["status"] in ("cancelled", "suspended"))


def compare(rule: list[dict], llm: list[dict]) -> list[tuple[str, str]]:
    """(reason_code, detail) for a human to look at. Empty = rules and LLM agree on every amount and date."""
    out = []
    for s in llm:
        if not s["grounded"]:
            out.append(("llm_ungrounded", f"LLM quote not found in the filing (amount {s['amount']})"))
    real_llm = [s for s in llm if s["status"] != "mention"]
    real_rule = [s for s in rule if s["status"] != "mention"]
    ra, la = {_key(s) for s in real_rule}, {_key(s) for s in real_llm}
    for k in sorted(la - ra, key=str):
        out.append(("llm_found_extra", f"LLM found {k[0] if k[0] is not None else 'no amount'}{' (cancel/suspend)' if k[1] else ''}, rules did not"))
    for k in sorted(ra - la, key=str):
        out.append(("rules_found_extra", f"rules found {k[0] if k[0] is not None else 'no amount'}{' (cancel/suspend)' if k[1] else ''}, LLM did not"))
    for l in real_llm:
        for r in real_rule:
            if _key(l) == _key(r):
                for d in ("record_date", "pay_date"):
                    if l[d] and r[d] and l[d] != r[d]:
                        out.append(("date_differs", f"{d.replace('_', ' ')} differs for {l['amount']}: rules {r[d]}, LLM {l[d]}"))
    return sorted(set(out))
