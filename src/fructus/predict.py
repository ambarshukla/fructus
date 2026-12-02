"""Dividend projections, a self-scoring forecast ledger, and a cut/suspension risk scorecard.

Three parts, all point-in-time (a forecast "made at" T uses only what was public on T):

1. PROJECTIONS: for each company, the next 4 regular dividends: when (pay or record date, with a
   +/- window) and how much (with a +/- range). Several amount models run side by side:
     no_change      the latest dividend, unchanged
     seasonal_slot  the same slot last cycle (e.g. last year's final), grown at the recent yoy rate
     annual_raise   the latest dividend, raised by the last raise % when its anniversary comes round
     payout_ratio   (US) long-run payout ratio x trailing-12-month EPS from the issuer's XBRL
     guidance       a dividend the company has already proposed / forecast but not yet declared
   One is "chosen" per company by a fixed rule (below), so the scoreboard measures a policy, not
   hindsight. Every projection carries plain-English reasons and source links.

2. LEDGER + BACKTEST: walk forward through history. At each moment a new dividend became public,
   project the next 4, then score against what actually happened: % error, days off, whether it
   landed inside the stated range, or whether the dividend was cancelled instead. Ranges themselves
   are point-in-time: built only from errors of forecasts already resolved by that date.
   Live projections are stored forever and scored when the real declaration arrives.
   Storage is append-only: a projection row is never changed; each predict run appends its scores to
   `projection_scores` and its backtest under its own run id (the pages read the latest run).

3. RISK SCORECARD (not a classifier: far too few cuts to train one): payout ratio, EPS trend,
   recent cuts, and dividend-related wording in filings ("suspend", "review the dividend",
   "regulator"...). Backtested quarterly against cuts, cancellations and suspensions in the next year.
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import date, timedelta

from . import sec
from .db import Run, connect, money, rows
from .matcher import derive_ex
from .rules import split_sentences
from .settings import CODE_VERSION

HORIZONS = 4
MODELS = ("no_change", "seasonal_slot", "annual_raise", "payout_ratio", "guidance")
ONE_OFF_RAISE = 0.20   # annual_raise: a bigger step is a reset, not repeated (see project_issuer)

# --------------------------------------------------------------------------- small helpers


def d(s: str) -> date:
    return date.fromisoformat(s)


def days(a: str, b: str) -> int:
    return (d(a) - d(b)).days


def add_years(s: str, n: int) -> str:
    x = d(s)
    try:
        y = x.replace(year=x.year + n)
    except ValueError:  # 29 Feb
        y = x.replace(year=x.year + n, day=28)
    while y.weekday() >= 5:  # pay dates fall on business days
        y += timedelta(days=1)
    return y.isoformat()


def shift(s: str, n: int) -> str:
    return (d(s) + timedelta(days=n)).isoformat()


def pct(values: list[float], q: float) -> float:
    v = sorted(values)
    if not v:
        return 0.0
    i = min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))
    return v[i]


SYM = {"USD": "$", "GBP": "£", "EUR": "€", "JPY": "¥", "KRW": "₩"}


def fmt(v: float | None, ccy: str | None) -> str:
    if v is None:
        return "—"
    s = SYM.get(ccy or "", (ccy or "") + " ")
    if ccy in ("JPY", "KRW"):
        return f"{s}{v:,.0f}" if abs(v - round(v)) < 1e-9 else f"{s}{v:,.2f}"
    return f"{s}{v:,.4f}".rstrip("0").rstrip(".") if v < 0.1 else f"{s}{v:,.2f}" if v >= 1 else f"{s}{v:,.3f}".rstrip("0")


def kclass(kind: str) -> str | None:
    if kind == "policy":
        return None
    return kind if kind in ("special", "variable") else "regular"


def anchor(e: dict) -> str | None:
    return e["pay_date"] or e["record_date"] or e["ex_date"]


def split_factor(c: dict, when: str) -> float:
    """Divide a per-share value dated `when` by this to restate it in today's share count."""
    f = 1.0
    for sp in c.get("splits", []) or []:
        if str(sp["date"]) > when:
            f *= sp["ratio"]
    return f


def src_of(v: dict, label: str) -> dict:
    return {"label": label, "accession": v["accession"], "statement_id": v["statement_id"]}


# --------------------------------------------------------------------------- data, as known at a date


def issuers(con) -> list[dict]:
    """Companies as the forecasting code expects them: ticker, name, market, windows, splits."""
    out = rows(con, "SELECT issuer_id, ticker, name, market, windows FROM v_issuers ORDER BY ticker")
    sp = rows(con, "SELECT issuer_id, effective_date AS date, ratio FROM splits ORDER BY effective_date")
    for c in out:
        c["splits"] = [x for x in sp if x["issuer_id"] == c["issuer_id"]]
    return out


def load_events(con, c: dict) -> list[dict]:
    evs = rows(con, "SELECT * FROM v_events WHERE issuer_id=%s", (c["issuer_id"],))
    # versions as readings: retracted readings and split restatements carry no amount of their own
    vers = rows(con, """SELECT v.event_id, v.known_at, v.change, s.statement_id, s.method,
                               CASE s.status WHEN 'company_forecast' THEN 'forecast' ELSE s.status END AS status,
                               s.amount, s.accession, s.quote
                        FROM v_versions v JOIN statements s USING (statement_id) JOIN events e USING (event_id)
                        WHERE e.issuer_id=%s AND s.superseded_at IS NULL AND v.change_type NOT IN ('retracted', 'restated_for_split')
                          AND NOT EXISTS (SELECT 1 FROM event_versions r WHERE r.event_id=v.event_id
                                          AND r.statement_id=v.statement_id AND r.change='retracted' AND r.seq > v.seq)
                        ORDER BY v.event_id, v.seq""", (c["issuer_id"],))
    by = {}
    for v in vers:
        by.setdefault(v["event_id"], []).append(v)
    for e in evs:
        e["versions"] = by.get(e["id"], [])
        e["cls"] = kclass(e["kind"])
        e["anchor"] = anchor(e)
        e["ratio"] = (e["split_adj_amount"] / e["amount"]) if e["amount"] else 1.0
    return evs


