"""Extractor tests. Sentences are paraphrased from the shapes seen in real filings."""

from fructus.matcher import bday_shift, derive_ex
from fructus.rules import extract, find_amounts, find_dates


def one(text, market="US"):
    out = [s for s in extract(text, market) if s.status != "mention"]
    assert len(out) == 1, out
    return out[0]


def test_us_special_with_dates():
    s = one("The Board of Directors has declared a special cash dividend of $15.00 per share. "
            "The dividend is payable on January 12, 2024, to shareholders of record as of the close of business on December 28, 2023.")
    assert (s.kind, s.status, s.amount, s.currency) == ("special", "declared", 15.0, "USD")
    assert (s.record_date, s.pay_date) == ("2023-12-28", "2024-01-12")


def test_uk_dates_day_first_and_ex_date():
    s = one("The Directors have approved a second interim dividend for 2025 of $0.10 per ordinary share. "
            "The dividend will be payable on 26 September 2025 to holders of record on 15 August 2025. "
            "The ex-dividend date is 14 August 2025.", "UK")
    assert (s.kind, s.ex_date, s.record_date, s.pay_date) == ("interim", "2025-08-14", "2025-08-15", "2025-09-26")


def test_lookahead_stops_at_next_amount():
    out = extract("The Board declared a quarterly dividend of $0.50 per share.\n"
                  "The Board also declared a dividend of $0.60 per share payable on March 1, 2025 to holders of record on February 1, 2025.")
    first = [s for s in out if s.amount == 0.5][0]
    assert first.pay_date is None


def test_cancellation_needs_dividend_nearby():
    assert not [s for s in extract("Fees generated from issuance and cancellation of ADSs, a dividend fee has been introduced.", "UK")
                if s.status == "cancelled"]
    s = [s for s in extract("The Board has decided to cancel the fourth interim dividend for 2019 of $0.21 per ordinary share.", "UK")
         if s.status == "cancelled"]
    assert s and s[0].amount == 0.21


def test_status_only_suspension():
    s = [x for x in extract("The company will suspend its dividend until further notice.") if x.status == "suspended"]
    assert s and s[0].amount is None


def test_pence_yen_won():
    assert find_amounts("a final dividend of 5.5p per ordinary share")[0][1:3] == (0.055, "GBP")
    assert find_amounts("year-end dividend of 50 yen per share")[0][1:3] == (50.0, "JPY")
    assert find_amounts("a cash dividend of KRW 1,000 per common share")[0][1:3] == (1000.0, "KRW")


def test_annualised_amount_is_not_a_dividend():
    # found by the XBRL reconciliation on real data
    out = extract("The Board also declared a quarterly cash dividend, including a quarterly increase from 57 to 65 cents "
                  "per share, or $2.60 per share on an annualized basis.")
    assert [s.amount for s in out] == [0.65]
    # ...but the annualised figure that FOLLOWS a real amount must not knock that amount out
    # (regression: Costco's 2025 raise "$1.16 to $1.30 per share, $5.20 on an annualized basis" was lost)
    out = extract("The Board declared a quarterly cash dividend and approved a quarterly increase from $1.16 to $1.30 per share, "
                  "$5.20 on an annualized basis. The dividend is payable May 16, 2025, to shareholders of record on May 2, 2025.")
    assert [(s.amount, s.pay_date) for s in out if s.status != "mention"] == [(1.30, "2025-05-16")]


def test_totals_are_not_per_share():
    assert find_amounts("dividends of $1.27 billion were paid") == []


def test_ads_and_preference_excluded():
    assert not [s for s in extract("The dividend of $0.50 per ADS will be payable on 20 November 2019.", "UK") if s.amount]
    assert not extract("A quarterly dividend of $15.50 per 6.20% non-cumulative preference share is payable on 15 December 2019.", "UK")


def test_hard_wrapped_plain_text_filing():
    text = ("The Board has therefore met and, in response to the request, has cancelled the fourth\n"
            "interim dividend of US$0.21 per ordinary share, which was scheduled to\n"
            "be paid on 14 April 2020.\n")
    s = [x for x in extract(text, "UK") if x.status == "cancelled"]
    assert s and (s[0].amount, s[0].pay_date) == (0.21, "2020-04-14")


