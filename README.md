# fructus

**Dividend lifecycles rebuilt from primary regulatory filings, across six markets.**

> Independent personal project. Built only from public sources (SEC EDGAR filings and issuers' XBRL
> financial data). No proprietary or licensed data. Extraction is automated and can be wrong: every
> number links back to the filing it came from. Forecasts are naive baselines for illustration.

A dividend isn't one number. It's announced, sometimes amended, goes ex, is paid, and now and then
it's cancelled after it was declared. Each step becomes public on a different date. fructus
reads the filings companies send to the US SEC, extracts every dividend statement, and keeps the
full history of each dividend event. That way you can ask "what did the market know on 1 April 2020?"
as well as "what was paid?".

## What it shows

- **Lifecycle chart per company.** Each dividend is drawn from the day it was announced to the day
  it was paid, with ex-dates (stated, or derived from the market's rule), specials, cancellations and
  suspensions.
- **"As known on" replay.** A slider rebuilds every event using only the filings public on a chosen
  date. Two clocks: business time (ex / record / pay) and knowledge time (filing date).
- **Version history.** Every filing that touched an event, with the exact sentence quoted.
- **Source viewer and lineage.** One click from any number to the filing: the sentence highlighted in
  context, the full text the extractors read, and every original document and image, served from a
  local byte-for-byte archive of the submission. A lineage panel traces SEC URL → raw archive (SHA-256,
  re-verifiable on demand, downloadable) → extracted text → statements (with the code version that
  produced them) → dividend events.
- **Calendars.** A year × month payment calendar per company, and a cross-company month view of
  announcements, ex, record and pay dates.
- **Six markets, one source.** Foreign private issuers furnish their home-market announcements on
  Form 6-K, so UK, German, French, Japanese and Korean dividend processes can all be read from
  EDGAR. A markets page compares who decides, when the amount becomes final, and how the
  ex-date is set.
- **Data-quality checks.** Date order, ex-date vs market rule, unexplained jumps (split-aware),
  coverage gaps, single-source events, and reconciliation against the issuer's own XBRL facts.
- **AI where it earns its place.** A deterministic rule extractor reads every filing. A local LLM
  (Ollama) gives a second opinion on the hard cases: non-US formats, cancellations, forecasts,
  several amounts in one sentence. The LLM must quote its source sentence, which is checked against
  the filing. Disagreements go to a **human review queue**, and nothing the LLM says reaches an event
  unless a reviewer accepts it. The same queue takes the matcher's doubtful cases: a statement that
  could be one of several dividends, a revised amount, or a disagreement with a dividend already paid.
- **Projected dividends, with reasons.** The next four dividends per company: date window and amount
  range, from several models (no change, same slot last cycle, annual raise, payout ratio x EPS, the
  company's own proposal). Each projection lists why, with links to the filings it rests on.
- **A forecast ledger that scores itself.** A point-in-time walk-forward backtest, plus live
  projections stored and scored when the real declaration arrives. A scoreboard shows accuracy by
  market, model and horizon, range calibration, an auto-generated self-assessment, and a run history
  stamped with the code version.
- **Cut / suspension risk scorecard.** Transparent points (payout ratio, EPS trend, dividend wording
  in filings) with quotes, backtested against real cuts, cancellations and suspensions. Not a trained
  classifier: there are too few such events here.

## Companies

| Market | Companies | Why |
|---|---|---|
| US (8-K, 10-Q, 10-K) | COST, AAPL, NVDA, META, GOOGL, DIS, BA, GE, INTC, T, MMM, DVN, WBA | specials, initiations, suspensions, cuts, splits, fixed + variable |
| UK (6-K) | HSBC, BCS, LYG, BP, SHEL | 2020 cancellations at the regulator's request, cuts, quarterly interims |
| Germany (6-K) | SAP, DB | AGM-approved annual dividend, resumption |
| France (6-K) | TTE, SNY | quarterly interims plus final, annual AGM dividend |
| Japan (6-K) | TM, SONY | company dividend forecasts and revisions, split |
| South Korea (6-K) | KB, SHG, PKX | quarterly dividends, 2023 record-date reform |

## Architecture

```
SEC EDGAR ──► ingest ──► raw archive (byte-for-byte, SHA-256) ──► rule extractor ──┐
OpenFIGI ──► reference: issuers (CIK), securities (FIGI), splits                    ├──► statements (written once)
XBRL facts ──► per-quarter statements ──────────────────────────────────────────────┤        │
local LLM (hard cases) ──► second reading, grounded ──► extraction review ──────────┘        ▼
                                                              matcher: link to an event (permanent id),
                                                              create one, or send to a person
                                                                         │
                                                  events + versions ◄────┘──► match review (human decides)
                                                         │
                                       checks · projections · risk (each run appended) ──► FastAPI ──► pages
```

**Nothing is deleted and rebuilt.** The database is treated as a live production system: new
information is added, or linked to the dividend it describes. An event keeps the id it was given
when first seen; every filing that touches it is a version stamped with when it became public. A
statement the matcher is not confident about goes to a person, with the candidate events beside it.
See `docs/DECISIONS.md` D-017 to D-022.

- `src/fructus/sec.py`: polite EDGAR client (identifies itself, stays under 10 requests/s, caches everything)
- `src/fructus/reference.py`: issuers keyed on CIK, securities on FIGI (OpenFIGI), splits
- `src/fructus/ingest.py`: new filings only; each extractor version's reading stored once
- `src/fructus/rules.py`: sentence-level extractor: amounts in five currencies, date roles by keyword, kind and status
- `src/fructus/llm.py`: Ollama second opinion, grounding check, rule/LLM comparison
- `src/fructus/matcher.py`: incremental matching, the confidence rules, the closed-event rule, review decisions
- `src/fructus/checks.py`, `xbrl.py`, `predict.py`: quality checks, XBRL facts, projections + backtest + risk
- `src/fructus/app.py`: FastAPI JSON API (OpenAPI docs at `/docs`) and plain HTML/JS pages
- `src/fructus/migrations/`: the schema, as numbered SQL migrations applied once
- `config/companies.yaml`, `config/markets.yaml`: what to scan, and each market's processing rules
- `deploy/`: how it runs in production (one Postgres database, the pipeline writing through a tunnel)

## Running locally

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
cp .env.example .env              # put your contact address in SEC_USER_AGENT
docker run -d --name fructus-postgres -e POSTGRES_USER=fructus -e POSTGRES_PASSWORD=fructus_local \
  -e POSTGRES_DB=fructus -p 127.0.0.1:5436:5432 -v fructus_pgdata:/var/lib/postgresql/data postgres:16

# pipeline (each step only adds; any step is safe to repeat)
P=".venv/Scripts/python.exe -m fructus.pipeline"
$P reference     # companies.yaml -> issuers, securities (OpenFIGI), splits
$P ingest        # new filings + rule extraction (network, ~15 min first time)
$P xbrl          # issuers' XBRL per-share dividends (US)
$P llm --budget 20 && $P compare   # optional: needs Ollama running
$P match         # statements -> events; prints what was linked, created, sent to review
$P checks
$P predict       # projections, backtest, live ledger, risk scorecard

# app
.venv/Scripts/python.exe -m uvicorn fructus.app:app --app-dir src --port 8077

# tests (need the Postgres above; they use a separate database, fructus_test)
.venv/Scripts/python.exe -m pytest -q
```

Then open http://localhost:8077.

## Known limits

- Rule extraction misses declarations phrased unusually or laid out in tables. The coverage-gap check
  surfaces the misses rather than hiding them.
- Derived ex-dates count weekdays only and ignore exchange holidays (they're labelled "derived").
- Market rules in `config/markets.yaml` are marked `unverified` until checked against the cited source.
- Some issuers stop putting declarations in 8-Ks after the first one. Periodic reports fill some of
  the gap, but with a later knowledge time than the real announcement.

See `docs/DECISIONS.md` for the reasoning behind the design, and `docs/GLOSSARY.md` for terms.
