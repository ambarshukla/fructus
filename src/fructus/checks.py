"""Data-quality checks on events. Each run APPENDS its results to `check_results` under its own run id;
pages read the latest run. Old results stay, so a check that starts failing after a change is visible.

  date_order        ex <= record <= pay
  ex_date_rule      a stated ex-date agrees with the market's settlement-cycle rule
  seen_after_pay    first seen after its pay date: the declaring filing was not captured
  amount_jump       a regular dividend moved more than 40% from the previous one (cut? raise? split?)
  split_explained   ...and whether a known share split accounts for the jump
  single_source     only one filing ever mentioned this event (nothing corroborates it)
  coverage_gap      a long stretch with no event (suspension, or a source gap?)
  xbrl_recon        US: sum of declared per-share amounts per quarter vs the issuer's XBRL fact
"""

from __future__ import annotations

from datetime import date, timedelta

from .db import Run, connect, rows
from .matcher import derive_ex, place


def run_checks(con=None, tickers: list[str] | None = None, log=print) -> int:
    con = con or connect()
    n = 0
    with Run(con, "checks") as run:
        for c in rows(con, "SELECT issuer_id, ticker, market, windows FROM v_issuers ORDER BY ticker"):
            if tickers and c["ticker"] not in tickers:
                continue
            out = issuer_checks(con, c)
            with con.cursor() as cur:
                cur.executemany("INSERT INTO check_results (run_id, issuer_id, event_id, check_name, result, detail) VALUES (%s,%s,%s,%s,%s,%s)",
                                [(run.id, c["issuer_id"], *o) for o in out])
            n += len(out)
        con.commit()
        run.summary = {"results": n, "tickers": tickers or "all"}
    log(f"checks: {n} results")
    return n


def issuer_checks(con, c: dict) -> list[tuple]:
    evs = rows(con, "SELECT * FROM v_events WHERE issuer_id=%s ORDER BY COALESCE(ex_date, pay_date, quarter_end, first_seen)", (c["issuer_id"],))
    out, prev = [], None
    for e in evs:
        dd = [x for x in (e["ex_date"], e["record_date"], e["pay_date"]) if x]
        if len(dd) >= 2:
            ok = dd == sorted(dd) or (e["ex_date"] and e["record_date"] and e["ex_date"] <= e["record_date"] and
                                      (not e["pay_date"] or e["record_date"] <= e["pay_date"]))
            out.append((e["id"], "date_order", "pass" if ok else "fail", f"ex {e['ex_date']} / record {e['record_date']} / pay {e['pay_date']}"))
        if e["ex_date"] and not e["ex_date_derived"] and e["record_date"]:
            exp = derive_ex(c["market"], e["record_date"])
            out.append((e["id"], "ex_date_rule", "pass" if exp == e["ex_date"] else "warn",
                        f"stated {e['ex_date']}, market rule gives {exp} (weekdays only, holidays ignored)"))
        if e["pay_date"] and e["first_seen"] > e["pay_date"]:
            out.append((e["id"], "seen_after_pay", "warn",
                        f"first seen {e['first_seen']}, after the pay date {e['pay_date']}: the declaring filing was not captured"))
        if e["n_versions"] == 1:
            out.append((e["id"], "single_source", "info", "only one filing mentions this event"))
        if e["dividend_type"] == "regular" and e["status"] not in ("cancelled", "forecast", "proposed") and e["amount"]:
            if prev and prev["currency"] == e["currency"] and prev["amount"]:
                chg = e["amount"] / prev["amount"] - 1
                if abs(chg) > 0.4 and c["market"] == "US":
                    adj_chg = (e["split_adj_amount"] / prev["split_adj_amount"] - 1) if prev["split_adj_amount"] else chg
                    if abs(adj_chg) < 0.15:
                        out.append((e["id"], "split_explained", "info", f"{chg:+.0%} per share, {adj_chg:+.0%} after split adjustment: a split, not a cut"))
                    else:
                        out.append((e["id"], "amount_jump", "warn",
                                    f"{chg:+.0%} vs previous regular dividend ({prev['amount']} -> {e['amount']}): needs a reason"))
            prev = e
    out.extend(_coverage(con, c, evs))
    if c["market"] == "US":
        out.extend(_xbrl_recon(con, c))
    return out