def state_at(e: dict, t: str) -> dict | None:
    """Replay an event's versions up to knowledge time t: was it known, how much, cancelled yet?"""
    vs = [v for v in e["versions"] if v["known_at"] <= t]
    if not vs:
        return None
    if any(v["change"].startswith("cancel") for v in vs):
        status = "cancelled"
    else:
        status = "firm" if any(v["status"] not in ("forecast", "proposed") for v in vs) else "pending"
    firm = [v for v in vs if v["amount"] is not None and v["method"] != "xbrl" and v["status"] not in ("forecast", "proposed", "cancelled", "suspended")]
    soft = [v for v in vs if v["amount"] is not None and v["status"] in ("forecast", "proposed")]
    raw = firm[-1]["amount"] if firm else soft[-1]["amount"] if soft else e["amount"]
    return {"status": status, "adj": raw * e["ratio"] if raw is not None else None, "first": vs[0], "latest": vs[-1]}


def eps_facts(con, issuer_id: int) -> list[dict]:
    """EPS facts, as first reported. Unit must be USD/shares: a few filers tag per-share values 'pure'."""
    q = """SELECT period_start, period_end, value, filed, accession FROM xbrl_facts WHERE issuer_id=%s AND concept=%s
           AND unit='USD/shares' AND period_start IS NOT NULL ORDER BY filed, fact_id"""
    return rows(con, q, (issuer_id, "EarningsPerShareDiluted")) or rows(con, q, (issuer_id, "EarningsPerShareBasic"))


def ttm_eps(c: dict, facts: list[dict], t: str) -> tuple[float, dict] | None:
    """Trailing-12-month diluted EPS known at t, restated to today's share count.
    TTM = last fiscal year + current year-to-date - same period a year earlier (standard construction)."""
    known = [f for f in facts if f["filed"] <= t]
    if not known:
        return None
    dur = lambda f: days(f["period_end"], f["period_start"])  # noqa: E731
    # first-filed value per period (later filings restate after splits; we restate ourselves)
    first: dict[tuple, dict] = {}
    for f in known:
        first.setdefault((f["period_start"], f["period_end"]), f)
    fy = [f for f in first.values() if 350 <= dur(f) <= 380]
    if not fy:
        return None
    F = max(fy, key=lambda f: f["period_end"])
    adj = lambda f: f["value"] / split_factor(c, f["period_end"])  # noqa: E731
    ytd = [f for f in first.values() if 80 <= dur(f) <= 290 and f["period_start"] > F["period_end"] and days(f["period_start"], F["period_end"]) < 20]
    if ytd:
        Y = max(ytd, key=lambda f: f["period_end"])
        prior = [f for f in first.values() if abs(dur(f) - dur(Y)) <= 12 and 340 <= days(Y["period_end"], f["period_end"]) <= 390]
        if prior:
            P = prior[0]
            return adj(F) + adj(Y) - adj(P), {"accession": Y["accession"], "desc": f"FY to {F['period_end']} + YTD to {Y['period_end']} - YTD to {P['period_end']}"}
    return adj(F), {"accession": F["accession"], "desc": f"fiscal year to {F['period_end']}"}


# --------------------------------------------------------------------------- projection


def periods_per_year(hist: list[dict], base_anchor: str | None = None) -> int:
    """Dividends per year = how many fell in the 12 months up to the latest one (robust to old gaps in the
    scanned history). Snapped to 1, 2, 4 or 12."""
    base = base_anchor or hist[-1]["anchor"]
    lo = shift(add_years(base, -1), 20)
    n = sum(1 for e in hist if lo < e["anchor"] <= base)
    return min((1, 2, 4, 12), key=lambda p: abs(p - max(n, 1)))


def has_full_cycle(hist: list[dict], base_anchor: str) -> bool:
    """Is the dividend one year before the latest known one in the history? Without it the cadence
    can't be read from the data, so no projection is made (counted as reduced coverage)."""
    return year_before(hist, base_anchor, 45) is not None


def year_before(hist: list[dict], when: str, tol: int) -> dict | None:
    """The dividend whose date is closest to one year before `when` (within tol days)."""
    target = add_years(when, -1)
    best = min(hist, key=lambda e: abs(days(e["anchor"], target)), default=None)
    return best if best and abs(days(best["anchor"], target)) <= tol else None


