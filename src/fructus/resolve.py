"""Resolve statements into events, with a version history per event.

An EVENT is one dividend: company + kind + pay date (or record date when no pay date is known).
A VERSION is one filing's statement about that event, stamped with when it became public.

Two clocks:
  business time   ex / record / pay dates: when the dividend happens
  knowledge time  filing date of each version: when the market learned about it
The UI's "as known on" slider filters versions by knowledge time.

Matching, in order:
  1. dated statements (pay or record date) match an existing event on the same date and kind class
  2. undated proposals / approvals / forecasts attach to the next dated event (within ~9 months)
  3. cancellations and suspensions without an amount attach to events not yet paid at that date
"""

from __future__ import annotations

from datetime import date, timedelta

from .db import connect, rows
from .settings import companies, markets


def bday_shift(iso: str, n: int) -> str:
    """Shift by n weekdays. Ignores exchange holidays: derived ex-dates are labelled as derived."""
    d = date.fromisoformat(iso)
    step = 1 if n > 0 else -1
    while n:
        d += timedelta(days=step)
        if d.weekday() < 5:
            n -= step
    return d.isoformat()


def derive_ex(market: str, record: str | None) -> str | None:
    if not record:
        return None
    rules = markets()[market]["ex_date_rule"]
    for r in rules:
        lo, hi = str(r["from"]), str(r["to"]) if r["to"] else "9999"
        if lo <= record <= hi and r.get("offset_bdays") is not None:
            return bday_shift(record, r["offset_bdays"]) if r["offset_bdays"] else record
    return bday_shift(record, -1)


def kind_class(kind: str | None) -> str:
    return kind if kind in ("special", "variable") else "regular"


def _usable_statements(con, ticker: str) -> list[dict]:
    """Rule statements, minus those a reviewer rejected, plus LLM statements a reviewer accepted."""
    decided = rows(con, "SELECT rule_ids, llm_ids, decision FROM review WHERE ticker=? AND decision IS NOT NULL", (ticker,))
    drop, add = set(), set()
    for d in decided:
        r_ids = {int(x) for x in (d["rule_ids"] or "").split(",") if x}
        l_ids = {int(x) for x in (d["llm_ids"] or "").split(",") if x}
        if d["decision"] in ("accept_llm", "reject_both"):
            drop |= r_ids
        if d["decision"] == "accept_llm":
            add |= l_ids
    sts = rows(con, """
        SELECT s.*, f.filing_date, f.url, f.title, f.form FROM statements s JOIN filings f USING (accession)
        WHERE s.ticker=? AND (s.method IN ('rule','xbrl') OR s.id IN (%s))
        ORDER BY f.filing_date, f.accepted_at, s.id""" % (",".join(map(str, add)) or "NULL"), (ticker,))
    return [s for s in sts if s["id"] not in drop]


