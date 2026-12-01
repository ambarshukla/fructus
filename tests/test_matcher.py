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