def test_lessons_from_review_queue():
    # both found where the LLM beat the rules on a real filing
    s = one("The Board expects that the first quarter 2020 interim dividend will be $0.47 per share.", "UK")
    assert s.status == "forecast"
    assert not [x for x in extract("Shell has delivered on commitments, cancelling the Scrip Dividend Programme.", "UK")
                if x.status == "cancelled"]


def test_japan_resolution_table():
    # shape of a Japanese earnings report (flattened table): actual row, then a scheduled row
    text = ("(1) Cash dividends Type of Total cash Dividends Resolutions Record date Effective date shares dividends per share "
            "Common 652,446 million yen 50.0 yen March 31, 2025 May 26, 2025 on May 8, 2025 "
            "(2) Dividends whose record date falls in the year ending March 31, 2027 Scheduled to be Type of Total cash Dividends "
            "Record date Effective date resolved shares dividends per share Common 651,697 million yen 50.0 yen March 31, 2026 May 26, 2026")
    out = [s for s in extract(text, "JP") if s.currency == "JPY"]
    assert [(s.status, s.record_date, s.pay_date) for s in out] == [
        ("declared", "2025-03-31", "2025-05-26"), ("proposed", "2026-03-31", "2026-05-26")]


def test_share_cancellation_is_not_dividend_cancellation():
    for s in ["The cancellation of these shares constitutes the cancellation of treasury shares acquired within the limits of profits available for dividends.",
              "Shareholder return policies, including a progressive dividend policy, and the acquisition and/or cancellation of treasury shares.",
              "All the Scheme Shares in issue on the Scheme Record Date will be cancelled in exchange for the Scheme Consideration (less the Dividend Adjustment).",
              "Distributions in the form of common share dividend paid and share buybacks for cancellation executed in 2022.",
              "When cash dividends and treasury share cancellations are combined, the total shareholder return rate amounts to 29.8%.",
              "The Company will flexibly mix dividend payout and share buyback /cancellation over a three-year period."]:
        assert not [x for x in extract(s, "KR") if x.status == "cancelled"]


def test_dates():
    assert [d for _, d in find_dates("March 31, 2025 and 1 April 2025 and 2025-04-02")] == ["2025-03-31", "2025-04-01", "2025-04-02"]


def test_ex_date_rule_by_settlement_cycle():
    assert derive_ex("US", "2024-05-10") == "2024-05-09"   # T+2: one business day before record
    assert derive_ex("US", "2024-06-10") == "2024-06-10"   # T+1: ex = record
    assert bday_shift("2025-08-18", -1) == "2025-08-15"    # Monday -> Friday


def test_false_cancellations_from_the_match_review_queue():
    """Real sentences that v1 applied as dividend cancellations and v2's matcher sent to review."""
    for text, market in [
        ("Capital does not change due to the cancellation of acquired stocks within the range of dividend payable income.", "KR"),
        ("These positive effects were partially offset by the effects from share cancellation and cash dividends paid to "
         "Deutsche Bank shareholders.", "DE"),
        ("The increase of € 1.3 billion is mainly attributable to the distributable profit generated in 2024 as well as an increase "
         "in other revenue reserves, partly offset by effect from share cancellation and dividend distribution.", "DE"),
        ("POSCO HOLDINGS will pursue a balanced shareholder return policy by enhancing shareholder value through corporate growth "
         "while returning profits to shareholders through treasury share cancellations and base dividends.", "KR"),
        ("Boeing will not pay any dividend or make any distribution on shares of Common Stock held in treasury.", "US"),
        ("(a) The board of directors of Parent shall have ratified, authorized and approved the Contribution and Distribution and "
         "not withdrawn such authorization and approval, and shall have declared the dividend of SpinCo Common Stock to Parent "
         "stockholders.", "US"),
    ]:
        assert [s for s in extract(text, market) if s.status == "cancelled"] == [], text


def test_real_dividend_cancellation_still_found():
    s = one("The Board has cancelled the fourth interim dividend for 2019 of $0.21 per ordinary share.", "UK")
    assert (s.status, s.amount) == ("cancelled", 0.21)


def test_preferred_redemption_terms_are_not_a_dividend():
    text = ("The corporation may redeem, to the extent of lawfully available funds, the Series D, at the option of the corporation, "
            "in whole or in part, from time to time, on any dividend payment date on or after January 21, 2021, at a redemption "
            "price equal to $1,000 per share, plus any declared and unpaid dividends, without accumulation of any undeclared dividends.")
    assert extract(text, "US") == []
