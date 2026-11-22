"""Command line: python -m fructus.pipeline <step> [--tickers A,B] [--refresh] [--budget N]

Steps:
  ingest    list + fetch + screen filings, run the rule extractor   (network)
  reparse   re-run the rule extractor over cached text               (no network)
  xbrl      pull per-share dividends from issuers' XBRL facts (US)  (network)
  llm       second-opinion extraction with local Ollama on hard cases, fill the review queue
  resolve   statements -> events + versions, derive ex-dates, split-adjust, run checks, forecasts
  archive   store every filing's complete raw submission and verify it against the recorded SHA-256
  predict   projections (next 4 dividends), walk-forward backtest, live ledger scoring, risk scorecard
            (--refresh rebuilds the text risk signals)
  all       ingest, xbrl, resolve
"""

from __future__ import annotations

import argparse


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("step", choices=["ingest", "reparse", "xbrl", "llm", "resolve", "archive", "predict", "all"])
    p.add_argument("--tickers", default="")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--budget", type=int, default=30, help="max filings sent to the LLM in this run")
    a = p.parse_args()
    tickers = [t.strip().upper() for t in a.tickers.split(",") if t.strip()] or None

    if a.step in ("ingest", "all"):
        from .ingest import ingest
        ingest(tickers, refresh=a.refresh)
    if a.step == "reparse":
        from .ingest import reparse
        reparse()
    if a.step in ("xbrl", "all"):
        from .xbrl import load_xbrl
        load_xbrl(tickers)
    if a.step == "predict":
        from .predict import run_all
        run_all(refresh_signals=a.refresh)
    if a.step == "archive":
        from .archive import archive_all
        archive_all()
    if a.step == "llm":
        from .llm import run_llm
        run_llm(budget=a.budget, tickers=tickers)
    if a.step in ("resolve", "all", "reparse"):
        from .resolve import resolve_all
        resolve_all()


if __name__ == "__main__":
    main()