def project(c: dict, hist: list[dict], pending: list[dict], t: str, facts: list[dict], cls: str, base_anchor: str) -> list[dict]:
    """Projections for the next HORIZONS dividends, one row per (horizon, model)."""
    market = c["market"]
    p = periods_per_year(hist, base_anchor)
    last = hist[-1]
    ccy = last["currency"]
    out = []

    gap = 365 / p
    tol = int(gap * 0.45)
    # same-slot pairs (a dividend and the one ~a year later), matched by date, not position
    pairs = []
    for e in hist[-(3 * p + 1):]:
        prev = year_before([x for x in hist if x["anchor"] < e["anchor"]], e["anchor"], tol)
        if prev:
            pairs.append((prev, e))
    yoy = [days(b["anchor"], add_years(a["anchor"], 1)) for a, b in pairs[-8:]]
    win = int(max(3, pct([abs(x) for x in yoy], 0.8))) if len(yoy) >= 2 else 14
    rec_lag = [days(e["pay_date"], e["record_date"]) for e in hist[-8:] if e["pay_date"] and e["record_date"]]
    ann_lag = [days(e["anchor"], e["first_seen"]) for e in hist[-8:]]
    growth = statistics.median([b["adj"] / a["adj"] - 1 for a, b in pairs[-2 * p:] if a["adj"]]) if pairs else 0.0
    growth = max(-0.5, min(0.5, growth))

    raises = [i for i in range(1, len(hist)) if hist[i]["adj"] > hist[i - 1]["adj"] * 1.001]

    # payout ratio (US): long-run payout x current TTM EPS
    payout = None
    if market == "US" and facts and cls == "regular":
        now = ttm_eps(c, facts, t)
        hist_payouts = []
        for back in (365, 730, 1095):
            tb = shift(t, -back)
            e_b = ttm_eps(c, facts, tb)
            div_b = sum(e["adj"] for e in hist if shift(tb, -365) < e["first_seen"] <= tb)
            if e_b and e_b[0] > 0 and div_b > 0:
                hist_payouts.append(div_b / e_b[0])
        if now and hist_payouts:
            payout = {"eps": now[0], "eps_src": now[1], "target": statistics.median(hist_payouts), "n": len(hist_payouts)}

    # base_anchor: the latest dividend date known at t (cancelled ones included), shared with the scorer,
    # so "k ahead" means the same thing to both
    for k in range(1, HORIZONS + 1):
        yrs = 1 + (k - 1) // p
        guess = shift(base_anchor, round(k * gap))               # where the usual spacing puts it
        # the same slot `yrs` years before the target (for annual payers 2+ years out, the nearer ones aren't known yet)
        analog = year_before(hist, add_years(guess, -(yrs - 1)), tol)
        a_type = "pay" if (analog or last)["pay_date"] else "record"
        if analog:
            a_date = add_years(analog["anchor"], yrs)
            timing_why = (f"{c['name']} pays about {p}x a year. The matching dividend {yrs} year{'s' if yrs > 1 else ''} earlier was "
                          f"{'paid' if a_type == 'pay' else 'on record'} on {analog['anchor']}, so the same date is projected, moved to a weekday. "
                          f"Window ±{win} days = how far same-slot dates have moved year to year (80th percentile).")
        else:
            a_date, analog = guess, None
            timing_why = (f"{c['name']} pays about {p}x a year, but no dividend was found about a year before this slot (a gap in the "
                          f"extracted history), so it is projected {round(gap)} days apart from the last known one. Window ±{win} days.")
        rec = shift(a_date, -int(statistics.median(rec_lag))) if a_type == "pay" and rec_lag else (a_date if a_type == "record" else None)
        ex = derive_ex(market, rec) if rec else None
        ann = shift(a_date, -int(statistics.median(ann_lag))) if ann_lag else None
        base = {"horizon": k, "currency": ccy, "anchor_type": a_type, "anchor_date": a_date, "anchor_lo": shift(a_date, -win),
                "anchor_hi": shift(a_date, win), "record_date": rec, "ex_date": ex, "announce_date": ann}

        cands: dict[str, tuple[float, list[str], list[dict]]] = {}
        cands["no_change"] = (last["adj"], [f"Latest dividend {fmt(last['adj'], ccy)} (made public {last['first_seen']}) assumed unchanged."],
                              [src_of(last["src"], "latest dividend")])
        if analog and len(hist) > p:
            v = analog["adj"] * (1 + growth) ** yrs
            cands["seasonal_slot"] = (v, [f"Same slot last cycle: {fmt(analog['adj'], ccy)} ({analog['anchor']}).",
                                          f"Grown by the median year-on-year change of recent same-slot pairs ({growth:+.1%}) for {yrs} year{'s' if yrs > 1 else ''}."],
                                      [src_of(analog["src"], "same slot last cycle")])
        if raises:
            r = raises[-1]
            g = hist[r]["adj"] / hist[r - 1]["adj"] - 1
            T = len(hist) - 1 + k
            # a step above ONE_OFF_RAISE is a reset (a merger, a new payout policy), not a habit: it is not repeated
            # a year later. Devon's +33% in 2026 had every forecast jumping again to $0.427.
            one_off = g > ONE_OFF_RAISE
            crossings = 0 if one_off else sum(1 for m in range(1, 9) if len(hist) - 1 < r + p * m <= T)
            v = last["adj"] * (1 + g) ** crossings
            why = [f"Last raise: {fmt(hist[r - 1]['adj'], ccy)} → {fmt(hist[r]['adj'], ccy)} ({g:+.1%}), made public {hist[r]['first_seen']}."]
            if one_off:
                why.append(f"A step of more than {ONE_OFF_RAISE:.0%} is treated as a one-off reset, not a yearly habit, so the latest amount is kept.")
            else:
                why.append(f"Its anniversary falls within this horizon, so the same raise is applied ({crossings}x)." if crossings
                           else "No raise anniversary falls before this dividend, so the latest amount is kept.")
            cands["annual_raise"] = (v, why, [src_of(hist[r]["src"], "last raise")])
        else:
            cands["annual_raise"] = (last["adj"], ["No raise in the known history, so the latest amount is kept."], [src_of(last["src"], "latest dividend")])
        if payout and payout["eps"] > 0:
            v = payout["target"] * payout["eps"] / p
            cands["payout_ratio"] = (v, [f"Trailing-12-month diluted EPS {fmt(payout['eps'], ccy)} ({payout['eps_src']['desc']}, issuer's XBRL).",
                                         f"Long-run payout ratio {payout['target']:.0%} (median of {payout['n']} yearly readings), "
                                         f"so {payout['target']:.0%} x EPS / {p} payments a year."],
                                     [{"label": "EPS (XBRL)", "accession": payout["eps_src"]["accession"], "statement_id": None}])
        # guidance: a dividend already proposed / forecast at t that this projection lines up with
        g_match = None
        for e in pending:
            if e["adj"] is None:
                continue
            if (e["anchor"] and abs(days(e["anchor"], a_date)) <= 60) or (not e["anchor"] and k == 1):
                g_match = e
                break
        if g_match:
            q = g_match["src"]
            cands["guidance"] = (g_match["adj"], [f"The company has already {q['status'] if q['status'] in ('proposed', 'forecast') else 'announced'} "
                                                  f"{fmt(g_match['adj'], ccy)} for this dividend (made public {q['known_at']}).",
                                                  f"Quote: “{(q['quote'] or '')[:160]}”"],
                                 [src_of(q, "company's own proposal / forecast")])

        # fixed choice rule (a policy, not hindsight)
        if "guidance" in cands:
            chosen, rule = "guidance", "the company's own proposal/forecast beats any model"
        elif cls == "variable":
            chosen, rule = "no_change", "variable dividends follow cash flow; nothing better than the latest amount without price data"
        elif market == "US" and p == 4:
            chosen, rule = "annual_raise", "US quarterly payers typically raise once a year"
        elif "seasonal_slot" in cands:
            chosen, rule = "seasonal_slot", "interim and final dividends differ in size, so compare like with like"
        else:
            chosen, rule = "no_change", "not enough history for anything else"
        for m, (v, why, srcs) in cands.items():
            out.append(base | {"model": m, "chosen": int(m == chosen), "amount": v,
                               "why": [timing_why] + why + ([f"Chosen because {rule}."] if m == chosen else []), "sources": srcs})
    return out


