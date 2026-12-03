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


def test_joint_venture_suspension_is_not_the_issuers():
    # TotalEnergies 2021: a Myanmar joint venture stopped paying its owners; TotalEnergies' own dividend went on
    t = "| · | TotalEnergies and Chevron decide to suspend distribution of dividends from gas transport company in Myanmar |"
    assert not [x for x in extract(t, "FR") if x.status == "suspended"]
    assert [x for x in extract("The Board decided to suspend the dividend from the third quarter.", "UK") if x.status == "suspended"]


def test_hypothetical_and_record_date_cancellations_are_not_cancelled_dividends():
    for t in ["In addition, if it is decided not to pay out dividends, the interest for the above bonds may also not be paid.",
              "Citibank, as Depositary under the Deposit Agreement, has cancelled the ADS Record Date for Shinhan Financial "
              "Group's FY2023 year-end cash dividends, which was initially scheduled for February 23, 2024."]:
        assert not [x for x in extract(t, "KR") if x.status == "cancelled"]


def test_attached_subsidiary_results_are_skipped():
    t = ("Toyota Motor Corporation (7203) Financial Results for FY2025. The year-end dividend will be 50 yen per share.\n"
         "Hino Motors, Ltd. (7205) Financial Results for the Fiscal Year Ending March 31, 2025. However, retained earnings "
         "turned negative, so we are sorry to inform you that we will not pay a year-end dividend.")
    assert [x for x in extract(t, "JP") if x.status == "cancelled"]          # without the issuer's code: misread
    got = extract(t, "JP", "7203")
    assert not [x for x in got if x.status == "cancelled"] and [x.amount for x in got] == [50.0]


def test_subsidiary_paying_its_parent_is_not_a_dividend():
    t = ("On February 7, 2022, the board of directors of Kookmin Bank, a wholly-owned subsidiary of KB Financial Group, passed a "
         "resolution to declare a cash dividend of KRW 2,550 per common share.")
    assert not extract(t, "KR")
    t = ("On February 6, 2025, the board of directors of Shinhan Financial Group passed a resolution to declare year-end cash "
         "dividends for FY2024 of KRW 540 per common share, subject to shareholder approval.")
    assert [x.amount for x in extract(t, "KR")] == [540.0]


def test_subsidiary_cut_by_a_line_break():
    t = ("On December 16, 2025, the board of directors of KB Securities, a wholly-owned subsidiary of KB\n\n"
         "Financial Group Inc., passed a resolution to declare an interim cash dividend of KRW 1,004 per common share.")
    assert not extract(t, "KR")
    t = ("Shinhan Bank resolved to establish a record date for an interim dividend and to declare an interim cash dividend of "
         "KRW 630.67 per common share. This disclosure relates to the determination of the shareholder entitled to receive such "
         "dividend. As the sole shareholder of Shinhan Bank, the Company is entitled to receive the entire amount of the interim "
         "dividend. The record date is November 5, 2026.")
    assert not extract(t, "KR")


def test_record_date_three_sentences_on_but_not_past_a_buyback():
    t = ("On February 5, 2026, the board of directors of KB Financial Group passed a resolution to declare a cash dividend of "
         "KRW 1,605 per common share. Such cash dividend amount per common share does not include the quarterly dividends "
         "that have already been paid (KRW 2,762 per share). In the event of any changes to the net income, the board has "
         "delegated the authority to adjust the dividend. The record date is February 27, 2026 (Korea local time).")
    assert [(x.amount, x.record_date) for x in extract(t, "KR")] == [(1605.0, "2026-02-27")]
    t = ("On November 30, 2023, the Board of Directors declared a cash dividend of $0.30 per share, which was paid in January "
         "2024 to shareholders of record as of December 11, 2023. The Company did not declare a dividend for fiscal 2022. "
         "Share Repurchase Program. Effective February 7, 2024, the Board of Directors authorized the Company to repurchase "
         "400 million shares.")
    assert [x.pay_date for x in extract(t)] == [None]


def test_dividends_already_paid_are_history():
    t = ("Such dividend amount does not include the quarterly cash dividends that have already been paid in fiscal year 2022 "
         "(three dividend payments each in the amount of KRW 500 per common share for the first, second and third quarters).")
    assert not [x for x in extract(t, "KR") if x.amount == 500.0]