def resolve_ticker(con, c: dict) -> int:
    ticker, market = c["ticker"], c["market"]
    sts = _usable_statements(con, ticker)
    xbrl = [s for s in sts if s["method"] == "xbrl"]
    sts = [s for s in sts if s["method"] != "xbrl"]
    events: list[dict] = []

    def new_event(s, status):
        ev = {"kind": s["kind"] or "unknown", "status": status, "amount": s["amount"], "currency": s["currency"],
              "unit": s["unit"], "ex_date": s["ex_date"], "record_date": s["record_date"], "pay_date": s["pay_date"],
              "first_seen": s["filing_date"], "versions": []}
        events.append(ev)
        return ev

    def add_version(ev, s, change):
        if any(v["statement_id"] == s["id"] for v in ev["versions"]):
            return
        ev["versions"].append({"statement_id": s["id"], "known_at": s["filing_date"], "change": change})

    def change_for(ev, s):
        if s["status"] in ("cancelled", "suspended", "forecast", "proposed", "approved"):
            if s["status"] in ("proposed", "approved", "forecast") and ev["amount"] is not None and s["amount"] is not None \
                    and abs(ev["amount"] - s["amount"]) > 1e-9:
                return f"{s['status']} (amount changed)"
            return s["status"]
        if ev["amount"] is not None and s["amount"] is not None and abs(ev["amount"] - s["amount"]) > 1e-9:
            return "amended"
        for k in ("record_date", "pay_date", "ex_date"):
            if ev[k] and s[k] and ev[k] != s[k]:
                return "amended"
        return "confirmed"

    def apply(ev, s):
        if s["status"] in ("cancelled", "suspended"):
            ev["status"] = s["status"]
            return
        if ev["status"] == "cancelled":
            return  # later filings citing a cancelled dividend don't revive it
        if s["status"] != "forecast" or ev["status"] in ("forecast",):
            if s["amount"] is not None:
                ev["amount"], ev["currency"], ev["unit"] = s["amount"], s["currency"], s["unit"]
        for k in ("ex_date", "record_date", "pay_date"):
            if s[k]:
                ev[k] = s[k]
        if s["kind"] and s["kind"] not in ("unknown",) and ev["kind"] in ("unknown", "regular"):
            ev["kind"] = s["kind"]
        if s["status"] in ("declared", "approved"):
            ev["status"] = "declared"
        elif s["status"] == "proposed" and ev["status"] in ("forecast", "proposed"):
            ev["status"] = "proposed"

    dated = [s for s in sts if s["amount"] is not None and (s["pay_date"] or s["record_date"])]
    undated = [s for s in sts if s["amount"] is not None and not (s["pay_date"] or s["record_date"])
               and (s["status"] in ("proposed", "approved", "forecast") or (s["status"] == "declared" and market != "US"))]
    status_only = [s for s in sts if s["status"] in ("cancelled", "suspended") and
                   (s["amount"] is None or not (s["pay_date"] or s["record_date"]))]

    # 1. dated statements
    for s in dated:
        # a statement whose dates are long before the filing is a historical mention, not news
        key_date = s["pay_date"] or s["record_date"]
        historical = key_date < (date.fromisoformat(s["filing_date"]) - timedelta(days=120)).isoformat()
        match = None
        for ev in events:
            if kind_class(ev["kind"]) != kind_class(s["kind"]) and not (s["kind"] == "unknown" or ev["kind"] == "unknown"):
                continue
            if ev["currency"] and s["currency"] and ev["currency"] != s["currency"]:
                continue
            if (s["pay_date"] and ev["pay_date"] == s["pay_date"]) or (s["record_date"] and ev["record_date"] == s["record_date"]):
                match = ev
                break
        if match is None and historical:
            continue  # an old dividend cited later can confirm an event, never create one
        if match is None:
            ev = new_event(s, "declared" if s["status"] not in ("forecast", "proposed", "cancelled") else s["status"])
            add_version(ev, s, "new" if s["status"] in ("declared", "approved", "mention") else s["status"])
        else:
            add_version(match, s, change_for(match, s))
            apply(match, s)

    # 2. undated proposals / forecasts -> next dated event of the same kind class and currency
    for s in undated:
        cands = [ev for ev in events if ev["currency"] == s["currency"] and (ev["record_date"] or ev["pay_date"])
                 and s["filing_date"] <= (ev["record_date"] or ev["pay_date"]) <= (date.fromisoformat(s["filing_date"]) + timedelta(days=270)).isoformat()
                 and (kind_class(ev["kind"]) == kind_class(s["kind"]) or s["kind"] == "unknown")]
        cands.sort(key=lambda ev: ev["record_date"] or ev["pay_date"])
        same_amount = [ev for ev in cands if ev["amount"] is not None and abs(ev["amount"] - s["amount"]) < 1e-9]
        if s["status"] == "declared":
            cands = same_amount          # an undated declaration must match on amount, or it's someone else's
        elif s["status"] in ("proposed", "approved"):
            cands = same_amount or cands
        if cands:
            add_version(cands[0], s, change_for(cands[0], s))
        elif s["status"] in ("proposed", "forecast"):
            # nothing dated yet: a pending dividend (e.g. proposed, awaiting the AGM)
            pend = [ev for ev in events if not (ev["record_date"] or ev["pay_date"]) and ev["currency"] == s["currency"]
                    and kind_class(ev["kind"]) == kind_class(s["kind"])
                    and (date.fromisoformat(s["filing_date"]) - date.fromisoformat(ev["first_seen"])).days < 200]
            if pend:
                add_version(pend[-1], s, change_for(pend[-1], s))
                if s["amount"] is not None:
                    pend[-1]["amount"] = s["amount"]
            else:
                ev = new_event(s, s["status"])
                add_version(ev, s, s["status"])

    # 2b. XBRL quarterly facts: confirm the text-sourced event in that quarter, or fill the gap
    for s in xbrl:
        hi = (date.fromisoformat(s["period_end"]) + timedelta(days=5)).isoformat()
        inq = [ev for ev in events if ev["kind"] not in ("policy", "special") and s["period_start"] <= ev["first_seen"] <= hi]
        if inq:
            total = sum(ev["amount"] or 0 for ev in inq)
            add_version(inq[-1], s, "xbrl confirms" if abs(total - s["amount"]) < 0.006 else "xbrl differs")
        elif s["amount"] and s["amount"] > 0:
            ev = new_event(s, "declared")
            add_version(ev, s, "new (xbrl only)")

    # 3. cancellations / suspensions without dates: attach to ONE event
    def days(a, b):
        return (date.fromisoformat(a) - date.fromisoformat(b)).days

    for s in status_only:
        fd = s["filing_date"]
        # (a) a later statement repeating a cancellation we already recorded
        already = [ev for ev in events if ev["status"] == s["status"] and ev["versions"]
                   and any(abs(days(fd, v["known_at"])) <= 120 for v in ev["versions"])
                   and (s["amount"] is None or ev["amount"] is None or abs(ev["amount"] - s["amount"]) < 1e-9)]
        # (b) the most recent unpaid event announced before this filing (same amount if one is given)
        # a dividend can't be newly cancelled after its pay date (3 days' grace for filing lag)
        pending = [ev for ev in events if ev["kind"] != "policy" and ev["first_seen"] <= fd and ev["status"] != "cancelled"
                   and (ev["pay_date"] is None or days(ev["pay_date"], fd) >= -3)
                   and (s["amount"] is None or (ev["amount"] is not None and abs(ev["amount"] - s["amount"]) < 1e-9))]
        target = (already or None) and already[-1]
        if s["status"] == "suspended":
            pending = []  # a suspension is about future dividends: a policy marker, not a change to a past event
        if target is None and pending:
            target = sorted(pending, key=lambda ev: ev["first_seen"])[-1]
        if target is not None:
            add_version(target, s, s["status"])
            if s["status"] == "cancelled" or target["kind"] == "policy":
                target["status"] = s["status"]
            continue
        policy = [ev for ev in events if ev["kind"] == "policy" and ev["status"] == s["status"] and 0 <= days(fd, ev["first_seen"]) <= 180]
        if policy:
            add_version(policy[-1], s, s["status"])
        else:
            ev = new_event(s, s["status"])
            ev["kind"], ev["amount"], ev["currency"] = "policy", None, None
            add_version(ev, s, s["status"])

    # finalise and write
    today = date.today().isoformat()
    splits = sorted(c.get("splits", []), key=lambda x: str(x["date"]))
    con.execute("DELETE FROM versions WHERE event_id IN (SELECT id FROM events WHERE ticker=?)", (ticker,))
    con.execute("DELETE FROM events WHERE ticker=?", (ticker,))
    for ev in events:
        ev["versions"].sort(key=lambda v: (v["known_at"], v["statement_id"]))
        ev["first_seen"] = ev["versions"][0]["known_at"]
        ex_derived = 0
        if not ev["ex_date"] and ev["record_date"]:
            ev["ex_date"], ex_derived = derive_ex(market, ev["record_date"]), 1
        if ev["status"] == "declared" and ev["pay_date"] and ev["pay_date"] < today:
            ev["status"] = "paid"
        ref = ev["ex_date"] or ev["pay_date"] or ev["first_seen"]
        factor = 1.0
        for sp in splits:
            if str(sp["date"]) > ref:
                factor *= sp["ratio"]
        adj = round(ev["amount"] / factor, 6) if ev["amount"] is not None else None
        cur = con.execute(
            "INSERT INTO events (ticker,market,kind,status,amount,currency,unit,ex_date,ex_date_derived,record_date,"
            "pay_date,first_seen,last_changed,n_versions,split_adj_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ticker, market, ev["kind"], ev["status"], ev["amount"], ev["currency"], ev["unit"], ev["ex_date"], ex_derived,
             ev["record_date"], ev["pay_date"], ev["first_seen"], ev["versions"][-1]["known_at"], len(ev["versions"]), adj))
        eid = cur.lastrowid
        for i, v in enumerate(ev["versions"]):
            con.execute("INSERT INTO versions VALUES (?,?,?,?,?)", (eid, i, v["statement_id"], v["known_at"], v["change"]))
    con.commit()
    return len(events)


def resolve_all(log=print) -> None:
    from .checks import run_checks
    from .forecast import run_forecasts
    con = connect()
    for c in companies():
        n = resolve_ticker(con, c)
        log(f"resolve {c['ticker']:6} events={n}")
    run_checks(con)
    run_forecasts(con)
    log("checks + forecasts done")