# --------------------------------------------------------------------------- walk-forward backtest


def series(c: dict, evs: list[dict], cls: str) -> list[dict]:
    s = [e for e in evs if e["cls"] == cls and e["anchor"]]
    if not s:
        return []
    ccys = [e["currency"] for e in s if e["currency"]]
    main = max(set(ccys), key=ccys.count) if ccys else None
    s = sorted([e for e in s if e["currency"] == main], key=lambda e: e["anchor"])
    # merge near-duplicates: the same dividend extracted twice, a few days apart; keep the better-attested one
    out: list[dict] = []
    for e in s:
        if out and days(e["anchor"], out[-1]["anchor"]) <= 20:
            if e["n_versions"] > out[-1]["n_versions"]:
                out[-1] = e
            continue
        out.append(e)
    return out


def known_history(E: list[dict], t: str):
    hist, pending, known = [], [], []
    for e in E:
        st = state_at(e, t)
        if not st:
            continue
        known.append(e)
        row = e | {"adj": st["adj"], "src": st["latest"] if st["status"] != "firm" else next(
            (v for v in reversed(e["versions"]) if v["known_at"] <= t and v["method"] != "xbrl"), st["first"])}
        if st["status"] == "firm" and st["adj"] is not None:
            hist.append(row)
        elif st["status"] == "pending":
            pending.append(row)
    return hist, pending, known


def score_against(c: dict, E: list[dict], proj: dict, base_anchor: str, policy_dates: list[str]) -> dict:
    """Score one projection against what actually happened (as known today)."""
    after = [e for e in E if e["anchor"] > base_anchor]
    k = proj["horizon"]
    if len(after) < k:
        # nothing yet: open, unless a suspension was announced after the forecast and before today
        sus = [x for x in policy_dates if x > proj["made_at"]]
        if sus and days(date.today().isoformat(), proj["anchor_date"]) > 60:
            return {"outcome": "suspended", "actual_status": f"suspension announced {sus[0]}"}
        return {"outcome": "open"}
    a = after[k - 1]
    st = state_at(a, "9999-12-31")
    ref = a["id"]   # the permanent event id
    if st["status"] == "cancelled":
        return {"outcome": "cancelled", "actual_status": "cancelled", "actual_anchor": a["anchor"], "actual_event_id": ref,
                "actual_amount": st["adj"]}
    if st["status"] != "firm" or st["adj"] is None:
        return {"outcome": "open"}
    same_type = proj["anchor_type"] == "pay" and a["pay_date"] or proj["anchor_type"] == "record" and a["record_date"]
    actual_date = (a["pay_date"] if proj["anchor_type"] == "pay" else a["record_date"]) if same_type else a["anchor"]
    out = {"outcome": "scored", "actual_status": "paid" if a["status"] == "paid" else a["status"], "actual_anchor": actual_date,
           "actual_amount": st["adj"], "actual_event_id": ref, "days_err": days(actual_date, proj["anchor_date"]),
           "ape": abs(proj["amount"] - st["adj"]) / st["adj"] if proj["amount"] is not None and st["adj"] else None}
    out["date_in_range"] = int(proj["anchor_lo"] <= actual_date <= proj["anchor_hi"])
    if proj.get("amount_lo") is not None:
        out["amount_in_range"] = int(proj["amount_lo"] - 1e-9 <= st["adj"] <= proj["amount_hi"] + 1e-9)
    return out


class Ranges:
    """Point-in-time amount ranges: the 80th-percentile error of forecasts (same market, model, horizon)
    whose outcome was already public when the new forecast is made."""

    def __init__(self):
        self.resolved: dict[tuple, list[tuple[str, float]]] = {}

    def add(self, key: tuple, resolved_at: str, ape: float):
        self.resolved.setdefault(key, []).append((resolved_at, ape))

    def width(self, key: tuple, t: str) -> tuple[float, int]:
        errs = [e for (when, e) in self.resolved.get(key, []) if when <= t]
        if len(errs) < 5:
            return 0.10, len(errs)
        return max(0.005, pct(errs, 0.8)), len(errs)


def policy_dates(con, c: dict) -> list[str]:
    """When dividend suspensions (issuer-level policy actions) became public."""
    return sorted(r["d"] for r in rows(con, """SELECT (first_known_at AT TIME ZONE 'America/New_York')::date AS d FROM policy_actions
                                               WHERE issuer_id=%s AND action='suspended' AND withdrawn_at IS NULL""", (c["issuer_id"],)))


