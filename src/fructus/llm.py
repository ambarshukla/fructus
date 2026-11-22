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
from datetime import datetime, timezone

import httpx

from . import sec
from .db import connect, rows
from .settings import OLLAMA_MODEL, OLLAMA_URL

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


def _date(x):
    return x if isinstance(x, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", x) else None


def candidates(con, tickers=None, budget=30) -> list[dict]:
    done = {r["accession"] for r in rows(con, "SELECT DISTINCT accession FROM statements WHERE method='llm'")}
    done |= {r["accession"] for r in rows(con, "SELECT accession FROM review WHERE reason='llm: no output'")}
    cand = rows(con, """
        SELECT f.accession, f.ticker, f.cik, f.filing_date, c.market,
               SUM(CASE WHEN s.status IN ('cancelled','suspended','forecast','proposed') THEN 1 ELSE 0 END) AS hard,
               COUNT(s.id) AS n
        FROM filings f JOIN statements s ON s.accession=f.accession AND s.method='rule'
        JOIN (SELECT DISTINCT ticker, market FROM events) c ON c.ticker=f.ticker
        GROUP BY f.accession""")
    out = []
    for r in cand:
        if r["accession"] in done or (tickers and r["ticker"] not in tickers):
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
    for i, f in enumerate(todo, 1):
        text, _ = sec.filing_text(f["cik"], f["accession"])
        snip = snippet(text)
        t0 = datetime.now()
        try:
            items = ask(snip)
        except Exception as e:
            log(f"  ! {f['ticker']} {f['accession']}: {e}")
            continue
        norm_text = _norm(text)
        llm_ids = []
        for it in items:
            quote = str(it.get("quote") or "")[:600]
            grounded = int(bool(quote) and _norm(quote)[:120] in norm_text)
            cur = con.execute(
                "INSERT INTO statements (accession,ticker,method,kind,status,amount,currency,unit,ex_date,record_date,"
                "pay_date,quote,grounded,confidence,extractor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'llm@" + OLLAMA_MODEL.replace("'", "") + "')",
                (f["accession"], f["ticker"], "llm", it.get("kind"), it.get("status"), _num(it.get("amount")),
                 it.get("currency") if it.get("currency") not in ("null", "") else None, it.get("unit"),
                 _date(it.get("ex_date")), _date(it.get("record_date")), _date(it.get("pay_date")), quote, grounded, None))
            llm_ids.append(cur.lastrowid)
        rule = rows(con, "SELECT * FROM statements WHERE accession=? AND method='rule'", (f["accession"],))
        llm = rows(con, "SELECT * FROM statements WHERE accession=? AND method='llm'", (f["accession"],))
        reasons = compare(rule, llm)
        if not llm:
            reasons = ["llm: no output"]
        for reason in reasons:
            con.execute("INSERT INTO review (accession,ticker,reason,rule_ids,llm_ids) VALUES (?,?,?,?,?)",
                        (f["accession"], f["ticker"], reason, ",".join(str(r["id"]) for r in rule),
                         ",".join(str(x) for x in llm_ids)))
        con.commit()
        secs = (datetime.now() - t0).total_seconds()
        log(f"  [{i}/{len(todo)}] {f['ticker']} {f['filing_date']} rule={len(rule)} llm={len(llm)} "
            f"{'AGREE' if not reasons else '; '.join(reasons)} ({secs:.0f}s)")


def rereview(con, log=print) -> None:
    """After rules are re-run, recompare every filing the LLM has already read (no LLM calls).
    Open items are rebuilt; decided items keep their decision with refreshed statement ids."""
    accs = [r["accession"] for r in rows(con, "SELECT DISTINCT accession FROM statements WHERE method='llm'")]
    for acc in accs:
        rule = rows(con, "SELECT * FROM statements WHERE accession=? AND method='rule'", (acc,))
        llm = rows(con, "SELECT * FROM statements WHERE accession=? AND method='llm'", (acc,))
        rule_ids, llm_ids = ",".join(str(r["id"]) for r in rule), ",".join(str(r["id"]) for r in llm)
        con.execute("UPDATE review SET rule_ids=?, llm_ids=? WHERE accession=? AND decision IS NOT NULL", (rule_ids, llm_ids, acc))
        con.execute("DELETE FROM review WHERE accession=? AND decision IS NULL", (acc,))
        if rows(con, "SELECT 1 FROM review WHERE accession=? AND decision IS NOT NULL", (acc,)):
            continue
        ticker = llm[0]["ticker"]
        for reason in compare(rule, llm):
            con.execute("INSERT INTO review (accession,ticker,reason,rule_ids,llm_ids) VALUES (?,?,?,?,?)",
                        (acc, ticker, reason, rule_ids, llm_ids))
    con.commit()
    log(f"rereview: {len(accs)} LLM-read filings recompared")


def _key(s: dict) -> tuple:
    return (round(s["amount"], 4) if s["amount"] is not None else None, s["status"] in ("cancelled", "suspended"))


def compare(rule: list[dict], llm: list[dict]) -> list[str]:
    """Reasons for a human to look. Empty list = rules and LLM agree on every amount and date."""
    reasons = []
    for s in llm:
        if not s["grounded"]:
            reasons.append(f"llm quote not found in filing (amount {s['amount']})")
    real_llm = [s for s in llm if s["status"] != "mention"]
    real_rule = [s for s in rule if s["status"] != "mention"]
    ra = {_key(s) for s in real_rule}
    la = {_key(s) for s in real_llm}
    for k in sorted(la - ra, key=str):
        reasons.append(f"llm found {k[0]}{' (cancel/suspend)' if k[1] else ''}, rules did not")
    for k in sorted(ra - la, key=str):
        reasons.append(f"rules found {k[0]}{' (cancel/suspend)' if k[1] else ''}, llm did not")
    for l in real_llm:
        for r in real_rule:
            if _key(l) == _key(r):
                for d in ("record_date", "pay_date"):
                    if l[d] and r[d] and l[d] != r[d]:
                        reasons.append(f"{d} differs for {l['amount']}: rules {r[d]}, llm {l[d]}")
    return sorted(set(reasons))
