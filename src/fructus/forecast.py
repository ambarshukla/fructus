"""Point-in-time baseline forecasts for regular dividends, scored against what was actually declared.

Two deliberately simple models, so the interesting part is the evaluation, not the model:
  no_change     next dividend = the latest one known
  annual_raise  as no_change, but if the company has raised once a year, assume it raises again by
                the same percentage when the anniversary of the last raise comes round

Point-in-time rule: a forecast "made at" date T uses only events first seen on or before T.
Horizon h = how many dividends ahead of the latest known one. All amounts are split-adjusted
so a split doesn't look like a 90% cut.

Neither model can see a cut or suspension coming: that is the point of showing them next to
2020 and 2023-24. A production model adds features (payout ratio, earnings, leverage, guidance,
news) and a human analyst in the loop.
"""

from __future__ import annotations

from .db import rows
from .settings import companies


def _periods_per_year(evs: list[dict]) -> int:
    if len(evs) < 3:
        return 4
    years = {}
    for e in evs:
        y = (e["pay_date"] or e["record_date"] or e["first_seen"])[:4]
        years[y] = years.get(y, 0) + 1
    full = sorted(years.values())[len(years) // 2]
    return max(1, min(12, full))


def run_forecasts(con) -> None:
    con.execute("DELETE FROM forecasts")
    out = []
    for c in companies():
        evs = rows(con, """SELECT * FROM events WHERE ticker=? AND kind IN ('regular','interim','final')
                           AND status IN ('paid','declared') AND split_adj_amount IS NOT NULL
                           ORDER BY COALESCE(pay_date, record_date, first_seen)""", (c["ticker"],))
        if c["market"] != "US":
            # interims and finals differ in size outside the US; compare like with like
            continue
        if len(evs) < 3:
            continue
        p = _periods_per_year(evs)
        for k in range(1, len(evs)):
            target = evs[k]
            for h in range(1, 5):
                j = k - h
                if j < 0:
                    break
                known = [e for e in evs[: j + 1] if e["first_seen"] <= evs[j]["first_seen"]]
                last = known[-1]["split_adj_amount"]
                made_at = evs[j]["first_seen"]
                actual = target["split_adj_amount"]
                preds = {"no_change": last}
                raises = [i for i in range(1, len(known)) if known[i]["split_adj_amount"] > known[i - 1]["split_adj_amount"] * 1.001]
                pred = last
                if raises:
                    r = raises[-1]
                    g = known[r]["split_adj_amount"] / known[r - 1]["split_adj_amount"] - 1
                    if k >= r + p and g < 0.5:
                        pred = last * (1 + g)
                preds["annual_raise"] = pred
                for model, v in preds.items():
                    err = abs(v - actual) / actual if actual else None
                    out.append((target["id"], c["ticker"], model, made_at, h, round(v, 6), actual,
                                round(err, 6) if err is not None else None))
    con.executemany("INSERT INTO forecasts VALUES (?,?,?,?,?,?,?,?)", out)
    con.commit()