def run_backtest(con, run_id: int, log=print) -> list[dict]:
    allp = []
    for c in issuers(con):
        evs = load_events(con, c)
        facts = eps_facts(con, c["issuer_id"]) if c["market"] == "US" else []
        pol = policy_dates(con, c)
        for cls in ("regular", "variable"):
            E = series(c, evs, cls)
            if len(E) < 4:
                continue
            for t in sorted({e["first_seen"] for e in E}):
                hist, pending, known = known_history(E, t)
                if len(hist) < 3:
                    continue
                base_anchor = max(e["anchor"] for e in known)
                if not has_full_cycle(hist, max(e["anchor"] for e in hist)):
                    continue
                for pj in project(c, hist, pending, t, facts, cls, base_anchor):
                    pj |= {"issuer_id": c["issuer_id"], "ticker": c["ticker"], "market": c["market"], "cls": cls, "made_at": t,
                           "base_anchor": base_anchor}
                    pj |= score_against(c, E, pj, base_anchor, pol)
                    allp.append(pj)
    # point-in-time ranges, in made_at order across all companies
    ranges = Ranges()
    allp.sort(key=lambda r: r["made_at"])
    first_seen_of = {r["id"]: r["first_seen"] for r in rows(con, "SELECT id, first_seen FROM v_events")}
    for r in allp:
        key = (r["market"], r["model"], r["horizon"])
        w, n = ranges.width(key, r["made_at"])
        r["amount_lo"], r["amount_hi"] = r["amount"] * (1 - w), r["amount"] * (1 + w)
        r["why"] = r["why"] + [f"Amount range ±{w:.1%}: 80th-percentile error of {n} earlier resolved {r['model']} forecasts "
                               f"({r['market']}, {r['horizon']} ahead)" + ("" if n >= 5 else ", too few yet, so a default 10%") + "."]
        if r.get("ape") is not None:
            r["amount_in_range"] = int(r["amount_lo"] - 1e-9 <= r["actual_amount"] <= r["amount_hi"] + 1e-9)
            ranges.add(key, first_seen_of.get(r.get("actual_event_id"), r["actual_anchor"]), r["ape"])
    write_projections(con, run_id, "backtest", allp)
    log(f"backtest: {len(allp)} projections, {sum(1 for r in allp if r['outcome'] == 'scored')} scored")
    return allp, ranges


PROJ_COLS = ["run_id", "mode", "code_version", "issuer_id", "series", "made_at", "base_anchor", "horizon", "model", "chosen",
             "amount", "amount_lo", "amount_hi", "currency", "anchor_type", "anchor_date", "anchor_lo", "anchor_hi", "record_date",
             "ex_date", "announce_date", "why", "sources"]
SCORE_KEYS = ("outcome", "actual_event_id", "actual_amount", "actual_anchor", "actual_status", "ape", "days_err",
              "amount_in_range", "date_in_range")


def write_projections(con, run_id: int, mode: str, ps: list[dict]) -> int:
    """Insert projections (never updated afterwards) and, for those already resolved, their score.
    A live projection for the same company, series, day, horizon and model already on record is kept
    as it was: the first forecast of the day stands."""
    n = 0
    for p in ps:
        r = p | {"run_id": run_id, "mode": mode, "code_version": CODE_VERSION, "series": p["cls"], "chosen": bool(p["chosen"]),
                 "amount": money(p["amount"]), "amount_lo": money(p.get("amount_lo")), "amount_hi": money(p.get("amount_hi")),
                 "why": json.dumps(p["why"], ensure_ascii=False), "sources": json.dumps(p["sources"])}
        got = con.execute(f"INSERT INTO projections ({','.join(PROJ_COLS)}) VALUES ({','.join(['%s'] * len(PROJ_COLS))}) "
                          "ON CONFLICT DO NOTHING RETURNING projection_id", tuple(r.get(k) for k in PROJ_COLS)).fetchone()
        if not got:
            continue
        n += 1
        if p.get("outcome") in ("scored", "cancelled", "suspended"):
            write_score(con, got["projection_id"], run_id, p)
    con.commit()
    return n


def write_score(con, projection_id: int, run_id: int, s: dict) -> None:
    v = {k: s.get(k) for k in SCORE_KEYS}
    v["actual_amount"] = money(v["actual_amount"])
    for k in ("amount_in_range", "date_in_range"):
        v[k] = None if v[k] is None else bool(v[k])
    con.execute(f"INSERT INTO projection_scores (projection_id, run_id, {','.join(SCORE_KEYS)}) "
                f"VALUES (%s,%s,{','.join(['%s'] * len(SCORE_KEYS))}) ON CONFLICT DO NOTHING", (projection_id, run_id, *v.values()))


# --------------------------------------------------------------------------- live projections + ledger scoring


def run_live(con, run_id: int, ranges: Ranges, log=print) -> int:
    today = date.today().isoformat()
    out = []
    cos = issuers(con)
    for c in cos:
        evs = load_events(con, c)
        facts = eps_facts(con, c["issuer_id"]) if c["market"] == "US" else []
        for cls in ("regular", "variable"):
            E = series(c, evs, cls)
            hist, pending, known = known_history(E, today)
            if len(hist) < 3:
                continue
            base_anchor = max(e["anchor"] for e in known)
            if not has_full_cycle(hist, max(e["anchor"] for e in hist)):
                continue
            for pj in project(c, hist, pending, today, facts, cls, base_anchor):
                key = (c["market"], pj["model"], pj["horizon"])
                w, n = ranges.width(key, today)
                pj |= {"issuer_id": c["issuer_id"], "ticker": c["ticker"], "market": c["market"], "cls": cls, "made_at": today,
                       "base_anchor": base_anchor,
                       "amount_lo": pj["amount"] * (1 - w), "amount_hi": pj["amount"] * (1 + w), "outcome": "open"}
                pj["why"] = pj["why"] + [f"Amount range ±{w:.1%}: 80th-percentile error of {n} resolved {pj['model']} "
                                         f"backtest forecasts ({c['market']}, {pj['horizon']} ahead)."]
                out.append(pj)
    n_new = write_projections(con, run_id, "live", out)
    # score every earlier live projection whose dividend has since become public (a new row; the projection is untouched)
    n_scored = 0
    for c in cos:
        evs = load_events(con, c)
        pol = policy_dates(con, c)
        for r in rows(con, """SELECT p.*, p.series AS cls FROM projections p WHERE p.mode='live' AND p.issuer_id=%s AND p.made_at<%s
                              AND NOT EXISTS (SELECT 1 FROM projection_scores s WHERE s.projection_id=p.projection_id)""",
                      (c["issuer_id"], today)):
            E = series(c, evs, r["cls"])
            s = score_against(c, E, r, r["base_anchor"], pol)
            if s["outcome"] != "open":
                if s.get("ape") is not None:
                    s["amount_in_range"] = int(r["amount_lo"] - 1e-9 <= s["actual_amount"] <= r["amount_hi"] + 1e-9)
                write_score(con, r["projection_id"], run_id, s)
                n_scored += 1
    con.commit()
    log(f"live: {n_new} new projections today ({len(out) - n_new} already on record); {n_scored} earlier live projections newly scored")
    return len(out)


