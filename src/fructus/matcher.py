"""Match statements to dividend events, incrementally. Replaces v1's resolve.py, which deleted every
event and rebuilt it on each run (decisions D-017, D-018).

What it does, per run:
  1. apply review decisions not yet applied (a reviewer linked, created, ignored, or rejected a reading)
  2. take every statement with no row in `match_log` (i.e. new since the last run), in the order
     the market learned them (known_at), and decide ONE of:
        linked      added as a version of an existing event (confident match)
        created     a new event, with a permanent id, because nothing it could be matches
        policy      an issuer-level suspension (not a dividend)
        review      plausible candidates but not confident: a person decides (review_items)
        historical  an old dividend quoted later, matching nothing: never creates an event
        ignored     carries no usable fact (e.g. an undated mention)
     and record that decision, its rule, score and evidence in `match_log`.

The first load is not special: the archive is replayed through this same path, oldest filing first,
exactly as if the filings had arrived live.

An event's id never changes. Its displayed state (amount, dates, status) is a FOLD over its versions in
knowledge-time order (`fold`), cached on the events row and recomputed whenever a version is added, so
a filing that arrives late (an older document ingested today) slots into the history where it belongs.

Matching a dated statement, strongest first (score in brackets; AUTO_LINK and above links automatically):
  exact_date        same pay or record date, same class and currency                          [1.0]
  pending_fill      an undated proposal/forecast event of the same class and currency, announced
                    within 270 days before, with the same amount                               [0.9]
                    ... with a different amount (a forecast revised by the declaration)       [0.6]
  same_amount_window  same class, currency and amount, dates within the issuer's match window   [0.85]
                    (two or more such candidates -> review)
Then the CLOSED-EVENT rule: an event whose pay date was more than a week before the statement became
public is settled. A statement that agrees with it is linked as a confirmation; one that disagrees is
never applied automatically: it goes to review (or, if it is a historical mention, is set aside).
A disagreement on the amount fully explained by a known share split is linked as `restated_for_split`.

The match window comes from the issuer's own cadence: a third of the median gap between its regular
dividends, kept between 21 and 75 days (about 30 days for a quarterly payer, 60 for semi-annual),
unless `match_window_days` is set for it in companies.yaml.
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import date, timedelta

from .db import Run, connect, rows
from .settings import markets

AUTO_LINK = 0.75
HISTORICAL_DAYS = 120   # a statement about a dividend this long before the filing is a mention of the past
CLOSED_GRACE_DAYS = 7
WINDOW_MIN, WINDOW_MAX = 21, 75
DEFAULT_WINDOW = {"US": 30}  # before an issuer has enough history; others default to 60

CONTENT_COLS = ("dividend_type", "slot", "status", "amount", "currency", "unit", "ex_date", "record_date", "pay_date")
EVENT_COLS = ("dividend_type", "slot", "status", "amount", "currency", "unit", "ex_date", "ex_date_derived",
              "record_date", "pay_date", "first_known_at", "last_known_at", "n_versions")


# ============================================================================ small helpers

def d(s: str) -> date:
    return date.fromisoformat(s[:10])


def days(a: str, b: str) -> int:
    return (d(a) - d(b)).days


def plus(s: str, n: int) -> str:
    return (d(s) + timedelta(days=n)).isoformat()


def kind_class(kind: str | None) -> str:
    return kind if kind in ("special", "variable") else "regular"


def same_amount(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < 1e-9


def bday_shift(iso: str, n: int) -> str:
    """Shift by n weekdays. Ignores exchange holidays: derived ex-dates are labelled as derived."""
    x = d(iso)
    step = 1 if n > 0 else -1
    while n:
        x += timedelta(days=step)
        if x.weekday() < 5:
            n -= step
    return x.isoformat()


def derive_ex(market: str, record: str | None) -> str | None:
    if not record:
        return None
    for r in markets()[market]["ex_date_rule"]:
        lo, hi = str(r["from"]), str(r["to"]) if r["to"] else "9999"
        if lo <= record <= hi and r.get("offset_bdays") is not None:
            return bday_shift(record, r["offset_bdays"]) if r["offset_bdays"] else record
    return bday_shift(record, -1)


def anchor(x: dict) -> str | None:
    return x.get("pay_date") or x.get("record_date")


# ============================================================================ loading state

STATEMENT_SQL = """
    SELECT s.statement_id, s.method, s.issuer_id, s.dividend_type, s.slot, COALESCE(s.slot, s.dividend_type) AS kind,
           s.status, s.amount, s.currency, s.unit, s.ex_date, s.record_date, s.pay_date, s.period_start, s.period_end,
           s.known_at, (s.known_at AT TIME ZONE 'America/New_York')::date AS kdate, s.superseded_at, s.accession, s.quote
    FROM statements s"""

# A year's dividend told as one figure: "a dividend of EUR 2.64 per share for the 2021 fiscal year", "payment of a global
# dividend of EUR 3.81 (ordinary and special dividend)". For a company that pays interims that is the SUM of the year's
# payments (TotalEnergies: three interims plus a final), not a payment of its own. For an annual payer (SAP, Sanofi) the
# same words describe its one dividend, so the rule only applies to issuers with interim dividends on record.
ANNUAL_TOTAL = re.compile(r"\bfor (?:the |that |its )?(?:(?:19|20)\d\d\s+)?(?:fiscal|financial)\s+year\b|\bfor (?:fiscal|financial) year\b"
                          r"|\bfor the year ended\b|\bdividend for (?:19|20)\d\d\b|\bglobal dividend\b|\bordinary (?:plus|and) special\b"
                          r"|\btotal (?:amount|dividend)\b|\bfull[- ]year dividend\b"
                          # "Approval of the 2021 financial statements and payment of the EUR 2.64 per share dividend"
                          r"|\b(?:19|20)\d\d financial statements\b", re.I)


ORDINARY_PLUS_SPECIAL = re.compile(r"\bordinary\s+(?:plus|and)\s+special\b", re.I)

# a figure that says what it leaves out is the rest of the year, not the year: "a cash dividend of KRW 2,190 per common
# share (excluding the quarterly dividend amount of KRW 750 per common share that has already been paid) for a total
# dividend amount of KRW 853,299,193,650" (KB's year-end dividend, whose "total" is the money paid out)
EXCLUDES_PAID = re.compile(r"\bexcluding\b[^)]{0,120}\balready (?:been )?paid\b", re.I)

AGM = re.compile(r"\bshareholders\W{0,2}s?\W? (?:general )?meeting\b|\bgeneral meeting\b|\bAGM\b", re.I)


class Issuer:
    """One issuer's events, held in memory while its new statements are matched."""

    def __init__(self, con, issuer: dict, run_id: int | None):
        self.con, self.run_id = con, run_id
        self.id, self.market, self.ticker = issuer["issuer_id"], issuer["market"], issuer["ticker"]
        self.override = issuer["match_window_days"]
        self.withdrawn = 0
        self.rehoming = False   # True while repair_xbrl_links re-matches readings that already have a match_log row
        self.splits = rows(con, "SELECT effective_date, ratio FROM splits WHERE issuer_id=%s ORDER BY effective_date", (self.id,))
        self.events: dict[int, dict] = {}
        for e in rows(con, "SELECT * FROM events WHERE issuer_id=%s AND status NOT IN ('merged', 'withdrawn') ORDER BY event_id", (self.id,)):
            e["versions"] = []
            self.events[e["event_id"]] = e
        for v in rows(con, STATEMENT_SQL.replace("FROM statements s", ", v.event_id, v.seq, v.change, v.linked_by FROM event_versions v "
                                                 "JOIN statements s USING (statement_id)") + " WHERE s.issuer_id=%s ORDER BY v.event_id, v.seq",
                      (self.id,)):
            if v["event_id"] in self.events:
                self.events[v["event_id"]]["versions"].append(v)
        self.policies = rows(con, "SELECT * FROM policy_actions WHERE issuer_id=%s AND withdrawn_at IS NULL", (self.id,))
        # interim slots come from the extractor ("first interim dividend"), never from this rule, so no feedback loop
        self.pays_interims = bool(con.execute("SELECT 1 FROM statements WHERE issuer_id=%s AND slot='interim' AND superseded_at IS NULL "
                                              "LIMIT 1", (self.id,)).fetchone())

    # ---------------------------------------------------------------- the window

    def window(self) -> int:
        if self.override:
            return int(self.override)
        dates = sorted(anchor(e) for e in self.events.values()
                       if kind_class(e["dividend_type"]) == "regular" and anchor(e) and e["status"] != "cancelled")
        gaps = [days(b, a) for a, b in zip(dates, dates[1:]) if days(b, a) > 20]
        if len(gaps) < 3:
            return DEFAULT_WINDOW.get(self.market, 60)
        return max(WINDOW_MIN, min(WINDOW_MAX, round(statistics.median(gaps) / 3)))

    # ---------------------------------------------------------------- predicates

    @staticmethod
    def compatible(e: dict, s: dict) -> bool:
        ek, sk = e["slot"] or e["dividend_type"], s["kind"]
        if kind_class(ek) != kind_class(sk) and "unknown" not in (ek, sk):
            return False
        if e["slot"] and s["slot"] and e["slot"] != s["slot"]:
            return False   # a final is never the same payment as an interim, though both are "regular"
        return not (e["currency"] and s["currency"] and e["currency"] != s["currency"])

    @staticmethod
    def closed(e: dict, s: dict) -> bool:
        return bool(e["pay_date"]) and days(s["kdate"], e["pay_date"]) > CLOSED_GRACE_DAYS

    def differs(self, e: dict, s: dict) -> list[str]:
        out = []
        if e["amount"] is not None and s["amount"] is not None and not same_amount(e["amount"], s["amount"]):
            out.append(f"amount {e['amount']} vs {s['amount']}")
        for k in ("record_date", "pay_date", "ex_date"):
            if e[k] and s[k] and e[k] != s[k] and not (k == "ex_date" and e["ex_date_derived"]):
                out.append(f"{k.replace('_', ' ')} {e[k]} vs {s[k]}")
        return out

    def split_explains(self, e: dict, s: dict) -> bool:
        """Is the amount difference exactly a split that happened between the dividend and the statement?"""
        if not (e["amount"] and s["amount"]):
            return False
        when = e["ex_date"] or e["pay_date"]
        f = 1.0
        for sp in self.splits:
            if when < sp["effective_date"] <= s["kdate"]:
                f *= sp["ratio"]
        return f != 1.0 and abs(e["amount"] / f - s["amount"]) < 0.0051

    # ---------------------------------------------------------------- writing

    def record(self, s: dict, outcome: str, rule: str, score: float | None = None, event_id: int | None = None, **detail):
        # match_log is one row per statement, never rewritten: a reading moved by repair_xbrl_links keeps its first row
        conflict = " ON CONFLICT (statement_id) DO NOTHING" if self.rehoming else ""
        self.con.execute("INSERT INTO match_log (statement_id, outcome, event_id, rule, score, detail, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s)"
                         + conflict, (s["statement_id"], outcome, event_id, rule, score, json.dumps(detail, default=str), self.run_id))

    def create(self, s: dict, rule: str, linked_by: str = "auto") -> dict:
        status = {"company_forecast": "company_forecast", "proposed": "proposed", "cancelled": "cancelled"}.get(s["status"], "declared")
        r = self.con.execute(
            """INSERT INTO events (issuer_id, dividend_type, slot, status, amount, currency, unit, record_date, pay_date, ex_date,
                   first_known_at, last_known_at, n_versions) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0) RETURNING *""",
            (self.id, s["dividend_type"], s["slot"], status, s["amount"], s["currency"], s["unit"], s["record_date"], s["pay_date"],
             s["ex_date"], s["known_at"], s["known_at"])).fetchone()
        e = {k: (v.isoformat() if hasattr(v, "isoformat") else float(v) if k == "amount" and v is not None else v) for k, v in r.items()}
        e["versions"] = []
        self.events[e["event_id"]] = e
        first = {"new": "new", "company_forecast": "company_forecast", "proposed": "proposed", "cancelled": "cancelled"}
        self.link(e, s, first.get(s["status"], "new"), rule, 1.0, linked_by)
        return e

    def change_for(self, e: dict, s: dict) -> tuple[str, bool]:
        amt_changed = e["amount"] is not None and s["amount"] is not None and not same_amount(e["amount"], s["amount"])
        if s["method"] == "xbrl":
            return "xbrl_differs", amt_changed  # caller decides confirms/differs on the quarter's total
        if s["status"] in ("cancelled", "suspended"):
            return "cancelled", False
        if s["status"] in ("proposed", "approved", "company_forecast"):
            return s["status"], amt_changed
        if amt_changed or any(e[k] and s[k] and e[k] != s[k] for k in ("record_date", "pay_date")):
            return "amended", amt_changed
        return "confirmed", False

    def active_event(self, statement_id: int) -> dict | None:
        """The event this statement is currently linked to (not retracted since), if any."""
        for e in self.events.values():
            mine = [v for v in e["versions"] if v["statement_id"] == statement_id]
            if mine and mine[-1]["change"] != "retracted":
                return e
        return None

    def link(self, e: dict, s: dict, change: str, rule: str, score: float | None, linked_by: str = "auto",
             amount_changed: bool = False) -> None:
        if change != "retracted":
            current = self.active_event(s["statement_id"])
            if current is not None:   # the one-active-link rule (see event_versions in the schema)
                raise RuntimeError(f"statement {s['statement_id']} is already linked to event {current['event_id']}")
        seq = 1 + max((v["seq"] for v in e["versions"]), default=0)
        self.con.execute(
            """INSERT INTO event_versions (event_id, seq, statement_id, known_at, change, amount_changed, match_rule, match_score,
                   linked_by, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (e["event_id"], seq, s["statement_id"], s["known_at"], change, amount_changed, rule, score, linked_by, self.run_id))
        e["versions"].append(s | {"event_id": e["event_id"], "seq": seq, "change": change, "linked_by": linked_by})
        self.refold(e)

    def resync(self) -> int:
        """Refold every event and write the ones whose stored state differs. Stored events are a cache of `fold`; when
        the fold's rules change (D-032: a re-linked reading counts again), events nothing new touches would otherwise
        keep the old answer. Writes only real differences, so a normal run changes nothing."""
        n = 0
        for e in list(self.events.values()):
            st = fold(e["versions"], self.market)
            if st is not None and any(str(st[c]) != str(e[c]) for c in EVENT_COLS):   # withdrawals: sweep_superseded
                self.refold(e)
                n += 1
        return n

    def refold(self, e: dict) -> None:
        st = fold(e["versions"], self.market)
        if st is None:
            # no reading in force any more (all superseded or retracted): withdrawn, kept with its id and history
            self.con.execute("UPDATE events SET status='withdrawn', updated_at=now() WHERE event_id=%s", (e["event_id"],))
            self.events.pop(e["event_id"], None)
            self.withdrawn += 1
            return
        e.update(st)
        self.con.execute(
            f"UPDATE events SET {', '.join(f'{c}=%s' for c in EVENT_COLS)}, updated_at=now() WHERE event_id=%s",
            (*(st[c] for c in EVENT_COLS), e["event_id"]))

    def review(self, s: dict, reason_code: str, detail: str, candidates: list[tuple[dict, float, str]]):
        rid = self.con.execute(
            "INSERT INTO review_items (kind, issuer_id, accession, reason_code, detail, run_id) VALUES ('match',%s,%s,%s,%s,%s) RETURNING review_id",
            (self.id, s.get("accession"), reason_code, detail, self.run_id)).fetchone()["review_id"]
        self.con.execute("INSERT INTO review_item_statements VALUES (%s,%s,'subject')", (rid, s["statement_id"]))
        for e, score, why in candidates:
            self.con.execute("INSERT INTO review_item_candidates VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", (rid, e["event_id"], score, why))
        self.record(s, "review", reason_code, max((c[1] for c in candidates), default=None),
                    candidates=[c[0]["event_id"] for c in candidates], why=detail)

    # ---------------------------------------------------------------- matching

    def carry(self, s: dict) -> str | None:
        """A re-read by a newer extractor version that produced an IDENTICAL statement from the same filing
        takes over the previous reading's outcome: the same event, the same policy action, or the same
        'ignored' / 'historical'. Readings that changed go through normal matching."""
        prev = self.con.execute(f"""
            SELECT p.statement_id, m.outcome, m.rule, m.event_id, m.detail FROM statements p JOIN match_log m USING (statement_id)
            WHERE p.accession=%(accession)s AND p.method=%(method)s AND p.superseded_at IS NOT NULL
              AND {' AND '.join(f'p.{c} IS NOT DISTINCT FROM %({c})s' for c in CONTENT_COLS)}
            ORDER BY p.statement_id DESC LIMIT 1""", s).fetchone()
        if prev is None or prev["outcome"] == "review":
            return None
        rule = "carried_from_previous_reading"
        if prev["outcome"] in ("linked", "created"):
            e = self.active_event(prev["statement_id"])
            if e is None:
                return None
            self.link(e, s, "confirmed", rule, 1.0)
            self.record(s, "linked", rule, 1.0, e["event_id"], previous_statement=prev["statement_id"])
            return "linked"
        if prev["outcome"] == "policy":
            pid = prev["detail"].get("policy_id")
            self.con.execute("INSERT INTO policy_versions (policy_id, statement_id, known_at, run_id) VALUES (%s,%s,%s,%s)",
                             (pid, s["statement_id"], s["known_at"], self.run_id))
            self.record(s, "policy", rule, 1.0, None, policy_id=pid, previous_statement=prev["statement_id"])
            return "policy"
        self.record(s, prev["outcome"], rule, None, None, previous_statement=prev["statement_id"], previous_rule=prev["rule"])
        return prev["outcome"]

    def sweep_superseded(self) -> None:
        """After a re-read: events whose readings were superseded are refolded from what is still in force
        (withdrawn if nothing is); suspensions and open review items about superseded readings are retired."""
        for e in list(self.events.values()):
            if any(v.get("superseded_at") for v in e["versions"]):
                self.refold(e)
        self.con.execute("""UPDATE policy_actions p SET withdrawn_at = now() WHERE p.issuer_id=%s AND p.withdrawn_at IS NULL
                            AND NOT EXISTS (SELECT 1 FROM policy_versions v JOIN statements s USING (statement_id)
                                            WHERE v.policy_id=p.policy_id AND s.superseded_at IS NULL)""", (self.id,))
        self.con.execute("""UPDATE review_items r SET superseded_at = now() WHERE r.issuer_id=%s AND r.superseded_at IS NULL
                            AND NOT EXISTS (SELECT 1 FROM review_decisions d WHERE d.review_id=r.review_id)
                            AND EXISTS (SELECT 1 FROM review_item_statements x JOIN statements s USING (statement_id)
                                        WHERE x.review_id=r.review_id AND x.role IN ('subject', 'rule') AND s.superseded_at IS NOT NULL)""",
                         (self.id,))

    def annual_total(self, s: dict) -> bool:
        """An undated, slot-less figure for a whole year, at a company that pays interims: a total, not a dividend."""
        quote = s.get("quote") or ""
        return (self.pays_interims and s["method"] in ("rule", "llm") and s["slot"] is None
                # a special is its own payment, unless the figure is the year's sum: "dividend for fiscal year 2022
                # (ordinary plus special) would be EUR 3.81/share" (TotalEnergies)
                and (s["dividend_type"] != "special" or ORDINARY_PLUS_SPECIAL.search(quote))
                and not (s["pay_date"] or s["record_date"] or s["ex_date"]) and s["status"] in ("proposed", "approved", "mention")
                and not EXCLUDES_PAID.search(quote)
                and bool(ANNUAL_TOTAL.search(quote)
                         # what an AGM approves at an interim payer is the year (a final is named as one): "The
                         # Shareholders' Meeting of May 29, 2026 approved the distribution of an ordinary dividend at EUR 3.40"
                         or (s["status"] == "approved" and AGM.search(quote))))

    def match(self, s: dict) -> str:
        if self.annual_total(s):   # before carry: a total once linked as a dividend is let go on the next re-read
            self.record(s, "ignored", "annual_total")
            return "ignored"
        if s["method"] in ("rule", "llm"):
            carried = self.carry(s)
            if carried:
                return carried
        if s["method"] == "xbrl":
            return self.match_xbrl(s)
        has_amount, has_date = s["amount"] is not None, bool(s["pay_date"] or s["record_date"])
        if s["status"] == "suspended" and not (has_amount and has_date):
            return self.match_policy(s)
        if s["status"] in ("cancelled", "suspended") and not (has_amount and has_date):
            return self.match_cancellation(s)
        if has_amount and has_date:
            return self.match_dated(s)
        if has_amount and (s["status"] in ("proposed", "approved", "company_forecast") or (s["status"] == "declared" and self.market != "US")):
            return self.match_undated(s)
        self.record(s, "ignored", "no_usable_fact")
        return "ignored"

    def settle(self, s: dict, e: dict, rule: str, score: float) -> str:
        """Link s to e, applying the closed-event rule."""
        diff = self.differs(e, s)
        historical = days(s["kdate"], anchor(s) or s["kdate"]) > HISTORICAL_DAYS
        if e["status"] == "cancelled" and s["status"] in ("cancelled", "suspended"):
            diff = []   # repeating a cancellation already on record is a confirmation, whatever else it quotes
        if self.closed(e, s) and diff and s["status"] not in ("mention",) or \
                (self.closed(e, s) and s["status"] == "cancelled" and e["status"] != "cancelled"):
            if diff and all(x.startswith("amount") for x in diff) and self.split_explains(e, s):
                self.link(e, s, "restated_for_split", rule, score)
                self.record(s, "linked", rule, score, e["event_id"], note="amount restated for a later split")
                return "linked"
            if historical:
                self.record(s, "historical", "closed_event_conflict", score, None, event=e["event_id"], differs=diff)
                return "historical"
            self.review(s, "closed_event_conflict",
                        f"{self.ticker}: a filing of {s['kdate']} disagrees with event #{e['event_id']}, settled on {e['pay_date']}: "
                        + ("; ".join(diff) if diff else "it says cancelled"), [(e, score, rule)])
            return "review"
        if self.closed(e, s) and diff:   # a mention quoting a settled dividend differently: note it, change nothing
            self.record(s, "historical", "mention_differs", score, None, event=e["event_id"], differs=diff)
            return "historical"
        change, amt = self.change_for(e, s)
        self.link(e, s, change, rule, score, amount_changed=amt)
        self.record(s, "linked", rule, score, e["event_id"])
        return "linked"

    def match_dated(self, s: dict) -> str:
        evs = [e for e in self.events.values() if self.compatible(e, s)]
        # 1. exact date
        for e in evs:
            if (s["pay_date"] and e["pay_date"] == s["pay_date"]) or (s["record_date"] and e["record_date"] == s["record_date"]):
                return self.settle(s, e, "exact_date", 1.0)
        historical = days(s["kdate"], anchor(s)) > HISTORICAL_DAYS
        # 2. an undated pending event (proposal / company forecast) that this declaration dates
        #    An XBRL-only event is one quarter's total: it can only be dated by a declaration made (or with a record date)
        #    in that quarter. Otherwise Alphabet's Dec 2025 declaration filled the Q2 2025 XBRL event, which then claimed
        #    to be known in July (D-031).
        pend = [e for e in evs if not anchor(e) and e["status"] in ("proposed", "company_forecast", "declared")
                and 0 <= days(s["kdate"], e["first_known_at"]) <= 270 and e["currency"] == s["currency"]
                and (not xbrl_only(e) or self.in_xbrl_quarter(e, s))]
        same = [e for e in pend if same_amount(e["amount"], s["amount"])]
        if len(same) == 1 and not historical:
            return self.settle(s, same[0], "pending_fill", 0.9)
        # 3. same amount, dates within the issuer's window
        w = self.window()
        near = [e for e in evs if anchor(e) and abs(days(anchor(e), anchor(s))) <= w and same_amount(e["amount"], s["amount"])
                and e["status"] != "cancelled"]
        if len(near) == 1:
            return self.settle(s, near[0], "same_amount_window", 0.85)
        if len(near) > 1:
            self.review(s, "ambiguous_candidates",
                        f"{self.ticker}: {s['amount']} {s['currency']} for {anchor(s)} matches {len(near)} events within {w} days",
                        [(e, 0.6, f"same amount, {abs(days(anchor(e), anchor(s)))} days apart") for e in near])
            return "review"
        if historical:
            self.record(s, "historical", "no_match", None, window=w)
            return "historical"
        # a proposal/forecast revised by the declaration: close in amount (within 25%) but not equal
        pend = [e for e in pend if e["status"] != "declared" and e["amount"] and abs(s["amount"] / e["amount"] - 1) <= 0.25]
        if pend and not same:
            if len(pend) == 1:
                self.review(s, "pending_amount_differs",
                            f"{self.ticker}: declared {s['amount']} {s['currency']} for {anchor(s)}; the pending "
                            f"{pend[0]['status'].replace('_', ' ')} #{pend[0]['event_id']} said {pend[0]['amount']}. Same dividend, revised?",
                            [(pend[0], 0.6, "undated pending event, different amount")])
                return "review"
        # 4. nothing it could be: a new dividend
        e = self.create(s, "new")
        self.record(s, "created", "new", 1.0, e["event_id"], window=w)
        return "created"

    def match_undated(self, s: dict) -> str:
        """A proposal, approval or company forecast with an amount but no dates."""
        fd = s["kdate"]
        cands = sorted([e for e in self.events.values() if e["currency"] == s["currency"] and anchor(e)
                        and fd <= anchor(e) <= plus(fd, 270) and self.compatible(e, s)], key=anchor)
        same = [e for e in cands if same_amount(e["amount"], s["amount"])]
        if same:
            return self.settle(s, same[0], "undated_to_next_dated", 0.8)
        if s["status"] == "approved":
            # an approval reported AFTER the payment ("shareholders received a dividend of EUR 3.92 per share", in Sanofi's
            # 6-Ks months later) is about the dividend just paid, not a new one: link it there (it had made undated duplicates)
            back = [e for e in self.events.values() if e["currency"] == s["currency"] and anchor(e) and self.compatible(e, s)
                    and 0 <= days(fd, anchor(e)) <= 150 and same_amount(e["amount"], s["amount"])]
            if back:
                return self.settle(s, sorted(back, key=anchor)[-1], "approval_after_payment", 0.8)
        if s["status"] == "company_forecast" and cands:
            return self.settle(s, cands[0], "forecast_to_next_dated", 0.75)
        if s["status"] == "approved" and cands:
            self.review(s, "approval_amount_differs",
                        f"{self.ticker}: approved {s['amount']} {s['currency']}, but the next dated dividend #{cands[0]['event_id']} "
                        f"is {cands[0]['amount']}", [(cands[0], 0.6, "next dated dividend, different amount")])
            return "review"
        pend = [e for e in self.events.values() if not anchor(e) and e["currency"] == s["currency"] and self.compatible(e, s)
                and e["status"] in ("proposed", "company_forecast", "declared") and 0 <= days(fd, e["first_known_at"]) < 200]
        if pend:
            e = sorted(pend, key=lambda e: e["first_known_at"])[-1]
            return self.settle(s, e, "undated_to_pending", 0.8)
        if s["status"] in ("proposed", "company_forecast"):
            e = self.create(s, "new_pending")
            self.record(s, "created", "new_pending", 1.0, e["event_id"])
            return "created"
        self.record(s, "ignored", "undated_no_candidate")
        return "ignored"

    def match_cancellation(self, s: dict) -> str:
        fd = s["kdate"]
        # (a) a later filing repeating a cancellation already recorded
        already = [e for e in self.events.values() if e["status"] == "cancelled"
                   and any(abs(days(fd, v["kdate"])) <= 120 for v in e["versions"] if v["status"] == "cancelled")
                   and (s["amount"] is None or e["amount"] is None or same_amount(e["amount"], s["amount"]))]
        if already:
            return self.settle(s, already[-1], "repeats_cancellation", 0.9)
        # (b) unpaid dividends announced before this filing (3 days' grace for filing lag)
        pending = [e for e in self.events.values() if e["status"] != "cancelled" and e["first_known_at"][:10] <= fd
                   and (e["pay_date"] is None or days(e["pay_date"], fd) >= -3)
                   and (s["amount"] is None or same_amount(e["amount"], s["amount"]))]
        pending.sort(key=lambda e: e["first_known_at"])
        if len(pending) == 1 or (pending and s["amount"] is not None):
            score = 0.9 if s["amount"] is not None else 0.8
            return self.settle(s, pending[-1], "cancels_unpaid" if s["amount"] is None else "cancels_unpaid_same_amount", score)
        if pending:
            self.review(s, "cancellation_ambiguous",
                        f"{self.ticker}: a filing of {fd} says a dividend is cancelled but gives no amount; {len(pending)} unpaid dividends could be meant",
                        [(e, 0.5, f"unpaid, announced {e['first_known_at'][:10]}") for e in pending[-4:]])
            return "review"
        self.review(s, "cancellation_without_target",
                    f"{self.ticker}: a filing of {fd} says a dividend is cancelled, but no unpaid dividend is known at that date", [])
        return "review"

    def match_policy(self, s: dict) -> str:
        fd = s["kdate"]
        near = [p for p in self.policies if p["action"] == "suspended" and 0 <= days(fd, p["first_known_at"]) <= 180]
        if near:
            pid = near[-1]["policy_id"]
        else:
            p = self.con.execute("INSERT INTO policy_actions (issuer_id, action, first_known_at) VALUES (%s,'suspended',%s) RETURNING *",
                                 (self.id, s["known_at"])).fetchone()
            pid = p["policy_id"]
            self.policies.append({"policy_id": pid, "action": "suspended", "first_known_at": s["known_at"]})
        self.con.execute("INSERT INTO policy_versions (policy_id, statement_id, known_at, run_id) VALUES (%s,%s,%s,%s)",
                         (pid, s["statement_id"], s["known_at"], self.run_id))
        self.record(s, "policy", "suspension", 1.0, None, policy_id=pid)
        return "policy"

    def match_xbrl(self, s: dict) -> str:
        """A quarter's declared total from XBRL: confirm the text events declared in that quarter, or fill the gap.

        An event that only XBRL describes is dated by the filing that reported it, which lands in the NEXT
        quarter; it is the same dividend only as a restatement of its own period. (Matching it by date
        chained GE's quarters together: each XBRL-only event swallowed the next quarter's fact.)
        A zero per-share fact says "nothing declared that quarter": it describes no dividend, so it links nowhere."""
        if not s["amount"] or s["amount"] <= 0:
            self.record(s, "ignored", "xbrl_zero")
            return "ignored"
        inq = self.quarter_events(s)
        if inq:
            total = sum(e["amount"] or 0 for e in inq if not xbrl_only(e)) or sum(e["amount"] or 0 for e in inq)
            e = self.xbrl_target(s)
            change = "xbrl_confirms" if abs(total - s["amount"]) < 0.006 else "xbrl_differs"
            self.link(e, s, change, "xbrl_quarter", 1.0)
            self.record(s, "linked", "xbrl_quarter", 1.0, e["event_id"], quarter_total=total)
            return "linked"
        e = self.create(s, "new_xbrl_only")
        self.record(s, "created", "new_xbrl_only", 1.0, e["event_id"])
        return "created"

    def quarter_events(self, s: dict) -> list[dict]:
        """The events an XBRL quarter total describes: those placed inside the quarter (see `place`: announced in it, or,
        for a dividend known only after its record or pay date, such as a row of META's 10-Q dividend table, recorded
        or paid in it). An XBRL-only event belongs only to its own period."""
        hi = plus(s["period_end"], 5)
        out = []
        for e in self.events.values():
            if e["dividend_type"] == "special" or e["status"] == "cancelled":
                continue
            if xbrl_only(e):
                if (s["period_start"], s["period_end"]) in xbrl_periods(e):
                    out.append(e)
                continue
            if s["period_start"] <= event_place(e) <= hi:
                out.append(e)
        return out

    def xbrl_target(self, s: dict) -> dict | None:
        """The event match_xbrl links an XBRL quarter total to: a text-described event of its quarter if there is one
        (the latest known), else an XBRL-only event of that period; None = it would make a new one (or ignore a zero)."""
        if not s["amount"] or s["amount"] <= 0:
            return None
        inq = self.quarter_events(s)
        text = [e for e in inq if not xbrl_only(e)]
        return sorted(text or inq, key=lambda e: e["first_known_at"])[-1] if inq else None

    @staticmethod
    def in_xbrl_quarter(e: dict, s: dict) -> bool:
        """Does statement s fall in a quarter that XBRL-only event e totals? The same test as `quarter_events`, from the
        statement's side: announced inside the quarter (+5 days), or its record date inside it."""
        return any(in_quarter(lo, hi, s) for lo, hi in xbrl_periods(e))

    def merge_duplicates(self) -> int:
        """Merge an event into the one that already describes the same dividend (decision D-029). Duplicates outlive a
        fixed rule because an identical re-read is carried to the event its earlier reading was on (`carry`): Alphabet's
        Dec 2026 dividend existed twice; Sanofi's paid dividends had undated twins made of later approvals.
          - two dated events of the same class, currency and amount with the same pay date or record date
          - an undated event made only of proposals/approvals (or, outside the US, undated declarations) that today's
            matching would place on a dated event
        Append-only: the loser's readings are retracted and linked to the survivor, and the loser is marked `merged`
        with `merged_into`, so its id stays resolvable."""
        n = 0
        for e in sorted(self.events.values(), key=lambda e: e["event_id"]):
            if e["event_id"] not in self.events or xbrl_only(e):
                continue
            live = in_force(e["versions"])
            ek = e | {"kind": e["slot"] or e["dividend_type"]}   # compatible() compares against a statement's kind
            target = None
            if anchor(e):
                twins = [o for o in self.events.values() if o is not e and not xbrl_only(o) and self.compatible(o, ek)
                         and o["currency"] == e["currency"] and same_amount(o["amount"], e["amount"])
                         and ((e["pay_date"] and o["pay_date"] == e["pay_date"]) or (e["record_date"] and o["record_date"] == e["record_date"]))]
                if twins:
                    # the survivor: more readings in force, then the older id
                    best = max([e, *twins], key=lambda x: (len(in_force(x["versions"])), -x["event_id"]))
                    if best is not e:
                        target = best
            # (outside the US an undated "declared" is matched like a proposal, see match(): it gets the same merge)
            elif live and all(v["method"] != "xbrl" and (v["status"] in ("proposed", "approved")
                                                         or (v["status"] == "declared" and self.market != "US")) for v in live):
                fd = min(v["kdate"] for v in live)
                cands = [o for o in self.events.values() if o is not e and anchor(o) and o["currency"] == e["currency"]
                         and self.compatible(o, ek) and same_amount(o["amount"], e["amount"])]
                fwd = sorted((o for o in cands if fd <= anchor(o) <= plus(fd, 270)), key=anchor)
                back = sorted((o for o in cands if any(v["status"] == "approved" for v in live) and 0 <= days(fd, anchor(o)) <= 150), key=anchor)
                target = fwd[0] if fwd else back[-1] if back else None
            if target is None:
                continue
            for v in live:
                self.link(e, v, "retracted", "merge_duplicate", None)
            if e["event_id"] not in self.events:
                self.withdrawn -= 1   # emptied by the retractions: counted as merged, not withdrawn
            for v in live:
                s = {k: v[k] for k in v if k not in ("event_id", "seq", "change", "linked_by")}
                change, amt = self.change_for(target, s)
                self.link(target, s, change, "merged_duplicate", 0.9, amount_changed=amt)
            self.con.execute("UPDATE events SET status='merged', merged_into=%s, updated_at=now() WHERE event_id=%s",
                             (target["event_id"], e["event_id"]))
            self.events.pop(e["event_id"], None)
            n += 1
        return n

    def repair_xbrl_links(self) -> int:
        """Move XBRL readings that today's rules would not have linked where they are (decision D-027).

        Three cases, all from links made before the rules in `match_xbrl` were tightened, or left behind
        by a re-read:
          - a zero per-share fact linked to a dividend (GE's "0.0 for Q1 2024" showed as a $0.00 row)
          - an XBRL-only event holding another quarter's fact (GE's quarters chained together)
          - an event born from filing text whose text readings were all superseded, so only the XBRL
            total keeps it alive (AAPL's phantom 28 Aug 2020 dividend after the extractor fix)
        Append-only: each move is a 'retracted' version on the old event (which is withdrawn if nothing
        else is in force) and a new link through `match_xbrl`. The statement's match_log row keeps the
        first decision; event_versions records the move (rule `xbrl_rehome`)."""
        moved: list[dict] = []
        for e in list(self.events.values()):
            live = in_force(e["versions"])
            xs = [v for v in live if v["method"] == "xbrl"]
            if not xs:
                continue
            born_from_text = e["versions"][0]["method"] != "xbrl"
            if born_from_text and len(xs) == len(live):
                bad = xs
            elif not born_from_text:
                own = (e["versions"][0]["period_start"], e["versions"][0]["period_end"])
                bad = [v for v in xs if not v["amount"] or (v["period_start"], v["period_end"]) != own]
                # the quarter's dividend is now known from text (e.g. a 10-Q dividend table): the total belongs there
                if not bad and len(xs) == len(live) and any(not xbrl_only(o) for o in self.quarter_events(xs[0]) if o is not e):
                    bad = xs
                # born from one quarter's XBRL total, then dated by text about another quarter entirely (announced,
                # recorded and paid outside it). Before D-031 a later declaration could fill an XBRL-only event of an
                # earlier quarter: Alphabet's Dec 2026 dividend held Q1 2026's total, so it claimed to be known in April
                # and the Q2 reconciliation counted it twice. The totals go back to their own quarter's dividend (D-032).
                text = [v for v in live if v["method"] != "xbrl"]
                if text and own[0] and not any(in_quarter(str(own[0]), str(own[1]), t) for t in text):
                    bad = xs
            else:
                bad = [v for v in xs if not v["amount"]]
            # only a total that matching would place elsewhere moves; otherwise the repair and match_xbrl would undo each
            # other on every run (they did for META before D-032 gave both one placement rule)
            bad = [v for v in bad if not v["amount"] or self.xbrl_target(v) is not e]
            for v in bad:
                self.link(e, v, "retracted", "xbrl_rehome", None)
                moved.append(v)
        self.rehoming = True
        try:
            for v in sorted(moved, key=lambda v: (v["known_at"], v["statement_id"])):
                s = {k: v[k] for k in v if k not in ("event_id", "seq", "change", "linked_by")}
                self.match_xbrl(s)
        finally:
            self.rehoming = False
        return len(moved)


# ============================================================================ the fold

def out_of_force(versions: list[dict]) -> set[int]:
    """Readings that no longer count on this event: superseded by a newer extractor, or whose LAST version here is a
    retraction. Order matters (D-032): a reading moved off an event and later moved back (an XBRL total re-homed
    to the quarter it belongs to) counts again, as `active_event` already assumed. Until D-032 any retraction
    was final, and a total moved back ended up in force nowhere (GE Q1 2019, META Q4 2025). A reviewer's rejection
    stays final for another reason: a statement is matched once (match_log), so nothing re-links it."""
    last: dict[int, str] = {}
    for v in sorted(versions, key=lambda v: v["seq"]):
        last[v["statement_id"]] = v["change"]
    return {sid for sid, ch in last.items() if ch == "retracted"} | {v["statement_id"] for v in versions if v.get("superseded_at")}


def in_force(versions: list[dict]) -> list[dict]:
    """The versions that count: in force on this event (see out_of_force), not a split restatement."""
    out = out_of_force(versions)
    latest: dict[int, dict] = {}   # one version per reading: its latest link (a reading re-linked here has two)
    for v in sorted(versions, key=lambda v: v["seq"]):
        if v["statement_id"] not in out and v["change"] not in ("restated_for_split", "retracted"):
            latest[v["statement_id"]] = v
    return sorted(latest.values(), key=lambda v: v["seq"])


def xbrl_only(e: dict) -> bool:
    live = in_force(e["versions"])
    return bool(live) and all(v["method"] == "xbrl" for v in live)


def place(known: str, record: str | None, pay: str | None) -> str:
    """The date that puts a dividend in a fiscal quarter, for matching it to that quarter's XBRL total (which counts
    dividends DECLARED in the quarter): when it was announced, unless it only became known after its record (or pay)
    date, as in a later report's dividend table (META), where that date is the best evidence of its quarter (D-032)."""
    # With only a pay date, the declaration came weeks earlier: "the dividend declared in December 2018, which was paid
    # on January 25, 2019" (GE's 10-K) belongs to Q4 2018's total, not Q1 2019's. A month before payment places it
    # (US dividends are typically declared four to eight weeks before they are paid); a record date is exact (D-038).
    anchor = str(record or "")[:10] or (plus(str(pay)[:10], -30) if pay else None)
    known = str(known)[:10]
    return anchor if anchor and anchor < known else known


def event_place(e: dict) -> str:
    """`place` for an event, from its earliest TEXT reading: an event first created from an XBRL total carries that
    filing's date as first_known_at, which says nothing about when the dividend was declared."""
    text = [v for v in in_force(e["versions"]) if v["method"] != "xbrl"]
    known = min((str(v["kdate"]) for v in text), default=str(e["first_known_at"])[:10])
    return place(known, e["record_date"], e["pay_date"])


def in_quarter(lo: str, hi: str, s: dict) -> bool:
    """Is reading s about the quarter lo..hi (+5 days for a filing made just after the quarter closes)? The test
    `quarter_events` uses, from the reading's side."""
    return lo <= place(s["kdate"], s.get("record_date"), s.get("pay_date")) <= plus(hi, 5)


def xbrl_periods(e: dict) -> set[tuple]:
    return {(v["period_start"], v["period_end"]) for v in in_force(e["versions"]) if v["method"] == "xbrl"}


def fold(versions: list[dict], market: str) -> dict | None:
    """An event's state from its versions, replayed in knowledge-time order. Only readings IN FORCE count:
    not retracted by a reviewer and not superseded by a newer extractor version (D-023). Split
    restatements are skipped; XBRL totals only count when nothing else describes the event.
    None = nothing in force (the event is withdrawn)."""
    retracted = out_of_force(versions)
    vs = [v for v in versions if v["statement_id"] not in retracted and v["change"] not in ("restated_for_split", "retracted")]
    if any(v["method"] != "xbrl" for v in vs):
        vs = [v for v in vs if v["method"] != "xbrl"]
    vs.sort(key=lambda v: (v["known_at"], v["statement_id"]))
    if not vs:
        return None
    s0 = vs[0]
    ev = {"dividend_type": s0["dividend_type"], "slot": s0["slot"], "amount": s0["amount"], "currency": s0["currency"],
          "unit": s0["unit"], "ex_date": s0["ex_date"], "record_date": s0["record_date"], "pay_date": s0["pay_date"],
          "status": {"company_forecast": "company_forecast", "proposed": "proposed",
                     "cancelled": "cancelled", "suspended": "cancelled"}.get(s0["status"], "declared")}
    for s in vs[1:]:
        if s["status"] in ("cancelled", "suspended"):
            ev["status"] = "cancelled"
            continue
        if ev["status"] == "cancelled":
            continue  # later filings citing a cancelled dividend don't revive it
        if s["status"] != "company_forecast" or ev["status"] == "company_forecast":
            if s["amount"] is not None:
                ev["amount"], ev["currency"], ev["unit"] = s["amount"], s["currency"] or ev["currency"], s["unit"] or ev["unit"]
        for k in ("ex_date", "record_date", "pay_date"):
            if s[k]:
                ev[k] = s[k]
        if s["dividend_type"] != "unknown" and ev["dividend_type"] in ("unknown", "regular"):
            ev["dividend_type"], ev["slot"] = s["dividend_type"], s["slot"] or ev["slot"]
        if s["status"] in ("declared", "approved"):
            ev["status"] = "declared"
        elif s["status"] == "proposed" and ev["status"] in ("company_forecast", "proposed"):
            ev["status"] = "proposed"
        elif s["status"] == "mention" and s["pay_date"] and ev["status"] in ("company_forecast", "proposed"):
            # a later report of the payment ("Distribution of a cash dividend of EUR 3.56 per share, with payment as of
            # June 1st, 2023": Sanofi's AGM results) settles the proposal, as it did when such a report came first (D-032)
            ev["status"] = "declared"
    ev["ex_date_derived"] = False
    if not ev["ex_date"] and ev["record_date"]:
        ev["ex_date"], ev["ex_date_derived"] = derive_ex(market, ev["record_date"]), True
    ev["first_known_at"] = min(v["known_at"] for v in versions if v["statement_id"] not in retracted)
    ev["last_known_at"] = max(v["known_at"] for v in versions if v["statement_id"] not in retracted)
    ev["n_versions"] = len({v["statement_id"] for v in versions if v["statement_id"] not in retracted})
    return ev


# ============================================================================ review decisions

def retract(iss: Issuer, statement_id: int, linked_by: str = "human") -> None:
    """Withdraw a reading from the event it was linked to (it stays on record, marked retracted)."""
    e = iss.active_event(statement_id)
    if e is not None:
        last = [v for v in e["versions"] if v["statement_id"] == statement_id][-1]
        iss.link(e, last, "retracted", "review_decision", None, linked_by)


def apply_decisions(con, iss: Issuer, log=print) -> int:
    """Apply the latest decision on each review item that has one not yet applied."""
    pending = rows(con, """
        SELECT DISTINCT ON (r.review_id) r.review_id, r.kind, d.decision_id, d.decision, d.target_event_id
        FROM review_items r JOIN review_decisions d USING (review_id)
        WHERE r.issuer_id=%s AND r.review_id IN (SELECT review_id FROM review_decisions WHERE applied_at IS NULL)
        ORDER BY r.review_id, d.decided_at DESC, d.decision_id DESC""", (iss.id,))
    for p in pending:
        sts: dict[str, list[dict]] = {}
        for r in rows(con, STATEMENT_SQL.replace("SELECT ", "SELECT x.role, ", 1)
                      + " JOIN review_item_statements x USING (statement_id) WHERE x.review_id=%s", (p["review_id"],)):
            sts.setdefault(r["role"], []).append(r)
        if p["kind"] == "extraction":
            if p["decision"] in ("accept_llm", "reject_both"):
                for s in sts.get("rule", []):
                    retract(iss, s["statement_id"])
            if p["decision"] in ("accept_rule", "reject_both"):
                for s in sts.get("llm", []):
                    retract(iss, s["statement_id"])
            # accepted LLM statements are now eligible; the normal pass below matches them
        else:
            for s in sts.get("subject", []):
                retract(iss, s["statement_id"])   # undo an earlier decision on this item, if any
                if p["decision"] == "link":
                    e = iss.events.get(p["target_event_id"])
                    if e:
                        change, amt = iss.change_for(e, s)
                        iss.link(e, s, change, "review_decision", None, "human", amount_changed=amt)
                elif p["decision"] == "new_event":
                    iss.create(s, "review_decision", "human")
        con.execute("UPDATE review_decisions SET applied_at=now() WHERE review_id=%s AND applied_at IS NULL", (p["review_id"],))
    return len(pending)


# ============================================================================ the run

ELIGIBLE = """
    WHERE s.issuer_id=%s AND s.superseded_at IS NULL
      AND NOT EXISTS (SELECT 1 FROM match_log m WHERE m.statement_id=s.statement_id)
      AND (s.method IN ('rule', 'xbrl')
           OR s.statement_id IN (   -- LLM readings only once a reviewer accepted them
               SELECT x.statement_id FROM review_item_statements x
               JOIN LATERAL (SELECT decision FROM review_decisions d WHERE d.review_id=x.review_id
                             ORDER BY decided_at DESC, decision_id DESC LIMIT 1) last ON true
               WHERE x.role='llm' AND last.decision='accept_llm'))
      AND NOT EXISTS (   -- rule readings a reviewer rejected never enter
               SELECT 1 FROM review_item_statements x
               JOIN LATERAL (SELECT decision FROM review_decisions d WHERE d.review_id=x.review_id
                             ORDER BY decided_at DESC, decision_id DESC LIMIT 1) last ON true
               WHERE x.statement_id=s.statement_id AND x.role='rule' AND last.decision IN ('accept_llm', 'reject_both'))
    ORDER BY s.known_at, CASE s.method WHEN 'xbrl' THEN 1 ELSE 0 END, s.accession, s.ordinal"""


def supersede_older_readings(con, issuer_id: int) -> int:
    """Mark superseded every reading of a filing for which the same extractor family (rules@, llm@) has
    since made a newer reading. Runs at the start of the company's matching transaction, so the old
    readings stop counting in the same commit that carries the new ones across (D-023)."""
    return con.execute("""
        UPDATE statements s SET superseded_at = now()
        WHERE s.issuer_id = %s AND s.superseded_at IS NULL AND s.accession IS NOT NULL
          AND EXISTS (SELECT 1 FROM extractions mine JOIN extractions newer
                        ON newer.accession = mine.accession AND newer.extractor <> mine.extractor
                       AND split_part(newer.extractor, '@', 1) = split_part(mine.extractor, '@', 1)
                       AND newer.extracted_at > mine.extracted_at
                      WHERE mine.accession = s.accession AND mine.extractor = s.extractor)""", (issuer_id,)).rowcount


def match_issuer(con, issuer: dict, run_id: int | None, log=print) -> dict:
    supersede_older_readings(con, issuer["issuer_id"])   # same transaction as everything below: one commit
    iss = Issuer(con, issuer, run_id)
    n_dec = apply_decisions(con, iss, log)
    tally: dict[str, int] = {}
    for s in rows(con, STATEMENT_SQL + ELIGIBLE, (iss.id,)):
        outcome = iss.match(s)
        tally[outcome] = tally.get(outcome, 0) + 1
    iss.sweep_superseded()
    if resynced := iss.resync():
        tally["resynced"] = resynced
    moved = iss.repair_xbrl_links()
    merged = iss.merge_duplicates()
    if merged:
        tally["merged"] = merged
    if moved:
        tally["xbrl_rehomed"] = moved
    if iss.withdrawn:
        tally["withdrawn"] = iss.withdrawn
    con.commit()
    if tally or n_dec:
        log(f"match {iss.ticker:6} window={iss.window():3}d decisions={n_dec} " + " ".join(f"{k}={v}" for k, v in sorted(tally.items())))
    return tally | ({"decisions": n_dec} if n_dec else {})


def match_all(tickers: list[str] | None = None, log=print) -> dict:
    con = connect()
    total: dict[str, int] = {}
    with Run(con, "match") as run:
        for issuer in rows(con, "SELECT issuer_id, ticker, market, match_window_days FROM v_issuers ORDER BY ticker"):
            if tickers and issuer["ticker"] not in tickers:
                continue
            for k, v in match_issuer(con, issuer, run.id, log).items():
                total[k] = total.get(k, 0) + v
        run.summary = total
    log(f"match: {total}")
    return total
