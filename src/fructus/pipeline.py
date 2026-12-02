"""Command line: python -m fructus.pipeline <step> [--tickers A,B] [--budget N]

Every step only ADDS to the database (see DECISIONS D-016): re-running a step that has nothing new to
do changes nothing, so any step is safe to repeat.

Steps:
  migrate     apply schema migrations not yet applied
  reference   companies.yaml -> issuers, securities, splits; FIGIs from OpenFIGI      (network)
  import-v1   one-time: carry over what v1's SQLite database holds that can't be rebuilt
  ingest      list + fetch + screen new filings, run the rule extractor              (network: SEC)
  reextract   run the CURRENT rule version over dividend filings it hasn't read     (no network)
  xbrl        per-share dividends from issuers' XBRL facts (US)                      (network: SEC)
  xbrl-derive the same, from the facts already stored (derived Q4s; no network)
  llm         second-opinion extraction with local Ollama on hard cases (--budget N filings)
  compare     recompare rule vs LLM readings, open review items for disagreements
  match       new statements -> events (permanent ids) + review decisions applied
  checks      data-quality checks (a new run each time)
  archive     store each filing's complete raw submission and verify its SHA-256
  predict     projections, walk-forward backtest, live ledger scoring, risk scorecard
  refresh     the routine update: reference, ingest, xbrl, match, checks, predict
"""

from __future__ import annotations

import argparse

STEPS = ["migrate", "reference", "import-v1", "ingest", "reextract", "xbrl", "xbrl-derive", "llm", "compare", "match", "checks", "archive",
         "predict", "refresh"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=STEPS)
    p.add_argument("--tickers", default="")
    p.add_argument("--budget", type=int, default=30, help="max filings sent to the LLM in this run")
    a = p.parse_args()
    tickers = [t.strip().upper() for t in a.tickers.split(",") if t.strip()] or None
    step = a.step
    routine = step == "refresh"

    from .db import connect, migrate
    migrate(connect())
    if step == "reference" or routine:
        from .reference import run
        run()
    if step == "import-v1":
        from .import_v1 import run
        run()
    if step == "ingest" or routine:
        from .ingest import ingest
        ingest(tickers)
    if step == "reextract":
        from .ingest import reextract
        reextract()
    if step == "xbrl" or routine:
        from .xbrl import load_xbrl
        load_xbrl(tickers)
    if step == "xbrl-derive":
        from .xbrl import load_xbrl
        load_xbrl(tickers, offline=True)
    if step == "llm":
        from .llm import run_llm
        run_llm(budget=a.budget, tickers=tickers)
    if step == "compare":
        from .llm import compare_all
        compare_all()
    if step == "match" or routine:
        from .matcher import match_all
        match_all(tickers)
    if step == "checks" or routine:
        from .checks import run_checks
        run_checks(tickers=tickers)
    if step == "archive":
        from .archive import archive_all
        archive_all()
    if step == "predict" or routine:
        from .predict import run_all
        run_all()


if __name__ == "__main__":
    main()