# --------------------------------------------------------------------------- risk scorecard

RISK_LEXICON = [  # (signal, weight, pattern); the sentence must mention a dividend
    ("suspend", 3, re.compile(r"suspen\w*", re.I)),
    ("cancel", 3, re.compile(r"\bcancel\w*\b.{0,40}dividend|dividend.{0,40}\bcancel\w*|not to pay|will not pay", re.I)),
    ("reduce", 3, re.compile(r"\b(reduc\w*|lower\w*|cut|rebas\w*|re-bas\w*|reset)\b.{0,30}dividend|dividend.{0,30}\b(reduc\w*|cut|rebas\w*|reset)\b", re.I)),
    ("review_policy", 2, re.compile(r"review\w*.{0,30}dividend (policy|level)|reassess\w*.{0,30}dividend|dividend policy.{0,40}review", re.I)),
    ("preserve_capital", 2, re.compile(r"(preserv|conserv|protect)\w* (cash|capital|liquidity|the balance sheet)", re.I)),
    ("regulator", 1, re.compile(r"\b(regulator\w*|PRA|Prudential Regulation|supervis\w*(?!\s+board)|Federal Reserve|central bank|ECB)\b", re.I)),
    ("raise", -1, re.compile(r"\b(rais\w*|increas\w*|grow\w*)\b.{0,30}dividend|progressive dividend|consecutive year", re.I)),
]
BOILERPLATE = re.compile(r"no assurance|cannot assure|can be no|may not (?:be able to )?(?:pay|declare)|risk factors|forward-looking|"
                         r"could (?:reduce|suspend)|may (?:reduce|suspend|change)|there can be|subject to the discretion|"
                         # hypotheticals and conditions (D-030): "could undertake other measures ... such as ... reducing or not
                         # declaring future dividends" (Disney 10-K), "the amount of dividends may be reduced or limited if the
                         # capital ratios ..." (KB)
                         r"\b(?:could|may|might)\b[^.]{0,160}\b(?:reduc\w*|not declaring|suspend\w*|cut\w*)\b|"
                         r"\bmay be (?:reduced|limited|suspended|cancelled|canceled|cut)\b|"
                         # cash-flow narrative: "$0.8 billion in dividend payments further reduced cash" (3M)
                         r"reduced (?:our )?cash|cash (?:was )?reduced", re.I)
SHARE_CANCEL = re.compile(r"(share|stock)s?\b.{0,60}cancel|cancel\w*.{0,30}(shares|stock)|buy-?back|repurchase|treasury", re.I)
# employee-award plumbing, not the shareholders' dividend: "... ending on the date that such RSU vests or is cancelled
# ('Dividend Equivalents')" (a GE 10-Q, 2026) scored GE's risk as elevated
NOT_SHAREHOLDER = re.compile(r"dividend equivalent|\bRSUs?\b|restricted stock|performance (?:share|stock) units?|stock options?|"
                             # preferred stock and debt terms: "We will not pay interest ... on any dividend payment that
                             # may be in arrears on the Series A" (AT&T 10-K boilerplate) scored AT&T's risk as high
                             r"prefer(?:red|ence)\b|\bSeries [A-Z]\b|\barrears\b|\bnotes? due\b|debentures?|"
                             # a stock dividend creating a share class (Meta's Class C), employee awards in other words
                             # ("share units ... suspension, forfeiture, or clawback": Deutsche Bank), award agreements
                             r"\bstock dividend\b|share units?|forfeiture|clawback|\bParticipant\b", re.I)
# A supervisor approving capital returns is not a restriction: "we received supervisory authorization for a EUR 1bn share
# buyback" (Deutsche Bank) scored +1 "regulator" (D-031). Only the regulator signal is dropped; a cut in the same sentence
# still counts.
REGULATOR_APPROVAL = re.compile(r"(?:supervisory|regulatory)\s+(?:approval|authori[sz]ation|consent)|"
                                r"(?:approv\w*|authori[sz]\w*|consent\w*)\b[^.]{0,40}\b(?:buy-?back|repurchase)|"
                                # capital accounting: "net profit ... after regulatory deductions for future dividends"
                                r"regulatory deductions?", re.I)


def lexicon_version() -> str:
    import hashlib
    src = repr([(n, w, rx.pattern) for n, w, rx in RISK_LEXICON]) + BOILERPLATE.pattern + SHARE_CANCEL.pattern + NOT_SHAREHOLDER.pattern + REGULATOR_APPROVAL.pattern
    return "risk@" + hashlib.sha256(src.encode()).hexdigest()[:10]


def sentence_signals(s: str) -> list[str]:
    """The risk signals one sentence carries: it must be about the shareholders' dividend, not boilerplate, a
    hypothetical, employee awards or preferred stock."""
    if len(s) > 700 or "dividend" not in s.lower() or BOILERPLATE.search(s) or NOT_SHAREHOLDER.search(s):
        return []
    return [sig for sig, _, rx in RISK_LEXICON if rx.search(s)
            and not (sig in ("cancel", "suspend") and SHARE_CANCEL.search(s))
            and not (sig == "regulator" and REGULATOR_APPROVAL.search(s))]