def test_final_wins_over_the_interims_it_mentions():
    t = ("The Board of Directors has proposed to the Shareholders' meeting of May 25, 2022 to pay a dividend of €2.64 per share "
         "for the 2021 fiscal year, i.e. a balance of €0.66 per share to be distributed after deduction of those first three "
         "interim dividends.")
    assert {(x.kind, x.amount) for x in extract(t, "FR")} == {("unknown", 2.64), ("final", 0.66)}
    t = ("Subject to the Shareholders' decision on May 26, 2023, considering the first three interim dividends already decided "
         "by the Board of Directors, the final ordinary dividend for the fiscal year 2022 will be €0.74 per share.")
    assert [(x.kind, x.status, x.amount) for x in extract(t, "FR")] == [("final", "proposed", 0.74)]
    hsbc = "The Board has announced a fourth interim dividend for 2023 of $0.31 per ordinary share, in lieu of a final dividend."
    assert [x.kind for x in extract(hsbc, "UK")] == ["interim"]


def test_fiscal_year_timetable():
    # TotalEnergies' half-year report, as flattened from its HTML table (zero-width spaces and empty cells included)
    t = ("The dividend for fiscal year 2021 was paid according to the following timetable: ​ | ​ | Dividend 2021 | | "
         "First interim | | Second interim | | Third interim | | Final | Amount | ​ | € 0.66 | ​ | € 0.66 | ​ | € 0.66 | "
         "​ | € 0.66 | Set date | ​ | April 28, 2021 | ​ | July 28, 2021 | ​ | October 27, 2021 | ​ | May 25, 2022 | "
         "Ex-dividend date | ​ | September 21, 2021 | ​ | January 3, 2022 | ​ | March 22, 2022 | ​ | June 21, 2022 | "
         "Payment date | ​ | October 1, 2021 | ​ | January 13, 2022 | ​ | April 1, 2022 | ​ | July 1, 2022 |")
    got = [(x.kind, x.amount, x.ex_date, x.pay_date) for x in extract(t, "FR") if x.pay_date]
    assert ("final", 0.66, "2022-06-21", "2022-07-01") in got
    assert len([g for g in got if g[0] == "interim"]) == 3


def test_part_year_timetable_and_the_boards_own_sentence():
    # TotalEnergies' July 2021 release: the first interim was set in April, before the scan window opened, and this table
    # is its only record. The second interim also has the Board's sentence, which stays the evidence for it.
    t = ("Furthermore, on July 28, 2021 the Board of Directors decided to set the second interim dividend for the fiscal year "
         "2021 at 0.66 euro per share, equal to the first interim dividend. This second interim dividend will be paid in cash "
         "on January 13, 2022 (the ex-dividend date will be January 3, 2022). ​ ​ | ​ | ​ | ​ | ​ | Dividend 2021 | | First "
         "interim | | Second interim | Amount | ​ | € 0.66 | ​ | € 0.66 | Set date | ​ | April 28, 2021 | ​ | July 28, 2021 | "
         "Ex-dividend date | ​ | September 21, 2021 | ​ | January 3, 2022 | Payment date | ​ | October 1, 2021 | ​ | "
         "January 13, 2022 | ​ Earnings per share in Euro")
    got = {x.pay_date: (x.kind, x.amount, x.ex_date, x.quote[:12]) for x in extract(t, "FR") if x.pay_date}
    assert got["2021-10-01"] == ("interim", 0.66, "2021-09-21", "Dividend 202")
    assert got["2022-01-13"][3] == "Furthermore,"
    assert len(got) == 2
    # columns out of the company's order are not this table
    assert not [x for x in extract("Dividend 2021 | Second interim | First interim | Amount | € 0.66 | € 0.66 | "
                                   "Ex-dividend date | September 21, 2021 | January 3, 2022 | Payment date | "
                                   "October 1, 2021 | January 13, 2022 |", "FR") if x.pay_date]


