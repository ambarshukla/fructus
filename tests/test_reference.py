"""OpenFIGI mapping: which line is picked, how rate limits are honoured, and the retry for unlisted
equities. OpenFIGI itself is replaced by a fake that records the jobs it was sent."""

from __future__ import annotations

from fructus.reference import _wait_seconds, map_figis, pick


def _m(figi, exch, composite=None, share_class="BBG001SHARE", sector="Equity"):
    return {"figi": figi, "exchCode": exch, "compositeFIGI": composite or figi, "shareClassFIGI": share_class,
            "marketSector": sector, "securityType": "Common Stock", "name": "TEST"}


def test_pick_prefers_the_line_on_the_requested_exchange():
    matches = [_m("BBG0VENUE01", "LI", composite="BBG0LNCOMP1"), _m("BBG0LONDON1", "LN", composite="BBG0LNCOMP1")]
    m, status = pick(matches, "LN")
    assert (m["figi"], status) == ("BBG0LONDON1", "mapped")


def test_pick_two_different_instruments_is_ambiguous_and_no_equity_is_not_found():
    assert pick([_m("BBG0A", "US"), _m("BBG0B", "US")], "US")[1] == "ambiguous"
    assert pick([_m("BBG0BOND", "US", sector="Corp")], "US") == (None, "not_found")


def test_wait_honours_retry_after_then_window_reset_then_nothing():
    assert _wait_seconds(429, {"retry-after": "7"}, 0) == 8
    assert _wait_seconds(429, {}, 1) == 31                       # header missing: growing fallback
    assert _wait_seconds(200, {"ratelimit-remaining": "0", "ratelimit-reset": "30"}, 0) == 31
    assert _wait_seconds(200, {"ratelimit-remaining": "12"}, 0) == 0


def test_not_found_is_asked_again_including_unlisted_equities(con, world):
    """A delisted US line (WBA-like) is only found with includeUnlistedEquities; a home-market line
    is found on the first pass and keeps its own exchange code."""
    world.issuer("GONE")
    adr = world.issuer("ADRX", market="UK")
    con.execute("INSERT INTO securities (issuer_id, ticker, exch_code, is_primary) VALUES (%s, 'ORDX', 'LN', false)", (adr["issuer_id"],))
    con.commit()
    sent = []

    def fake_post(jobs):
        sent.append(jobs)
        out = []
        for j in jobs:
            if j["idValue"] == "GONE":
                out.append({"data": [_m("BBG0GONE001", "US")]} if j.get("includeUnlistedEquities") else {"warning": "No identifier found."})
            elif j["idValue"] == "ORDX":
                out.append({"data": [_m("BBG0ORDX001", "LN", composite="BBG0ORDXCMP")]})
            else:
                out.append({"data": [_m("BBG0ADRX001", "US", share_class="BBG001ADRSC")]})
        return out

    tally = map_figis(con, log=lambda *a: None, post=fake_post, pause=0)
    assert tally == {"mapped": 3, "not_found": 0, "ambiguous": 0}
    assert len(sent) == 2 and [j["idValue"] for j in sent[1]] == ["GONE"] and sent[1][0]["includeUnlistedEquities"] is True
    got = {r["ticker"]: r for r in con.execute("SELECT ticker, exch_code, figi, composite_figi, figi_status FROM securities").fetchall()}
    assert got["GONE"]["figi"] == "BBG0GONE001" and got["ORDX"]["composite_figi"] == "BBG0ORDXCMP"
    # a second run asks for nothing: everything is mapped and stays mapped
    assert map_figis(con, log=lambda *a: None, post=fake_post, pause=0) == {"mapped": 0, "not_found": 0, "ambiguous": 0}