def build_signals(con, run_id: int | None = None, log=print) -> int:
    """Scan dividend filings this lexicon version has not scanned yet. Append-only: a changed lexicon is
    a new version, scanned afresh beside the old one's results."""
    ver = lexicon_version()
    n = 0
    for f in rows(con, """SELECT f.accession, i.cik FROM filings f JOIN issuers i USING (issuer_id)
                          WHERE f.mentions_dividend AND NOT EXISTS
                            (SELECT 1 FROM extractions x WHERE x.accession=f.accession AND x.extractor=%s)""", (ver,)):
        text, _ = sec.filing_text(f["cik"], f["accession"])
        found: dict[str, str] = {}
        for s in split_sentences(text):
            for sig in sentence_signals(s):
                found.setdefault(sig, s[:400])
        for sig, q in found.items():
            w = next(w for name, w, _ in RISK_LEXICON if name == sig)
            con.execute("INSERT INTO risk_signals (accession, signal, lexicon_version, weight, quote) VALUES (%s,%s,%s,%s,%s) "
                        "ON CONFLICT DO NOTHING", (f["accession"], sig, ver, w, q))
            n += 1
        con.execute("INSERT INTO extractions (accession, extractor, n_statements, run_id) VALUES (%s,%s,%s,%s)",
                    (f["accession"], ver, len(found), run_id))
        con.commit()
    log(f"risk signals: {n} (filing, signal) pairs")
    return n


def adverse_events(c: dict, evs: list[dict], suspensions: list[str]) -> list[tuple[str, str]]:
    """Cuts, cancellations and suspensions, dated by when they became public."""
    out = [(d_, "suspension announced") for d_ in suspensions]
    for e in evs:
        if e["status"] == "cancelled":
            when = next((v["known_at"] for v in e["versions"] if v["change"].startswith("cancel")), e["first_seen"])
            out.append((when, f"{fmt(e['amount'], e['currency'])} dividend cancelled"))
    E = series(c, evs, "regular")
    firm = [x for x in E if x["status"] in ("paid", "declared") and x["split_adj_amount"]]
    p = periods_per_year([x | {"anchor": x["anchor"]} for x in firm]) if len(firm) > 2 else 1
    for i in range(1, len(firm)):
        if p in (1, 2):
            prevs = [firm[i - p] if i >= p else firm[i - 1]]
        else:
            # Quarterly payers that top up the last quarter (KB, Shinhan, HSBC: 400, 400, 400, 865, then 525 a quarter)
            # are compared with the quarter before AND the same quarter a year before: dropping back from a year-end
            # top-up to an ordinary quarter is not a cut. A real cut is below both (Intel 0.365 -> 0.125).
            prevs = [firm[i - 1]] + ([firm[i - p]] if i >= p else [])
            # In the first year there is no same quarter before; a top-up is then told by its coming back a year later
            # (HSBC 2025: 0.36, 0.10, 0.10, 0.10, 0.45): the same slot a year later is again well above the ordinary quarter,
            # though not always as high (KB: 2,190, then 500 a quarter and a 1,450 year-end; the year's total was flat).
            # A real cut stays down (Shell 2020: 0.47, then 0.16 and 0.1665). Looking ahead is fair here: these are the
            # backtest's outcomes, what happened, not anything a forecast is made from.
            if i < p and i - 1 + p < len(firm) and firm[i - 1 + p]["split_adj_amount"] > 1.5 * firm[i]["split_adj_amount"]:
                continue
        if all(firm[i]["split_adj_amount"] < 0.9 * q["split_adj_amount"] for q in prevs):
            prev = prevs[0]
            out.append((firm[i]["first_seen"], f"cut: {fmt(prev['split_adj_amount'], firm[i]['currency'])} → {fmt(firm[i]['split_adj_amount'], firm[i]['currency'])}"))
    return sorted(set(out))


def score_risk(c: dict, t: str, sigs: list[dict], facts: list[dict], hist: list[dict]) -> tuple[int, str, list[dict]]:
    details = []
    window = [s for s in sigs if shift(t, -365) < s["filing_date"] <= t]
    seen = set()
    for s in sorted(window, key=lambda s: s["filing_date"], reverse=True):  # most recent instance of each signal
        if s["signal"] in seen:
            continue
        seen.add(s["signal"])
        details.append({"signal": s["signal"], "weight": s["weight"], "why": f"Filing of {s['filing_date']} says: “{s['quote'][:220]}”",
                        "source": {"accession": s["accession"]}})
    if facts and c["market"] == "US":
        now = ttm_eps(c, facts, t)
        if now:
            div = sum(e["adj"] for e in hist if shift(t, -365) < e["first_seen"] <= t)
            if now[0] <= 0 and div > 0:
                details.append({"signal": "negative_eps", "weight": 3, "why": f"Trailing EPS {now[0]:.2f} is negative while dividends of {div:.2f} were declared in the last year.",
                                "source": {"accession": now[1]["accession"]}})
            elif now[0] > 0 and div / now[0] > 1.0:
                details.append({"signal": "payout_over_100", "weight": 3, "why": f"Payout ratio {div / now[0]:.0%} (dividends {div:.2f} / EPS {now[0]:.2f}): paying out more than earnings.",
                                "source": {"accession": now[1]["accession"]}})
            elif now[0] > 0 and div / now[0] > 0.8:
                details.append({"signal": "payout_over_80", "weight": 1, "why": f"Payout ratio {div / now[0]:.0%}: little headroom.", "source": {"accession": now[1]["accession"]}})
            prev = ttm_eps(c, facts, shift(t, -365))
            if now and prev and prev[0] > 0 and now[0] < 0.75 * prev[0]:
                details.append({"signal": "eps_falling", "weight": 2, "why": f"Trailing EPS fell from {prev[0]:.2f} to {now[0]:.2f} over the year.",
                                "source": {"accession": now[1]["accession"]}})
    score = max(0, sum(x["weight"] for x in details))
    level = "high" if score >= 5 else "elevated" if score >= 3 else "low"
    return score, level, details


