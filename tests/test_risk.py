"""Risk lexicon: false positives found on the live site (2 Dec 2026), and the real warnings that must still count."""

from fructus.predict import sentence_signals


def test_false_alarms_from_the_live_site():
    for s in [
        "In addition, the Company could undertake other measures to ensure sufficient liquidity, such as raising additional "
        "financing; reducing or not declaring future dividends; reducing or stopping share repurchases.",                  # Disney
        "Zuckerberg generally cannot obtain liquidity in a significant majority of the non-voting Class C common stock that he "
        "will receive in the Stock Dividend without a corresponding reduction in his voting power.",                       # META
        "Additionally, $1.0 billion in payments associated with the legal settlement and $0.8 billion in dividend payments "
        "further reduced cash.",                                                                                           # 3M
        "These equivalents mirror shareholder dividends and are calculated based on the number of share units, subject to the "
        "same rules as the original award (including suspension, forfeiture, or clawback).",                              # DB
        "The amount of dividends may be reduced or limited if the capital ratios are expected to fall below regulatory "
        "requirements.",                                                                                                   # KB
        "We will not pay interest or any sum of money instead of interest on any dividend payment that may be in arrears on "
        "the Series A.",                                                                                                   # AT&T
    ]:
        assert sentence_signals(s) == [], s


def test_real_warnings_still_count():
    assert "suspend" in sentence_signals("The company will suspend its dividend until further notice.")              # Boeing 2020
    assert "cancel" in sentence_signals("In response to the request, the Board has cancelled the fourth interim dividend "
                                        "of US$0.21 per ordinary share.")                                                 # HSBC 2020
    assert "reduce" in sentence_signals("The Board has decided to reduce the quarterly dividend to $0.125 per share.")
    assert "regulator" in sentence_signals("The Board decided not to pay the final dividend following a request from the PRA.")


def test_supervisory_board_is_not_a_regulator():
    s = ("In this case, the Executive Board and the Supervisory Board will submit an amended resolution proposal on the "
         "appropriation of retained earnings to the General Meeting, which will also provide for a dividend.")
    assert "regulator" not in sentence_signals(s)
    assert "regulator" in sentence_signals("The PRA asked the bank not to pay the dividend; the supervisor's request was accepted.")


def test_a_buyback_approval_is_not_a_regulator_restriction():
    """Deutsche Bank (6-K, 2025): a supervisor approving a buyback is good news for capital returns, not a warning."""
    s = ("The bank has received supervisory authorization for further share repurchases of € 750 million so far in 2025 and "
         "plans to propose 2024 dividends of € 1.3 billion, or € 0.68 per share, at its Annual General Meeting in May 2025.")
    assert "regulator" not in sentence_signals(s)
    assert "regulator" not in sentence_signals("Net profit of € 2.6 billion after regulatory deductions for future common share dividends.")
    # a regulator asking for restraint still counts
    assert "regulator" in sentence_signals("The European Central Bank recommended that banks refrain from paying dividends until further notice.")
    assert "regulator" in sentence_signals("The ECB recommended that banks refrain from paying dividends until further notice.")


def _quarters(amounts: list[float], start_year: int = 2022) -> list[dict]:
    out = []
    for i, a in enumerate(amounts):
        y, q = start_year + i // 4, i % 4
        anchor = f"{y}-{('03-31', '06-30', '09-30', '12-31')[q]}"
        out.append({"cls": "regular", "anchor": anchor, "currency": "KRW", "status": "paid", "amount": a,
                    "split_adj_amount": a, "first_seen": anchor, "n_versions": 1, "versions": []})
    return out


def test_dropping_back_from_a_year_end_top_up_is_not_a_cut():
    from fructus.predict import adverse_events
    c = {"market": "KR"}
    # Shinhan: three quarters of 400 and a year-end of 865, then 525 a quarter (the year's total rose)
    assert adverse_events(c, _quarters([400, 400, 400, 865, 525, 525, 525, 525]), []) == []
    # HSBC from its first year in the data: the top-up comes back a year later, so 0.36 -> 0.10 was no cut
    assert adverse_events(c, _quarters([0.36, 0.10, 0.10, 0.10, 0.45, 0.10]), []) == []
    # KB: the year-end that comes back is lower (1,450 after 2,190), but still a top-up over the 500 quarters
    assert adverse_events(c, _quarters([2190, 500, 500, 500, 1450, 510, 510]), []) == []
    # a real cut is below the quarter before AND the same quarter a year before (Intel 0.365 -> 0.125)
    cut = adverse_events(c, _quarters([0.365, 0.365, 0.365, 0.365, 0.365, 0.125, 0.125]), [])
    assert len(cut) == 1 and cut[0][0] == "2023-06-30" and cut[0][1].startswith("cut:")
    # ... also in the first year, when no top-up comes back
    assert len(adverse_events(c, _quarters([0.47, 0.16, 0.16, 0.16, 0.16]), [])) == 1