def test_the_part_a_figure_leaves_out_and_korean_record_dates():
    t = ("On February 8, 2022, the board of directors of KB Financial Group passed a resolution to declare a cash dividend "
         "of KRW 2,190 per common share (excluding the quarterly dividend amount of KRW 750 per common share that has "
         "already been paid) for a total dividend amount of KRW 853,299,193,650, subject to shareholder approval.")
    assert [x.amount for x in extract(t, "KR")] == [2190.0]
    t = ("KB Financial Group, for the first time in its history, announced a quarterly dividend of Won 750 per share as "
         "of June 30, 2021.")
    assert [x.record_date for x in extract(t, "KR")] == ["2021-06-30"]
    assert [x.record_date for x in extract(t, "US")] == [None]   # elsewhere "as of" is a balance date


def test_a_subsidiary_named_in_the_sentence_before():
    t = ("On March 6, 2023, KB Financial Group disclosed that the board of directors of KB Securities Co., Ltd. "
         "(“KB Securities”), a wholly-owned subsidiary of KB Financial Group, passed a new resolution on March 6, "
         "2023 (the “New Resolution”) to amend its previous declaration of cash dividends.\n"
         "The New Resolution declared a cash dividend of KRW 334 per common share for a total dividend amount of KRW 100 "
         "billion, subject to shareholder approval.")
    assert extract(t, "KR") == []


def test_final_announced_with_its_timetable():
    t = ("Consequently, taking into account the three interim dividends of 0.74 €/share previously decided by the Board of "
         "Directors, the final dividend for fiscal year 2023 will be 0.79 €/share.\nSubject to approval at the Shareholders'\n"
         "Meeting, the final dividend will be detached and paid in cash, according to the following timetable:\n| | Shareholders "
         "| ADS holders |\n| Ex-dividend date | June 19, 2024 | June 18, 2024 |\n| Payment date | July 1, 2024 | July 11, 2024 |")
    got = [(x.kind, x.status, x.amount, x.ex_date, x.pay_date) for x in extract(t, "FR") if x.pay_date]
    assert got == [("final", "proposed", 0.79, "2024-06-19", "2024-07-01")]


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


def test_past_raise_in_annual_report_is_not_a_declaration():
    """AAPL 2020 10-K: a raise told as history, followed by the stock-split sentence. v2 read it as a
    $0.205 dividend paid 28 Aug 2020 (the split date), a phantom event."""
    text = ("In April 2020, the Company announced an increase to its current share repurchase program authorization from "
            "$175 billion to $225 billion and raised its quarterly dividend from $0.1925 to $0.205 per share beginning in May 2020. "
            "During 2020, the Company repurchased $72.5 billion of its common stock and paid dividends and dividend equivalents "
            "of $14.1 billion.\nOn August 28, 2020, the Company effected a four-for-one stock split to shareholders of record as "
            "of August 24, 2020.")
    assert [s for s in extract(text) if s.status != "mention"] == []


def test_dates_are_not_taken_from_a_split_sentence():
    out = extract("The Board declared a quarterly dividend of $0.50 per share. "
                  "On August 28, 2020, the Company effected a four-for-one stock split to shareholders of record as of August 24, 2020.")
    assert all(s.record_date is None and s.pay_date is None for s in out)


def test_a_raise_with_its_own_dates_is_still_declared():
    s = one("The Board raised the quarterly dividend from $1.16 to $1.30 per share, payable March 1, 2025 to shareholders "
            "of record on February 1, 2025.")
    assert (s.amount, s.status, s.pay_date) == (1.30, "declared", "2025-03-01")


def test_preferred_dividend_named_in_the_previous_sentence():
    """Boeing 10-Q: the $15.00 is per mandatory convertible preferred share; Boeing's common dividend is suspended."""
    text = ("Dividends paid on Mandatory convertible preferred stock were $ 259 and $ 86 for the nine and three months ended "
            "September 30, 2026. In August 2026, dividends of $ 87 were declared to holders of record as of October 1, 2026, "
            "representing $ 15.00 per share, and were paid in cash on October 15, 2026.")
    assert extract(text) == []
    s = one("Our preferred stock dividends were unchanged. The Board declared a quarterly dividend of $0.50 per share of "
            "common stock, payable March 1, 2025 to holders of record on February 1, 2025.")
    assert s.amount == 0.5