def run_risk(con, run_id: int, log=print) -> dict:
    today = date.today().isoformat()
    sig_by = {}
    for s in rows(con, """SELECT r.*, f.issuer_id, f.filing_date FROM risk_signals r JOIN filings f USING (accession)
                          WHERE r.lexicon_version=%s ORDER BY f.filing_date""", (lexicon_version(),)):
        sig_by.setdefault(s["issuer_id"], []).append(s)
    tally = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for c in issuers(con):
        evs = load_events(con, c)
        facts = eps_facts(con, c["issuer_id"]) if c["market"] == "US" else []
        adverse = adverse_events(c, evs, policy_dates(con, c))
        E = series(c, evs, "regular")
        sigs = sig_by.get(c["issuer_id"], [])
        # quarterly as-of dates inside the scanned windows, until a year before today (so the label is complete)
        for w0, w1 in c["windows"]:
            y, m = d(str(w0)).year, ((d(str(w0)).month - 1) // 3) * 3 + 1
            while True:
                t = date(y, m, 1).isoformat()
                if t > min(str(w1), shift(today, -365)):
                    break
                if t >= str(w0):
                    hist, _, _ = known_history(E, t)
                    score, level, details = score_risk(c, t, sigs, facts, hist)
                    hits = [a for a in adverse if t < a[0] <= shift(t, 365)]
                    flag = level in ("elevated", "high")
                    tally["tp" if flag and hits else "fp" if flag else "fn" if hits else "tn"] += 1
                    con.execute("INSERT INTO risk_scores VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                (run_id, "backtest", c["issuer_id"], t, score, level, json.dumps(details, ensure_ascii=False),
                                 bool(hits), "; ".join(f"{a[0]}: {a[1]}" for a in hits)))
                m += 3
                if m > 12:
                    y, m = y + 1, 1
        hist, _, _ = known_history(E, today)
        score, level, details = score_risk(c, today, sigs, facts, hist)
        con.execute("INSERT INTO risk_scores VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (run_id, "live", c["issuer_id"], today, score, level, json.dumps(details, ensure_ascii=False), None, None))
    con.commit()
    log(f"risk backtest: {tally}")
    return tally


# --------------------------------------------------------------------------- summary


BACKTEST_SQL = """SELECT p.*, i.ticker, i.market, s.outcome, s.ape, s.days_err, s.amount_in_range, s.date_in_range,
                         s.actual_amount, s.actual_anchor, s.actual_status, s.actual_event_id
                  FROM projections p JOIN v_issuers i USING (issuer_id)
                  JOIN projection_scores s ON s.projection_id = p.projection_id AND s.run_id = p.run_id
                  WHERE p.mode='backtest' AND p.run_id=%s"""


def summarise(con, run_id: int, tally: dict) -> dict:
    bt = rows(con, BACKTEST_SQL, (run_id,))
    out = {"models": [], "chosen_by_market": [], "timing": [], "outcomes": {}, "risk": tally}
    for o in ("scored", "cancelled", "suspended"):
        out["outcomes"][o] = sum(1 for r in bt if r["outcome"] == o and r["chosen"])
    scored = [r for r in bt if r["outcome"] == "scored" and r["ape"] is not None]

    def stats(rs):
        a = [r["ape"] for r in rs]
        return {"n": len(rs), "median_ape": statistics.median(a) if a else None, "within_1pct": sum(x <= 0.01 for x in a) / len(a) if a else None,
                "exact": sum(x <= 0.0005 for x in a) / len(a) if a else None,
                "range_coverage": (sum(r["amount_in_range"] or 0 for r in rs) / len(rs)) if rs else None}

    for m in MODELS:
        for h in range(1, HORIZONS + 1):
            rs = [r for r in scored if r["model"] == m and r["horizon"] == h]
            if rs:
                out["models"].append({"model": m, "horizon": h} | stats(rs))
    for mk in sorted({r["market"] for r in scored}):
        rs = [r for r in scored if r["market"] == mk and r["chosen"]]
        best = None
        for m in MODELS:
            ms = [r for r in scored if r["market"] == mk and r["model"] == m]
            if len(ms) >= 5:
                s = stats(ms)
                if best is None or s["median_ape"] < best[1]:
                    best = (m, s["median_ape"])
        out["chosen_by_market"].append({"market": mk} | stats(rs) | {"best_model": best[0] if best else None, "best_median_ape": best[1] if best else None})
        tr = [r for r in rs if r["days_err"] is not None]
        if tr:
            de = [abs(r["days_err"]) for r in tr]
            out["timing"].append({"market": mk, "n": len(tr), "median_abs_days": statistics.median(de),
                                  "within_window": sum(r["date_in_range"] or 0 for r in tr) / len(tr)})
    ch = [r for r in scored if r["chosen"]]
    out["headline"] = stats(ch) | {"median_abs_days": statistics.median([abs(r["days_err"]) for r in ch]) if ch else None,
                                   "timing_coverage": (sum(r["date_in_range"] or 0 for r in ch) / len(ch)) if ch else None}
    return out


def run_all(refresh_signals: bool = False, log=print) -> None:
    con = connect()
    with Run(con, "predict") as run:
        build_signals(con, run.id, log)
        _, ranges = run_backtest(con, run.id, log)
        run_live(con, run.id, ranges, log)
        tally = run_risk(con, run.id, log)
        summary = summarise(con, run.id, tally)
        con.execute("INSERT INTO eval_summaries (run_id, summary) VALUES (%s, %s)", (run.id, json.dumps(summary)))
        con.commit()
        h = summary["headline"]
        run.summary = {"n": h["n"], "median_ape": h["median_ape"], "timing_coverage": h["timing_coverage"]}
    log(f"chosen-model backtest: n={h['n']} median APE={h['median_ape']:.2%} within 1%={h['within_1pct']:.0%} "
        f"range coverage={h['range_coverage']:.0%} | timing median {h['median_abs_days']} days, window coverage {h['timing_coverage']:.0%}")
