"""Reconcile the live events against independent figures (the issuers' own dividend tables), company by company.

    PYTHONPATH=src python -m fructus.reconcile path/to/ground_truth.yaml [TICKER ...]

The pipeline's own checks compare what fructus read with other things fructus read (XBRL totals, neighbouring
dividends). This compares it with a source outside the pipeline: for each company in the truth file, every payment it
lists must be on the site with the same amount at the same time, and every dividend on the site inside the period the
truth covers must be one of those payments. A company passes only with nothing missing, nothing extra and no amount
different (D-038).

Truth file (YAML), per ticker: currency, from, to (the period the truth is complete for) and payments, each with an
amount, a date (record date when known, else ex-date, or for an undated proposal the day it was announced) and an
optional tolerance in days (default 10). An event is placed by its record, ex or pay date, or by the day fructus first
saw it when it has none.
"""

from __future__ import annotations

import sys
from datetime import date

import yaml

from .db import connect, rows

# what a visitor sees as a dividend: company forecasts and policy actions (suspensions) are judged elsewhere
SHOWN = ("paid", "declared", "approved", "proposed")


def event_day(e: dict) -> date:
    d = e["record_date"] or e["ex_date"] or e["pay_date"] or e["first_seen"]
    return d if isinstance(d, date) else date.fromisoformat(str(d)[:10])   # the view gives some dates as text


def reconcile_one(truth: dict, events: list[dict]) -> dict:
    lo, hi = truth["from"], truth["to"]
    pool = [e for e in events if lo <= event_day(e) <= hi]
    used: set[int] = set()
    matched, missing, wrong_amount = [], [], []
    for p in sorted(truth["payments"], key=lambda p: p["date"]):
        tol = p.get("tol", 10)
        near = [e for e in pool if e["event_id"] not in used and abs((event_day(e) - p["date"]).days) <= tol]
        same = [e for e in near if abs(float(e["amount"]) - p["amount"]) < 0.005]
        if same:
            best = min(same, key=lambda e: abs((event_day(e) - p["date"]).days))
            used.add(best["event_id"])
            matched.append((p, best))
        elif near:
            best = min(near, key=lambda e: abs((event_day(e) - p["date"]).days))
            used.add(best["event_id"])
            wrong_amount.append((p, best))
        else:
            missing.append(p)
    extra = [e for e in pool if e["event_id"] not in used]
    return {"matched": matched, "missing": missing, "wrong_amount": wrong_amount, "extra": extra}


def main(path: str, tickers: list[str]) -> int:
    truth = yaml.safe_load(open(path, encoding="utf-8"))
    con = connect()
    failures = 0
    for ticker, t in truth.items():
        if tickers and ticker not in tickers:
            continue
        events = rows(con, "SELECT * FROM v_events WHERE ticker=%s AND status = ANY(%s) AND amount IS NOT NULL "
                           "AND merged_into IS NULL", (ticker, list(SHOWN)))
        r = reconcile_one(t, events)
        ok = not (r["missing"] or r["extra"] or r["wrong_amount"])
        failures += not ok
        print(f"{ticker:5} {'PASS' if ok else 'FAIL'}  {len(r['matched'])}/{len(t['payments'])} matched, "
              f"{len(r['missing'])} missing, {len(r['wrong_amount'])} wrong amount, {len(r['extra'])} extra")
        for p in r["missing"]:
            print(f"      missing  {p['amount']:>10} {t['currency']} around {p['date']}  {p.get('note', '')}")
        for p, e in r["wrong_amount"]:
            print(f"      amount   truth {p['amount']} vs event #{e['event_id']} {float(e['amount'])} ({event_day(e)})")
        for e in r["extra"]:
            print(f"      extra    event #{e['event_id']} {float(e['amount'])} {e['currency']} {e['kind']} {e['status']} "
                  f"({event_day(e)})")
    con.close()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