def _coverage(con, c: dict, evs: list[dict]) -> list[tuple]:
    """Gaps: a long stretch with no dividend event after the company started paying. Either real
    (suspension) or a source gap; the check can't tell which, but a suspension nearby suggests real."""
    out = []
    # an undated quarter known from XBRL (declared in that quarter, dates never filed) counts at its quarter end: without
    # it Meta's 2026 quarters were "344 days with no dividend event ... suspension?"
    def when(e: dict) -> str | None:
        return e["pay_date"] or e["record_date"] or e["quarter_end"]
    dated = sorted((e for e in evs if when(e) and e["status"] != "forecast"), key=when)
    policy = rows(con, "SELECT (first_known_at AT TIME ZONE 'America/New_York')::date AS first_seen, action FROM policy_actions WHERE issuer_id=%s AND withdrawn_at IS NULL",
                  (c["issuer_id"],))
    today = date.today().isoformat()
    limit = 200 if c["market"] == "US" else 400
    for a, b in zip(dated, dated[1:] + [None]):
        start = when(a)
        end = when(b) if b else today
        gap = (date.fromisoformat(end) - date.fromisoformat(start)).days
        if gap > limit:
            if not any(lo <= start and end <= hi for lo, hi in c["windows"]):
                out.append((a["id"], "coverage_gap", "info", f"{gap} days with no event after {start}: the gap runs outside the filing windows scanned"))
                continue
            explained = [p for p in policy if start <= p["first_seen"] <= end]
            out.append((a["id"], "coverage_gap", "info" if explained else "warn",
                        f"{gap} days with no dividend event after {start}"
                        + (f" (a {explained[0]['action']} statement on {explained[0]['first_seen']} explains it)" if explained
                           else ": suspension, or declarations moved out of the filings scanned?")))
    return out


def _xbrl_recon(con, c: dict) -> list[tuple]:
    """Declared per-share dividends per fiscal quarter vs the issuer's own XBRL, using the FIRST filing
    that reported each period (later filings restate after splits)."""
    facts = rows(con, """SELECT period_start, period_end, value, filed FROM xbrl_facts
                         WHERE issuer_id=%s AND concept='CommonStockDividendsPerShareDeclared' AND unit='USD/shares'
                         AND period_start IS NOT NULL ORDER BY period_end, filed, fact_id""", (c["issuer_id"],))
    first: dict[tuple, dict] = {}
    for f in facts:
        dd = (date.fromisoformat(f["period_end"]) - date.fromisoformat(f["period_start"])).days
        if 80 <= dd <= 100:
            first.setdefault((f["period_start"], f["period_end"]), f)
    lo = rows(con, "SELECT MIN(filing_date) AS lo FROM filings WHERE issuer_id=%s", (c["issuer_id"],))[0]["lo"] or "9999"
    out = []
    for (start, end), f in first.items():
        if start < lo:
            continue
        # only events found in filing text: XBRL-only events would reconcile with themselves
        # an event belongs to the quarter the matcher places it in (matcher.place: announced then, unless only known
        # after its record or pay date), so the check and the matcher agree on GE's "declared in December, paid 25
        # January" dividend first seen in February's 10-K (D-038)
        evs = [e for e in rows(con, """SELECT e.id, e.amount, e.dividend_type, e.first_seen, e.record_date, e.pay_date
                                       FROM v_events e WHERE e.issuer_id=%s
                                       AND e.status NOT IN ('forecast','proposed') AND e.amount IS NOT NULL AND e.currency='USD'
                                       AND EXISTS (SELECT 1 FROM event_versions v JOIN statements s USING (statement_id)
                                                   WHERE v.event_id=e.id AND s.method='rule')""", (c["issuer_id"],))
               if start <= place(e["first_seen"], e["record_date"], e["pay_date"]) <= (date.fromisoformat(end) + timedelta(days=3)).isoformat()]
        total = round(sum(e["amount"] for e in evs), 4)
        regular = round(sum(e["amount"] for e in evs if e["dividend_type"] != "special"), 4)
        eid = evs[0]["id"] if evs else None
        detail = f"quarter {start}..{end}: filings say {total} declared, XBRL (first filed {f['filed']}) says {f['value']}"
        if not evs:
            # no declaration read from filing text this quarter (the issuer announced it somewhere we don't scan,
            # e.g. a press release not furnished on 8-K): a coverage note, not a disagreement. The XBRL total
            # stands in as an XBRL-only event, without dates.
            out.append((None, "xbrl_recon", "info", f"quarter {start}..{end}: no declaration found in the filings scanned; "
                                                    f"XBRL (first filed {f['filed']}) says {f['value']} and is used instead"))
        elif abs(total - f["value"]) < 0.006:
            out.append((eid, "xbrl_recon", "pass", detail))
        elif regular != total and abs(regular - f["value"]) < 0.006:
            out.append((eid, "xbrl_recon", "pass", detail + " (issuer's tag excludes the special dividend)"))
        else:
            out.append((eid, "xbrl_recon", "fail", detail))
    return out