def test_annual_level_and_par_value_are_not_dividends():
    """AT&T 2022 ("annual dividend level of $1.11") and 3M 2024 ("par value $0.01 per share")."""
    assert extract("On February 1, 2022, we announced that our Board of Directors approved an expected annual dividend level "
                   "of $1.11 per common share, following the close of the transaction.") == []
    assert extract("3M completed the separation through the pro rata distribution of 80.1% of the issued and outstanding shares "
                   "of common stock, par value $0.01 per share, of Solventum, payable on April 1, 2024.") == []
    assert extract("AT&T Board Approves Expected Post-Close Annual Dividend of $1.11 per share.") == []
    s = one("The General Meeting approved the accounts for fiscal year 2025 and decided on the distribution of an ordinary annual "
            "dividend of € 4.12 per share.", "FR")
    assert (s.amount, s.status) == (4.12, "approved")
    s = one("The Board declared a quarterly dividend of $0.2775 per share, payable February 1, 2023 to holders of record on "
            "January 10, 2023.")
    assert s.amount == 0.2775


def test_misreads_from_the_review_queue_2_dec():
    """Open review items on 2 Dec that were extractor misreads, not judgement calls for a person."""
    s = one("On May 18, 2026, our Board of Directors approved an increase to our quarterly dividend from $0.01 per share "
            "to $0.25 per share and an additional $80.0 billion to our share repurchase authorization, without expiration.")
    assert s.amount == 0.25
    for text, market in [
        ("(6.3% retired) Treasury shares cancellation Cash dividend 0.76 0.76* 1.52 1.82 1.06 0.76 FY23 FY24 FY25", "KR"),
        ("Mid-term dividend policy (2020); and announced treasury stock buyback and cancellation plan (2024) Advanced "
         "Quarterly Dividend Payout Policy Introduced", "KR"),
        ("Key milestones included: the cancellation of the scrip dividend and start of the share buyback programme.", "UK"),
        ("The global economic conditions have required decisive action, including the suspension of the share buyback "
         "programme and rebasing of the dividend.", "UK"),
    ]:
        assert [x for x in extract(text, market) if x.status in ("cancelled", "suspended")] == [], text


def test_more_misreads_from_the_rehearsal():
    """NVDA's headline raise dated by "record revenue for the quarter ended"; boilerplate "may be suspended";
    POSCO's "Buyback & Cancellation of Treasury Shares" slide text."""
    text = ("NVIDIA announces $80.0 billion additional share repurchase authorization and increases its quarterly cash "
            "dividend from $0.01 per share to $0.25 per share\nSANTA CLARA, Calif.—May 20, 2026― NVIDIA today reported "
            "record revenue for the first quarter ended April 26, 2026, of $81.6 billion.")
    assert all(s.record_date is None and s.pay_date is None for s in extract(text))
    for text, market in [
        ("The dividend access mechanism may be suspended or terminated at any time by the Company's Directors.", "UK"),
        ("2020 ~ 2022 Mid-term Dividend Policy/ Buyback & Cancellation of Treasury Shares Performance-linked dividend policy", "KR"),
        ("Mid-term dividend policy (2020); and announced treasury stock buyback and cancellation plan (2024) Advanced Quarterly "
         "Dividend Payout Policy Introduced (Oct. 15) Progress (2023-2025) 44.7% 2020 ~ 2022 Mid-term Dividend Policy/ Buyback & "
         "Cancellation of Treasury Shares Performance-linked dividend policy/ Treasury shares buyback (KRW1 tril.) & cancellation "
         "(3%) 2023 2nd Mid-term dividend Policy Released", "KR"),
    ]:
        assert [x for x in extract(text, market) if x.status in ("cancelled", "suspended")] == [], text
    s = one("The dividend is payable on March 1, 2025 to shareholders of record on February 1, 2025, of $0.50 per share.")
    assert s.record_date == "2025-02-01"


