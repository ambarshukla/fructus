"""Data-quality checks on resolved events. Each writes pass / warn / fail / info rows to `checks`.

  date_order        ex <= record <= pay
  ex_date_rule      a stated ex-date agrees with the market's settlement-cycle rule
  amount_jump       a regular dividend moved more than 40% from the previous one (cut? raise? split?)
  split_explained   ...and whether a known share split accounts for the jump
  single_source     only one filing ever mentioned this event (nothing corroborates it)
  xbrl_recon        US: sum of declared per-share amounts per quarter vs the issuer's XBRL fact
"""

from __future__ import annotations

from datetime import date, timedelta

from .db import rows
from .resolve import derive_ex
from .settings import companies


def run_checks(con) -> None:
    con.execute("DELETE FROM checks")
    out = []
    for c in companies():
        evs = rows(con, "SELECT * FROM events WHERE ticker=? ORDER BY COALESCE(ex_date, pay_date, first_seen)", (c["ticker"],))
        prev = None
        for e in evs:
            d = [x for x in (e["ex_date"], e["record_date"], e["pay_date"]) if x]
            if len(d) >= 2:
                ok = d == sorted(d) or (e["ex_date"] and e["record_date"] and e["ex_date"] <= e["record_date"] and
                                        (not e["pay_date"] or e["record_date"] <= e["pay_date"]))
                out.append((e["id"], c["ticker"], "date_order", "pass" if ok else "fail",
                            f"ex {e['ex_date']} / record {e['record_date']} / pay {e['pay_date']}"))
            if e["ex_date"] and not e["ex_date_derived"] and e["record_date"]:
                exp = derive_ex(c["market"], e["record_date"])
                out.append((e["id"], c["ticker"], "ex_date_rule", "pass" if exp == e["ex_date"] else "warn",
                            f"stated {e['ex_date']}, market rule gives {exp} (weekdays only, holidays ignored)"))
            if e["pay_date"] and e["first_seen"] > e["pay_date"]:
                out.append((e["id"], c["ticker"], "seen_after_pay", "warn",
                            f"first seen {e['first_seen']}, after the pay date {e['pay_date']}: the declaring filing was not captured"))
            if e["n_versions"] == 1 and e["kind"] != "policy":
                out.append((e["id"], c["ticker"], "single_source", "info", "only one filing mentions this event"))
            if e["kind"] in ("regular", "interim", "final") and e["status"] not in ("cancelled", "forecast", "proposed") \
                    and e["amount"]:
                if prev and prev["currency"] == e["currency"] and prev["amount"]:
                    chg = e["amount"] / prev["amount"] - 1
                    if abs(chg) > 0.4 and c["market"] == "US":
                        adj_chg = (e["split_adj_amount"] / prev["split_adj_amount"] - 1) if prev["split_adj_amount"] else chg
                        if abs(adj_chg) < 0.15:
                            out.append((e["id"], c["ticker"], "split_explained", "info",
                                        f"{chg:+.0%} per share, {adj_chg:+.0%} after split adjustment: a split, not a cut"))
                        else:
                            out.append((e["id"], c["ticker"], "amount_jump", "warn",
                                        f"{chg:+.0%} vs previous regular dividend ({prev['amount']} -> {e['amount']}): needs a reason"))
                prev = e
        out.extend(_coverage(con, c, evs))
        if c["market"] == "US":
            out.extend(_xbrl_recon(con, c["ticker"]))
    con.executemany("INSERT INTO checks VALUES (?,?,?,?,?)", out)
    con.commit()


def _coverage(con, c: dict, evs: list[dict]) -> list[tuple]:
    """Gaps: a long stretch with no dividend event after the company started paying.

    A gap is either real (suspension) or a source gap (the company stopped putting declarations in
    the filings we scan). The check can't tell which; a suspension event nearby suggests real.
    """
    out = []
    dated = sorted((e for e in evs if e["kind"] not in ("policy",) and (e["pay_date"] or e["record_date"])
                    and e["status"] not in ("forecast",)), key=lambda e: e["pay_date"] or e["record_date"])
    policy = [e for e in evs if e["kind"] == "policy"]
    today = date.today().isoformat()
    limit = 200 if c["market"] == "US" else 400
    for a, b in zip(dated, dated[1:] + [None]):
        start = a["pay_date"] or a["record_date"]
        end = (b["pay_date"] or b["record_date"]) if b else today
        gap = (date.fromisoformat(end) - date.fromisoformat(start)).days
        if gap > limit:
            windows = [(str(w[0]), str(w[1])) for w in c["windows"]]
            if not any(lo <= start and end <= hi for lo, hi in windows):
                out.append((a["id"], c["ticker"], "coverage_gap", "info",
                            f"{gap} days with no event after {start}: the gap runs outside the filing windows scanned"))
                continue
            explained = [p for p in policy if start <= p["first_seen"] <= end]
            out.append((a["id"], c["ticker"], "coverage_gap", "info" if explained else "warn",
                        f"{gap} days with no dividend event after {start}"
                        + (f" (a {explained[0]['status']} statement on {explained[0]['first_seen']} explains it)" if explained
                           else ": suspension, or declarations moved out of the filings scanned?")))
    return out


def _xbrl_recon(con, ticker: str) -> list[tuple]:
    """Compare declared per-share dividends per fiscal quarter with the issuer's own XBRL.

    Point-in-time detail: per-share facts get restated after splits in later filings, so for
    each period we take the value from the FIRST filing that reported it.
    """
    facts = rows(con, """
        SELECT period_start, period_end, value, filed FROM xbrl
        WHERE ticker=? AND concept='CommonStockDividendsPerShareDeclared' AND period_start IS NOT NULL
        ORDER BY period_end, filed""", (ticker,))
    first: dict[tuple, dict] = {}
    for f in facts:
        days = (date.fromisoformat(f["period_end"]) - date.fromisoformat(f["period_start"])).days
        if 80 <= days <= 100:
            first.setdefault((f["period_start"], f["period_end"]), f)
    lo = con.execute("SELECT MIN(filing_date) FROM filings WHERE ticker=?", (ticker,)).fetchone()[0] or "9999"
    out = []
    for (start, end), f in first.items():
        if start < lo:
            continue
        # only events found in filing text: XBRL-only events would reconcile with themselves
        evs = rows(con, """SELECT id, amount, kind FROM events WHERE ticker=? AND first_seen BETWEEN ? AND ?
                           AND status NOT IN ('forecast','proposed') AND amount IS NOT NULL AND currency='USD'
                           AND id IN (SELECT v.event_id FROM versions v JOIN statements s ON s.id=v.statement_id WHERE s.method='rule')""",
                   (ticker, start, (date.fromisoformat(end) + timedelta(days=3)).isoformat()))
        total = round(sum(e["amount"] for e in evs), 4)
        regular = round(sum(e["amount"] for e in evs if e["kind"] != "special"), 4)
        eid = evs[0]["id"] if evs else None
        detail = f"quarter {start}..{end}: filings say {total} declared, XBRL (first filed {f['filed']}) says {f['value']}"
        if abs(total - f["value"]) < 0.006:
            out.append((eid, ticker, "xbrl_recon", "pass", detail))
        elif regular != total and abs(regular - f["value"]) < 0.006:
            out.append((eid, ticker, "xbrl_recon", "pass", detail + " (issuer's tag excludes the special dividend)"))
        else:
            out.append((eid, ticker, "xbrl_recon", "fail", detail))
    return out
