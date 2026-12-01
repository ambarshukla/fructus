# fructus

Dividend histories rebuilt from SEC EDGAR filings, for US companies and for UK, German, French,
Japanese and Korean companies that file with the SEC.

Live: https://fructus.ambarshukla.dev

> Independent personal project. Built only from public sources (SEC EDGAR filings and issuers' XBRL
> data). Extraction is automated and can be wrong, so every number links back to the filing it came from.

Each dividend is tracked from announcement to payment, including amendments and cancellations, and
every change is stored with the date it became public. So you can see what was paid, and also what
was known on any past date. Filings are read by a rule-based extractor; a local LLM gives a second
reading on the hard cases, and anything uncertain goes to a human review queue. There are also
data-quality checks, simple next-dividend projections, and a backtest that scores them.

## Stack

- Python 3.12+, FastAPI, plain HTML/JS pages
- Postgres 16, schema as numbered SQL migrations, append-only (nothing is dropped and rebuilt)
- SEC EDGAR (8-K, 10-Q, 10-K, 6-K) and XBRL company facts; OpenFIGI for security identifiers
- Ollama (qwen2.5-coder) for the optional LLM pass
- pytest, ruff, Docker

## Layout

```
src/fructus/        pipeline, extractors, matcher, checks, projections, API
src/fructus/migrations/   SQL schema
config/             companies to scan, per-market rules
deploy/             production setup
docs/               DECISIONS.md, GLOSSARY.md, BUILD_LOG.md
```

## Running locally

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
cp .env.example .env    # set SEC_USER_AGENT to your contact address
docker run -d --name fructus-postgres -e POSTGRES_USER=fructus -e POSTGRES_PASSWORD=fructus_local \
  -e POSTGRES_DB=fructus -p 127.0.0.1:5436:5432 postgres:16

.venv/Scripts/python.exe -m fructus.pipeline refresh
.venv/Scripts/python.exe -m uvicorn fructus.app:app --app-dir src --port 8077
.venv/Scripts/python.exe -m pytest -q
```

The individual pipeline steps are listed in `src/fructus/pipeline.py`. Then open http://localhost:8077.