def test_breaks_from_the_external_reconciliation():
    """Real sentences behind mismatches found against an external dividend history (2 Dec)."""
    # Alphabet: the old figure in "an increase from the previous quarterly dividend of $0.21"
    s = one("On April 27, 2026, Alphabet's Board of Directors declared a quarterly cash dividend of $0.22 per share, representing a "
            "5% increase from the previous quarterly dividend of $0.21 per share. The dividend is payable on June 15, 2026 to "
            "stockholders of record as of June 8, 2026.")
    assert (s.amount, s.record_date, s.pay_date) == (0.22, "2026-06-08", "2026-06-15")
    # Alphabet: preferred and common declared in one sentence; the common dates come from the common clause
    out = [x for x in extract(
        "In October 2026, the company's Board of Directors declared a quarterly cash dividend of $15.63 per share on each of our "
        "Series A and Series B mandatory convertible preferred stock (equivalent to approximately $0.78 per share on each of our "
        "Series A and Series B Depositary Shares) and a quarterly cash dividend of $0.22 per share on our Class A, Class B, and "
        "Class C stock. The mandatory convertible preferred stock dividend is payable on November 15, 2026 to stockholders of "
        "record as of November 1, 2026, and the common stock dividend is payable on December 14, 2026 to stockholders of record "
        "as of December 7, 2026.") if x.status != "mention"]
    assert [(x.amount, x.record_date, x.pay_date) for x in out] == [(0.22, "2026-12-07", "2026-12-14")]
    # ... while a preferred-only declaration stays out
    assert extract("The Board declared a quarterly cash dividend of $15.63 per share on each of our Series A mandatory convertible "
                   "preferred stock, payable on November 15, 2026 to stockholders of record as of November 1, 2026.") == []
    # Disney: one declaration, two instalments, each with its own dates; the $2.00 total is not a dividend
    out = extract("Our Board of Directors has declared a dividend of $2.00 per share, payable in two installments of $1.00 per "
                  "share on January 22, 2027 (record date December 16, 2026) and on July 13, 2027 (record date June 11, 2027).")
    assert [(x.amount, x.record_date, x.pay_date) for x in out] == [(1.0, "2026-12-16", "2027-01-22"), (1.0, "2027-06-11", "2027-07-13")]
    # Sanofi: an approval of a proposal is an approval; the cash dividend beside an in-kind one is not "special"
    s = one("On April 30, 2025, at the annual general meeting, shareholders approved the proposed dividend of €3.92 per share.", "FR")
    assert s.status == "approved"
    s = one("In addition to the previously proposed € 3.33 cash dividend per Sanofi share, this additional extraordinary "
            "dividend, exclusively in kind, is subject to shareholder approval.", "FR")
    assert s.kind != "special"


def test_spaced_ordinal_dates():
    """TotalEnergies 6-K: "it will be paid in cash on October 1 st , 2024"; unread, the interim had no pay date and was
    folded into the next one of the same amount."""
    assert find_dates("paid in cash on October 1 st , 2024") and find_dates("paid in cash on October 1 st , 2024")[0][1] == "2024-10-01"
    out = extract("The Board of Directors set the first interim dividend for the fiscal year 2024 at € 0.79 per share. The "
                  "ex-dividend date of this interim dividend will be September 25, 2024 and it will be paid in cash on October 1 st , 2024.", "FR")
    assert [(x.ex_date, x.pay_date) for x in out] == [("2024-09-25", "2024-10-01")]
    assert find_dates("March 31, 2025")[0][1] == "2025-03-31" and find_dates("May 1st, 2025")[0][1] == "2025-05-01"


def test_dividend_table_in_a_periodic_report():
    """META's 10-K tabulates each dividend (its declarations are press releases, not filed)."""
    text = ("Dividend\nThe following table summarizes our dividends activities (in millions, except per share amounts):\n"
            "Record Date | Payment Date | Dividend Per Share | Class A | Class B | Total |\n2025 |\n"
            "March 14, 2025 | March 26, 2025 | $ | 0.525 | $ | 1,145 | $ | 180 | $ | 1,325 |\n"
            "December 15, 2025 | December 23, 2025 | $ | 0.525 | $ | 1,148 | $ | 180 | $ | 1,328 |\n")
    out = extract(text)
    assert [(x.amount, x.record_date, x.pay_date) for x in out] == [(0.525, "2025-03-14", "2025-03-26"), (0.525, "2025-12-15", "2025-12-23")]
    # a table of two dates and an amount without that header is not read
    assert extract("Issue Date | Maturity Date | Coupon |\nMarch 14, 2025 | March 26, 2035 | $ | 4.250 |\n") == []


