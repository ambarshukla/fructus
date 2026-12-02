"""The incremental matcher: permanent ids, confident links, and what goes to a person instead."""

from __future__ import annotations

from fructus.db import rows
from fructus.matcher import match_issuer


def run(con, iss):
    return match_issuer(con, iss, None, log=lambda *a: None)


def events(con, iss):
    return rows(con, "SELECT * FROM events WHERE issuer_id=%s ORDER BY event_id", (iss["issuer_id"],))


def outcome(con, sid):
    return rows(con, "SELECT outcome, rule FROM match_log WHERE statement_id=%s", (sid,))[0]


def test_moved_pay_date_keeps_the_same_event(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15", record="2024-02-01")
    run(con, iss)
    [e] = events(con, iss)
    # a later filing moves the pay date (no record date given): v1 made this a second dividend
    sid = world.statement(iss, "2024-01-20", amount=0.25, pay="2024-02-20")
    run(con, iss)
    [e2] = events(con, iss)
    assert e2["event_id"] == e["event_id"]
    assert str(e2["pay_date"]) == "2024-02-20"
    assert outcome(con, sid) == {"outcome": "linked", "rule": "same_amount_window"}


def test_next_quarter_is_a_new_event(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    world.statement(iss, "2024-04-10", amount=0.25, pay="2024-05-15")   # 90 days later: outside a 30-day window
    run(con, iss)
    assert len(events(con, iss)) == 2


def test_rerunning_adds_nothing(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    assert run(con, iss) == {"created": 1}
    assert run(con, iss) == {}
    assert len(events(con, iss)) == 1


def test_two_candidates_go_to_review(con, world):
    iss = world.issuer(window=60)
    world.statement(iss, "2024-01-01", amount=0.25, pay="2024-02-01")
    world.statement(iss, "2024-02-15", amount=0.25, pay="2024-03-15")
    run(con, iss)
    sid = world.statement(iss, "2024-02-20", amount=0.25, pay="2024-02-25")   # within 60 days of both
    run(con, iss)
    assert outcome(con, sid)["outcome"] == "review"
    cands = rows(con, "SELECT event_id FROM review_item_candidates")
    assert len(cands) == 2


def test_settled_dividend_is_not_changed_automatically(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    run(con, iss)
    # weeks after payment, a filing gives a different amount for the same pay date
    sid = world.statement(iss, "2024-03-20", amount=0.27, pay="2024-02-15")
    run(con, iss)
    assert outcome(con, sid) == {"outcome": "review", "rule": "closed_event_conflict"}
    [e] = events(con, iss)
    assert float(e["amount"]) == 0.25


def test_split_restatement_is_linked_not_applied(con, world):
    iss = world.issuer(splits=[("2024-06-10", 10)])
    world.statement(iss, "2024-01-10", amount=0.04, pay="2024-02-15")
    run(con, iss)
    sid = world.statement(iss, "2024-08-20", amount=0.004, pay="2024-02-15")   # quoted after a 10-for-1 split
    run(con, iss)
    assert rows(con, "SELECT change FROM event_versions WHERE statement_id=%s", (sid,))[0]["change"] == "restated_for_split"
    assert float(events(con, iss)[0]["amount"]) == 0.04


def test_late_arriving_older_filing_slots_into_history(con, world):
    iss = world.issuer()
    world.statement(iss, "2024-01-20", amount=0.26, pay="2024-02-15")   # the amended figure arrives first
    run(con, iss)
    world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")   # the original, ingested later
    run(con, iss)
    [e] = events(con, iss)
    assert float(e["amount"]) == 0.26            # the fold follows knowledge time, not arrival order
    assert str(e["first_known_at"])[:10] == "2024-01-10"


def test_cancellation_of_the_one_unpaid_dividend(con, world):
    iss = world.issuer(market="UK")
    world.statement(iss, "2020-02-18", amount=0.21, pay="2020-04-14", currency="USD", kind="interim")
    run(con, iss)
    sid = world.statement(iss, "2020-04-01", amount=None, status="cancelled")
    run(con, iss)
    assert outcome(con, sid)["outcome"] == "linked"
    assert events(con, iss)[0]["status"] == "cancelled"
    # repeating the cancellation weeks later is a confirmation, not a conflict
    sid2 = world.statement(iss, "2020-04-28", amount=None, status="cancelled")
    run(con, iss)
    assert outcome(con, sid2)["outcome"] == "linked"


def test_cancellation_with_several_unpaid_dividends_goes_to_review(con, world):
    iss = world.issuer(market="UK")
    world.statement(iss, "2020-02-18", amount=0.10, pay="2020-04-14", currency="USD")
    world.statement(iss, "2020-02-18", amount=0.20, pay="2020-06-14", currency="USD", kind="special")
    run(con, iss)
    sid = world.statement(iss, "2020-04-01", amount=None, status="cancelled")
    run(con, iss)
    assert outcome(con, sid) == {"outcome": "review", "rule": "cancellation_ambiguous"}
    assert {e["status"] for e in events(con, iss)} == {"declared"}


def test_proposal_then_declaration_is_one_event(con, world):
    iss = world.issuer(market="DE")
    world.statement(iss, "2024-02-20", amount=2.20, status="proposed", currency="EUR")
    run(con, iss)
    world.statement(iss, "2024-05-15", amount=2.20, record="2024-05-17", pay="2024-05-20", currency="EUR")
    run(con, iss)
    [e] = events(con, iss)
    assert e["status"] == "declared" and str(e["pay_date"]) == "2024-05-20"


def test_suspension_is_a_policy_action_not_a_dividend(con, world):
    iss = world.issuer()
    world.statement(iss, "2020-03-23", amount=None, status="suspended")
    run(con, iss)
    assert events(con, iss) == []
    assert len(rows(con, "SELECT * FROM policy_actions")) == 1


def reread(con, sid: int, **changes) -> int | None:
    """A newer extractor version re-reads the filing behind statement `sid`: the old reading is superseded,
    and (unless changes={'gone': True}) a new reading with the given changes is added."""
    con.execute("UPDATE statements SET superseded_at=now() WHERE statement_id=%s", (sid,))
    if changes.pop("gone", False):
        con.commit()
        return None
    cols = ("issuer_id", "method", "accession", "ordinal", "known_at", "dividend_type", "slot", "status", "amount", "currency",
            "unit", "ex_date", "record_date", "pay_date", "quote")
    old = rows(con, f"SELECT {', '.join(cols)} FROM statements WHERE statement_id=%s", (sid,))[0] | changes
    new = con.execute(f"INSERT INTO statements ({', '.join(cols)}, extractor) VALUES ({', '.join(['%s'] * len(cols))}, 'test@2') "
                      "RETURNING statement_id", tuple(old[c] for c in cols)).fetchone()["statement_id"]
    con.commit()
    return new


def test_identical_reread_keeps_the_event(con, world):
    iss = world.issuer()
    sid = world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    run(con, iss)
    [e] = events(con, iss)
    new = reread(con, sid)
    run(con, iss)
    assert outcome(con, new) == {"outcome": "linked", "rule": "carried_from_previous_reading"}
    [e2] = events(con, iss)
    assert (e2["event_id"], e2["status"], e2["n_versions"]) == (e["event_id"], "declared", 1)


def test_reading_that_disappears_withdraws_the_event(con, world):
    iss = world.issuer()
    good = world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    junk = world.statement(iss, "2019-07-31", amount=1000, pay="2021-01-21")   # GE 2019: a preferred redemption clause
    run(con, iss)
    assert len(events(con, iss)) == 2
    reread(con, good)
    reread(con, junk, gone=True)            # the fixed rules no longer read it as a dividend
    assert run(con, iss)["withdrawn"] == 1
    statuses = sorted(e["status"] for e in events(con, iss))
    assert statuses == ["declared", "withdrawn"]      # kept, with its id and history, not deleted
    assert len(rows(con, "SELECT * FROM v_events")) == 1


def test_changed_reading_amends_through_normal_matching(con, world):
    iss = world.issuer()
    sid = world.statement(iss, "2024-01-10", amount=0.25, pay="2024-02-15")
    run(con, iss)
    new = reread(con, sid, amount=0.26)     # the new rules read the amount differently
    run(con, iss)
    assert outcome(con, new)["rule"] == "exact_date"
    [e] = events(con, iss)
    assert float(e["amount"]) == 0.26


def test_open_review_about_a_superseded_reading_is_retired(con, world):
    iss = world.issuer(market="UK")
    world.statement(iss, "2020-02-18", amount=0.10, pay="2020-04-14", currency="USD")
    world.statement(iss, "2020-02-18", amount=0.20, pay="2020-06-14", currency="USD", kind="special")
    run(con, iss)
    sid = world.statement(iss, "2020-04-01", amount=None, status="cancelled")
    run(con, iss)
    assert len(rows(con, "SELECT * FROM review_items WHERE superseded_at IS NULL")) == 1
    reread(con, sid, gone=True)             # it was a share cancellation after all
    run(con, iss)
    assert rows(con, "SELECT * FROM review_items WHERE superseded_at IS NULL") == []


def xbrl(con, iss, start: str, end: str, value: float, filed: str) -> int:
    """One quarter's CommonStockDividendsPerShareDeclared from XBRL, first filed on `filed`."""
    fid = con.execute("""INSERT INTO xbrl_facts (issuer_id, concept, unit, period_start, period_end, value, form, filed, accession)
                         VALUES (%s,'CommonStockDividendsPerShareDeclared','USD/shares',%s,%s,%s,'10-Q',%s,%s) RETURNING fact_id""",
                      (iss["issuer_id"], start, end, value, filed, f"x-{start}")).fetchone()["fact_id"]
    sid = con.execute("""INSERT INTO statements (issuer_id, method, fact_id, extractor, ordinal, known_at, dividend_type, status,
                             amount, currency, unit, period_start, period_end, quote)
                         VALUES (%s,'xbrl',%s,'xbrl@companyfacts',1,%s,'regular','declared',%s,'USD','per_share',%s,%s,'x')
                         RETURNING statement_id""",
                      (iss["issuer_id"], fid, filed + "T23:59:00Z", value, start, end)).fetchone()["statement_id"]
    con.commit()
    return sid


def test_xbrl_only_quarters_stay_separate(con, world):
    """GE: no declarations in the text, so each quarter is an XBRL-only event dated by the 10-Q that reported it,
    which falls inside the NEXT quarter. That must not swallow the next quarter's fact."""
    iss = world.issuer()
    xbrl(con, iss, "2022-04-01", "2022-06-30", 0.08, "2022-07-26")
    xbrl(con, iss, "2022-07-01", "2022-09-30", 0.08, "2022-10-25")
    zero = xbrl(con, iss, "2022-10-01", "2022-12-31", 0.0, "2023-02-10")
    run(con, iss)
    assert len(rows(con, "SELECT * FROM v_events")) == 2
    assert outcome(con, zero) == {"outcome": "ignored", "rule": "xbrl_zero"}


def test_xbrl_left_alone_by_a_reread_moves_to_its_quarter(con, world):
    """AAPL 2020: a phantom event (read from a 10-K) once held the quarter's XBRL total. When the fixed rules drop the
    phantom reading, the phantom is withdrawn and the XBRL total sits on the real dividend of that quarter."""
    iss = world.issuer()
    world.statement(iss, "2020-10-29", amount=0.205, pay="2020-11-12", record="2020-11-09")
    phantom = world.statement(iss, "2020-10-30", amount=0.205, pay="2020-08-28", record="2020-08-24")
    run(con, iss)
    x = xbrl(con, iss, "2020-09-27", "2020-12-26", 0.205, "2021-01-28")
    run(con, iss)
    reread(con, phantom, gone=True)
    tally = run(con, iss)
    # since D-032 the phantom (announced 30 Oct, record date 24 Aug) is placed by its record date, in the quarter
    # before: the XBRL total went to the real November dividend from the start, so nothing has to move now
    assert tally["withdrawn"] == 1 and "xbrl_rehomed" not in tally
    [e] = rows(con, "SELECT * FROM v_events")
    assert str(e["pay_date"]) == "2020-11-12"
    linked = rows(con, "SELECT event_id, change FROM event_versions WHERE statement_id=%s ORDER BY recorded_at", (x,))
    assert [v["change"] for v in linked] == ["xbrl_confirms"] and linked[-1]["event_id"] == e["event_id"]
    assert run(con, iss) == {}     # repaired once; nothing to do on the next run


def test_xbrl_quarter_total_is_placed_by_its_quarter(con, world):
    """AT&T: Q1 2025's total was first tagged as a comparative in the Q1 2026 10-Q. The event is first seen in
    2026, but v_events.quarter_end places it in Q1 2025; a text-described event has no quarter_end."""
    iss = world.issuer()
    xbrl(con, iss, "2025-01-01", "2025-03-31", 0.2775, "2026-04-27")
    world.statement(iss, "2026-03-27", amount=0.2775, pay="2026-05-01", record="2026-04-10")
    run(con, iss)
    got = {str(e["quarter_end"]): str(e["first_seen"]) for e in rows(con, "SELECT * FROM v_events ORDER BY id")}
    assert got == {"2025-03-31": "2026-04-27", "None": "2026-03-27"}


def test_approval_reported_after_payment_links_to_the_paid_dividend(con, world):
    """Sanofi: 6-Ks filed months after the May payment say "shareholders approved ... EUR 3.92": not a new dividend."""
    iss = world.issuer(market="FR")
    world.statement(iss, "2025-05-05", amount=3.92, pay="2025-05-14", currency="EUR", kind="unknown")
    later = world.statement(iss, "2025-07-31", amount=3.92, status="approved", currency="EUR", kind="unknown")
    run(con, iss)
    assert len(rows(con, "SELECT * FROM v_events")) == 1
    assert outcome(con, later) == {"outcome": "linked", "rule": "approval_after_payment"}
    # a proposal of the same amount for NEXT year is not pulled back onto last year's payment
    nxt = world.statement(iss, "2026-02-01", amount=3.92, status="proposed", currency="EUR", kind="unknown")
    run(con, iss)
    assert outcome(con, nxt)["rule"] != "approval_after_payment"


def test_q4_is_derived_from_the_annual_figure(con, world):
    """3M/GE/AT&T tag three quarters a year; the fourth exists only inside the annual total (found against an external
    dividend history: every Q4 was missing). Q4 = annual minus the three quarters, knowable from the 10-K."""
    from fructus.xbrl import xbrl_statements
    iss = world.issuer()
    for start, end, value, filed in [("2025-01-01", "2025-03-31", 0.73, "2025-04-22"), ("2025-04-01", "2025-06-30", 0.73, "2025-07-22"),
                                     ("2025-07-01", "2025-09-30", 0.73, "2025-10-21"), ("2025-01-01", "2025-12-31", 2.92, "2026-02-05")]:
        con.execute("""INSERT INTO xbrl_facts (issuer_id, concept, unit, period_start, period_end, value, form, filed, accession)
                       VALUES (%s,'CommonStockDividendsPerShareDeclared','USD/shares',%s,%s,%s,'10-Q',%s,%s)""",
                    (iss["issuer_id"], start, end, value, filed, f"a-{end}"))
    assert xbrl_statements(con, iss["issuer_id"], {"windows": [["2020-01-01", "2099-12-31"]]}, None) == 4
    assert xbrl_statements(con, iss["issuer_id"], {"windows": [["2020-01-01", "2099-12-31"]]}, None) == 0   # adds once
    con.commit()
    run(con, iss)
    q = rows(con, "SELECT amount, quarter_end, first_seen FROM v_events ORDER BY quarter_end")
    assert [(e["amount"], str(e["quarter_end"])) for e in q][-1] == (0.73, "2025-12-31")
    assert str(q[-1]["first_seen"]) == "2026-02-05"


def test_duplicates_left_by_carried_readings_are_merged(con, world):
    """An identical re-read is carried to the event its earlier reading was on, so a duplicate made before a rule was
    fixed survives the fix. Two dated events for the same dividend are merged (append-only, id kept as merged)."""
    iss = world.issuer()
    a = world.statement(iss, "2026-10-28", amount=0.22, pay="2026-12-14", record="2026-12-07")
    run(con, iss)
    # simulate the old wrong state: a second event for the same dividend, as a carried reading would leave it
    b = world.statement(iss, "2026-10-29", amount=0.22, pay="2026-12-14", record="2026-12-07")
    con.execute("INSERT INTO match_log (statement_id, outcome, rule) VALUES (%s, 'created', 'test')", (b,))
    eid = con.execute("""INSERT INTO events (issuer_id, dividend_type, status, amount, currency, unit, record_date, pay_date,
                         first_known_at, last_known_at, n_versions) VALUES (%s,'regular','declared',0.22,'USD','per_share',
                         '2026-12-07','2026-12-14','2026-10-29T16:00Z','2026-10-29T16:00Z',1) RETURNING event_id""",
                      (iss["issuer_id"],)).fetchone()["event_id"]
    con.execute("""INSERT INTO event_versions (event_id, seq, statement_id, known_at, change, match_rule, linked_by)
                   VALUES (%s,1,%s,'2026-10-29T16:00Z','new','test','auto')""", (eid, b))
    con.commit()
    assert run(con, iss)["merged"] == 1
    assert len(rows(con, "SELECT * FROM v_events")) == 1
    merged = rows(con, "SELECT status, merged_into FROM events WHERE status='merged'")
    assert len(merged) == 1 and merged[0]["merged_into"] is not None
    assert run(con, iss) == {}
    assert a


def test_a_later_declaration_does_not_date_an_earlier_xbrl_quarter(con, world):
    """Alphabet 2025: its earnings 8-Ks were unread, so each quarter was an undated XBRL-only event. Once the 8-Ks
    were read, the Dec 2025 declaration (announced 29 Oct) filled the Q2 2025 XBRL event (pending_fill), which then
    claimed to be known in July. A declaration only dates the XBRL quarter it was made in; the XBRL total moves to
    the dividend of its own quarter."""
    iss = world.issuer()
    xbrl(con, iss, "2025-04-01", "2025-06-30", 0.21, "2025-07-24")    # Q2, nothing read from text yet
    run(con, iss)
    world.statement(iss, "2025-04-24", amount=0.21, pay="2025-06-16", record="2025-06-09")   # Q2's declaration, read late
    world.statement(iss, "2025-10-29", amount=0.21, pay="2025-12-15", record="2025-12-08")   # Q4's declaration
    run(con, iss)
    got = sorted((str(e["pay_date"]), str(e["first_seen"])) for e in rows(con, "SELECT * FROM v_events"))
    assert got == [("2025-06-16", "2025-04-24"), ("2025-12-15", "2025-10-29")]
    assert run(con, iss) == {}


def test_an_xbrl_total_left_on_a_later_quarter_moves_back(con, world, monkeypatch):
    """Production holds links made before D-031: Alphabet's Dec 2026 dividend kept Q1 2026's XBRL total, so it was
    'first known' in April and the Q2 2026 reconciliation counted it twice. The repair moves the total to the dividend
    declared in its own quarter (D-032)."""
    iss = world.issuer()
    xbrl(con, iss, "2026-01-01", "2026-03-31", 0.21, "2026-04-30")
    run(con, iss)
    world.statement(iss, "2026-10-29", amount=0.21, pay="2026-12-14", record="2026-12-07")
    monkeypatch.setattr("fructus.matcher.in_quarter", lambda lo, hi, s: True)   # matching as before D-031
    run(con, iss)
    assert [str(e["first_seen"]) for e in rows(con, "SELECT * FROM v_events")] == ["2026-04-30"]   # the bug, reproduced
    monkeypatch.undo()
    world.statement(iss, "2026-02-04", amount=0.21, pay="2026-03-16", record="2026-03-09")   # Q1's own declaration
    tally = run(con, iss)
    assert tally["xbrl_rehomed"] == 1
    got = sorted((str(e["pay_date"]), str(e["first_seen"])) for e in rows(con, "SELECT * FROM v_events"))
    assert got == [("2026-03-16", "2026-02-04"), ("2026-12-14", "2026-10-29")]
    assert run(con, iss) == {}


def test_a_total_moved_back_to_an_event_it_left_counts_again(con, world):
    """D-032: a reading counts unless its LAST version on the event is a retraction. Before, a total moved off an event
    and later moved back counted nowhere (GE Q1 2019 and META Q4 2025 in production)."""
    from fructus.matcher import in_force, out_of_force
    vs = [{"statement_id": 7, "seq": 1, "change": "xbrl_confirms"}, {"statement_id": 7, "seq": 2, "change": "retracted"},
          {"statement_id": 7, "seq": 3, "change": "xbrl_confirms"}, {"statement_id": 8, "seq": 4, "change": "new"},
          {"statement_id": 8, "seq": 5, "change": "retracted"}]
    assert out_of_force(vs) == {8}
    assert [v["seq"] for v in in_force(vs)] == [3]   # one version per reading: the latest link


def test_a_report_of_the_payment_settles_a_proposal(con, world):
    """Sanofi 2023: the board's proposal (Feb) and, after the AGM, a report that the dividend was paid on 1 June. Once the
    proposal was read, the event stayed 'proposed' with a pay date in the past (D-032)."""
    iss = world.issuer()
    world.statement(iss, "2023-02-03", amount=3.56, status="proposed")
    world.statement(iss, "2023-06-02", amount=3.56, pay="2023-06-01", status="mention")
    run(con, iss)
    [e] = rows(con, "SELECT * FROM v_events")
    assert (e["status"], str(e["pay_date"]), str(e["first_seen"])) == ("paid", "2023-06-01", "2023-02-03")


def test_year_total_at_an_interim_payer_is_not_a_dividend():
    from types import SimpleNamespace

    from fructus.matcher import Issuer
    base = {"method": "rule", "slot": None, "dividend_type": "unknown", "pay_date": None, "record_date": None, "ex_date": None}
    total = base | {"status": "proposed", "quote": "to pay a dividend of EUR 2.64 per share for the 2021 fiscal year"}
    agm = base | {"status": "approved", "quote": "The Shareholders' Meeting of May 29, 2026 approved the distribution of "
                                                 "an ordinary dividend at EUR 3.40 per share."}
    final = total | {"slot": "final"}
    interim_payer, annual_payer = SimpleNamespace(pays_interims=True), SimpleNamespace(pays_interims=False)
    assert Issuer.annual_total(interim_payer, total) and Issuer.annual_total(interim_payer, agm)
    assert not Issuer.annual_total(interim_payer, final)            # a final is a payment
    assert not Issuer.annual_total(annual_payer, total)             # SAP / Sanofi: the year's dividend IS the payment
    # KB: the rest of the year after the interim, whose "total" is the money paid out
    rest = base | {"status": "approved", "quote": "a cash dividend of KRW 2,190 per common share (excluding the quarterly "
                   "dividend amount of KRW 750 per common share that has already been paid) for a total dividend amount of "
                   "KRW 853,299,193,650, subject to shareholder approval."}
    assert not Issuer.annual_total(interim_payer, rest)
    # a special is its own payment, unless the figure is the sum of the year
    special = base | {"dividend_type": "special", "status": "proposed"}
    assert Issuer.annual_total(interim_payer, special | {"quote": "dividend for fiscal year 2022 (ordinary plus special) "
                                                                  "would be EUR 3.81/share"})
    assert not Issuer.annual_total(interim_payer, special | {"quote": "a special interim dividend of EUR 1.00 per share "
                                                                      "for fiscal year 2022"})


def test_final_never_links_to_an_interim():
    from fructus.matcher import Issuer
    e = {"slot": "interim", "dividend_type": "regular", "currency": "EUR"}
    s = {"slot": "final", "kind": "final", "currency": "EUR"}
    assert not Issuer.compatible(e, s)
    assert Issuer.compatible(e, s | {"slot": "interim", "kind": "interim"})