def test_bare_cents_take_the_issuers_currency():
    """Deutsche Bank 6-K (2025): "We will propose a dividend of 68 cents per share to the Annual General Meeting".
    Read as USD 0.68, it sat next to the real EUR 0.68 proposal as a phantom dollar dividend. BP and Shell declare in
    US cents, so for US and UK issuers a bare "cents" stays USD."""
    s = one("We will propose a dividend of 68 cents per share to the Annual General Meeting on May 22, 2025.", "DE")
    assert (s.amount, s.currency, s.status) == (0.68, "EUR", "proposed")
    assert one("The Board declared a quarterly dividend of 8.25 cents per share.", "UK").currency == "USD"
    assert one("The Board declared a quarterly dividend of 26 cents per share, payable on March 10, 2025.").currency == "USD"
    # an explicit "US cents" is USD wherever it is written
    assert find_amounts("a dividend of 31 US cents per ADS", "EUR")[0][2] == "USD"


def test_dividend_of_amount_payable_without_per_share():
    """Alphabet's earnings 8-Ks (2025-26) never say "per share", so four quarters were missed. That left a hole a year
    back from the latest dividend, and the explorer showed no projection for a company with a plain quarterly record."""
    s = one("Alphabet's Board of Directors declared a quarterly cash dividend of $0.21 payable on June 16, 2025 to "
            "stockholders of record for each of the Company's Class A, Class B, and Class C shares as of June 9, 2025.")
    assert (s.amount, s.record_date, s.pay_date) == (0.21, "2025-06-09", "2025-06-16")
    # totals stay out: no "dividend of <amount> payable" shape
    assert find_amounts("Dividend payments to stockholders were $1.2 billion, payable quarterly.") == []
    assert find_amounts("Dividends of $87 were declared on the preferred stock, payable on March 1.") == []


def test_comparison_and_history_figures_are_not_proposals():
    """Deutsche Bank (6-Ks, 2024): the old figures in a proposal sentence were read as proposals of their own and piled
    onto one undated event, which then showed EUR 0.30 'declared' for 2023 (the proposal was EUR 0.45)."""
    s = one("The bank plans to recommend 2023 dividends of € 900 million, or € 0.45 per share, up from € 0.30 per share "
            "for 2022, at its Annual General Meeting in May 2024.", "DE")
    assert (s.amount, s.status) == (0.45, "proposed")
    s = one("For the financial year 2023, the Management Board intends to propose to the Annual General Meeting a dividend "
            "of € 0.45 per share, after having paid a dividend of € 0.30 per share for 2022 and € 0.20 per share for 2021.", "DE")
    assert s.amount == 0.45
    # "suggesting" a future dividend is guidance, not a declaration, even with "payable" in it
    s = one("He further expressed that there is scope to extend the objective, suggesting a dividend of € 1 per share in "
            "respect of FY 2025, payable in 2026.", "DE")
    assert s.status == "forecast"


def test_a_proposed_annual_dividend_without_per_share():
    """Sanofi's results 6-K (Feb 2023) is the year's only proposal in its filings, and it has no "per share"."""
    s = one("• Board held on February 2, proposes annual dividend of €3.56, an increase of 6.9% Progress on Corporate "
            "Social Responsibility strategy in Q4", "FR")
    assert (s.amount, s.currency, s.status) == (3.56, "EUR", "proposed")
    assert find_amounts("The bank proposes a dividend of € 900 million at its AGM.") == []


def test_a_fiscal_year_end_is_not_a_pay_date():
    """META 10-K (2026): "Beginning in the first quarter of 2025, we increased our quarterly cash dividends from $0.50 to
    $0.525 per share" borrowed 31 Dec 2025, the year end in the next sentence, as a pay date: a phantom Q4 dividend."""
    out = [x for x in extract("Beginning in the first quarter of 2025, we increased our quarterly cash dividends from $0.50 to "
                              "$0.525 per share of Class A and Class B common stock. Total dividends and dividend equivalents paid "
                              "were $5.32 billion for the year ended December 31, 2025.") if x.status != "mention"]
    assert out == []
    s = one("The Board declared a dividend of $0.25 per share, payable on March 10, 2025 to holders of record on "
            "February 20, 2025, the quarter ended on December 31, 2024 having been a record.")
    assert (s.pay_date, s.record_date) == ("2025-03-10", "2025-02-20")
    # TotalEnergies' annual total of its quarterly interims is not a dividend of its own
    assert find_amounts("TotalEnergies proposes a dividend of €3.22/share for fiscal year 2024, a 7% increase") == []
    s = one("You are proposed to set and approve the distribution of an ordinary dividend for the year ended December 31, "
            "2025, of €3.40 per share, representing an increase of 5.6% compared to the dividend of €3.22 per share for "
            "the year 2024.", "FR")
    assert s.amount == 3.40


def test_korean_dividend_notice_quarterly():
    t = ("Resolution on Cash Dividend Payment On August 8, 2023 at the Board of Directors meeting, POSCO HOLDINGS INC. resolved "
         "to pay cash dividend of the 2 nd quarter for the fiscal year 2023 as follows: | Cash Dividend per Share (KRW) | 2,500 |\n"
         "Dividend Yield (%) | 0.6 |\nRecord Date | June 30, 2023 |\nProvisional Dividend Payment Date | August 28, 2023 |\n"
         "Total Cash Dividend Amount (KRW) | 189,690,517,500 |")
    s = one(t, "KR")
    assert (s.amount, s.currency, s.kind, s.status, s.record_date, s.pay_date) == \
        (2500.0, "KRW", "regular", "declared", "2023-06-30", "2023-08-28")


def test_korean_year_end_notice_reads_the_payment_not_the_year_totals():
    t = ("Resolution on Year-end Dividend Payment On January 31, 2024 at the Board of Directors meeting, POSCO HOLDINGS INC. "
         "resolved to pay year-end cash dividend as follows: | Year-end Cash Dividends per Share (KRW) | 2,500 |\n"
         "Dividend Ratio to Market Value (%) | 0.6 |\nRecord Date | February 29, 2024 |\nProposed Dividend Payment Date | — |\n"
         "Year-end Dividend (KRW) | 189,690,517,500 |\nTotal Annual Dividend per Share (KRW) | 10,000 |\n"
         "— Year-end Dividend per Share (KRW) | 2,500 |\n— Quarterly Dividend per Share (KRW) | 7,500 |")
    s = one(t, "KR")
    assert (s.amount, s.kind, s.record_date, s.pay_date) == (2500.0, "final", "2024-02-29", None)


def test_korean_notice_for_a_subsidiary_is_skipped():
    t = ("Resolution on Year-end Dividend Payment (Disclosure of POSCO HOLDINGS’ Subsidiary Company POSCO) On January 30, 2024 "
         "at the Board of Directors meeting, POSCO resolved to pay year-end cash dividend as follows: | Year-end Cash Dividends per "
         "Share (KRW) | 6,113 |\nDividend Ratio to Market Value (%) | — |\nRecord Date | December 31, 2023 |\n"
         "Proposed Dividend Payment Date | — |\n* Above ‘Dividend Ratio to Market Value(%)’ is not applicable as POSCO is an "
         "unlisted company")
    assert not [s for s in extract(t, "KR") if s.status != "mention"]


# ---- D-038: the fixes found by reconciling against the issuers' own dividend tables

def test_japanese_annual_dividend_table_reads_actual_rows_that_add_up():
    t = ("2. Cash Dividends | Annual cash dividends per common share | Total amount of cash dividends (annual) | Dividends "
         "payout ratio (consolidated) | End of first quarter | End of second quarter | End of third quarter | Year-end | Total |\n"
         "Yen | Yen | Yen | Yen | Yen | Million yen | % |\nFY2023 | — | 25.00 | — | 35.00 | 60.00 | 816,968 | 33.4 |\n"
         "FY2024 | — | 30.00 | — | 45.00 | 75.00 | 1,011,753 | 20.4 |\nFY2025 (forecast) | — | — | — | — | — |")
    got = sorted((s.record_date, s.kind, s.amount) for s in extract(t, "JP", "7203"))
    assert got == [("2022-09-30", "interim", 25.0), ("2023-03-31", "final", 35.0),
                   ("2023-09-30", "interim", 30.0), ("2024-03-31", "final", 45.0)]


def test_japanese_annual_table_split_year_current_year_and_a_row_that_does_not_add_up():
    t = ("2. Dividends | Annual dividends per share | | First quarter-end | Second quarter-end | Third quarter-end | Year-end | "
         "Total |\nYen | Yen | Yen | Yen | Yen |\nFiscal year ended March 31, 2025 * | - | 50.00 | - | 10.00 | - |\n"
         "Fiscal year ending March 31, 2026 | - | 12.50 | - |\nFiscal year ending March 31, 2026 (Forecast) | | | | 12.50 | - |")
    got = sorted((s.record_date, s.amount) for s in extract(t, "JP"))
    assert got == [("2024-09-30", 50.0), ("2025-03-31", 10.0), ("2025-09-30", 12.5)]
    bad = t.replace("Fiscal year ending March 31, 2026 | - | 12.50 | - |\n", "").replace("- | 50.00 | - | 10.00 | - |", "- | 50.00 | - | 10.00 | 70.00 |")
    assert not extract(bad, "JP")   # 50 + 10 is not 70: a row that does not add up is not read


def test_prior_year_figure_in_brackets_is_a_comparison():
    s = one("The AGM approved the dividend proposal of €2.35 per share for fiscal year 2024 (€2.20 per share for fiscal year 2023).", "DE")
    assert (s.amount, s.status) == (2.35, "approved")
    s = one("The AGM approved the dividend proposal of €2.50 per share for fiscal year 2025 (fiscal year 2024: €2.35 per share).", "DE")
    assert s.amount == 2.50
    assert [x.amount for x in extract("The directors have recommended a final dividend of 2.25 pence per share "
                                      "(2018: 2.14 pence per share) totalling £1,586 million.", "UK")] == [0.0225]


def test_a_component_is_not_a_payment_and_does_not_set_the_kind():
    s = one("For the year ended December 31, 2021, the Executive Board intends to propose that a dividend of €2.45 per share be "
            "paid from the profits of SAP SE, which includes an extraordinary dividend component of €0.50 per share to celebrate "
            "SAP’s 50 th anniversary in 2022.", "DE")
    assert (s.amount, s.kind) == (2.45, "unknown")


def test_year_totals_comparisons_and_earlier_dividends_are_not_payments():
    assert not [x for x in extract("Share- -Interim dividend: 40 yen per share (+10 yen YoY) holders -Full-year dividend "
                                   "(forecast) : 90 yen per share (+15 yen YoY)", "JP") if x.status != "mention"]
    assert [x.amount for x in extract("Given our strong capital position at the year end, the Board has recommended a final "
                                      "ordinary dividend of 2.25 pence per share, bringing the total ordinary dividend for "
                                      "the year to 3.37 pence per share.", "UK")] == [0.0225]
    assert not extract("The recommended total has increased by 5 per cent from 3.21 pence per share in 2018.", "UK")
    assert not extract("This is in addition to the interim ordinary dividend of 1.12 pence per share that was announced in "
                       "the 2019 half year results.", "UK")
    # a UK "full year dividend" is the final payment, not the year's total
    assert 0.06 in [x.amount for x in extract("Barclays declares a full year dividend of 6.0p per share, resulting in a total "
                                              "dividend of 9.0p per share for 2019 (up from 6.5p in 2018)", "UK")]


def test_per_share_belongs_to_the_nearest_figure():
    t = ("Foreign exchange rate Actual Average Q3-Q4 (Assumption) 1 US dollar 150.7 yen Approx. 153 yen Approx. 153 yen 1 Euro "
         "174.7 yen Approx. 175 yen Approx. 175 yen Dividend per Share (Planned) Interim Year-end Total")
    # the rates before the heading are no longer read; the one touching it is at most a mention, which never makes an event
    assert all(x.status == "mention" for x in extract(t, "JP")) and len(extract(t, "JP")) <= 1
