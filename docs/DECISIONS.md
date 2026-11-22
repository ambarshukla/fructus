# Decisions

## D-001 Primary filings only, via SEC EDGAR
Dividend data from aggregators (Yahoo, Nasdaq) is convenient but secondary, split-adjusted after the
fact, and has unclear redistribution terms. EDGAR is primary, free, and has a documented access
policy. Foreign private issuers furnish home-market announcements on 6-K, so one source covers six
markets. Cost: no exchange-published ex-dates, so they are often derived (D-005).

## D-002 Event + versions, two clocks
A dividend is an **event** (company, kind, pay or record date). Every filing statement about it is a
**version**, stamped with its filing date. Business time (ex / record / pay) and knowledge time (filing
date) are separate columns, never overwritten. This allows point-in-time replay ("as known on") and
honest backtests. Updating one row in place would lose the cancellation story completely.

## D-003 Rules first, LLM second, human last
A 7B local model takes 30-60 s per filing and mislabels things (in testing it called a US quarterly
dividend "interim"). The deterministic extractor reads everything in seconds and is reproducible.
The LLM is used only where rules are weak, must quote its source (checked verbatim against the
filing), and can't change an event without a reviewer's decision. The comparison between the two
extractors is itself a quality signal.

## D-004 SQLite, not DuckDB
The API reads while the pipeline writes. DuckDB holds a single-writer lock on the file across
processes, and SQLite in WAL mode doesn't. The data is small (thousands of rows).

## D-005 Derived ex-dates are labelled, never presented as fact
When a filing gives no ex-date, it is derived from the record date using the market's
settlement-cycle rule for that date (e.g. US T+2 → ex = record - 1 business day until 27 May 2024,
T+1 → ex = record from 28 May 2024). Weekdays only, no holiday calendar. The UI shows derived dates
in italics, and the `ex_date_rule` check compares stated ex-dates with the rule.

## D-006 Statements with no date and no status verb never create events
Earnings releases cite last year's dividend for comparison. Treating every per-share amount as a
declaration would fill the timeline with ghosts. Such statements are kept as `mention` for audit and
ignored by the resolver. Dated statements whose dates fall more than 120 days before the filing are
treated as historical, not news.

## D-007 Cancellations attach to one event
An undated "the dividend was cancelled" applies to the most recent unpaid event announced before
the filing, or is merged with a cancellation already recorded in the past 120 days. The first version
applied it to every open event and wrongly cancelled a dividend that had already been paid.

## D-008 Per-ADS amounts and preference dividends are excluded
"$0.50 per ADS" restates the ordinary dividend at the ADS ratio, and preference-share dividends are a
different instrument. Both were creating duplicate or wrong events. Only per-share amounts on ordinary
or common shares are extracted.

## D-009 US issuers: 10-Q / 10-K as a second source
Some issuers (Meta, GE) put later declarations only in periodic reports. Scanning them fills gaps,
but the knowledge time recorded is the report's filing date, which is later than the real
announcement. That is honest for "what could this pipeline have known", but it is not the
announcement date.

## D-010 Baselines, not a model
Two naive forecasts (no change; annual raise of the same %) on split-adjusted amounts. The point is
the point-in-time evaluation harness. A real model needs features this project doesn't have
(earnings, payout ratio, guidance, news), and needs human analysts for exactly the events these
baselines miss: 2020 cancellations, cuts, suspensions.

## D-012 Short write transactions
The pipeline steps run concurrently (ingest is network-bound, the LLM is CPU-bound, the API reads
throughout). Two early runs died with "database is locked": a reparse held one transaction for
minutes, and ingest ran the extractor on large annual reports inside its transaction. The rule now:
do the slow work (fetch, extract, model call) first, then open a write, commit per filing.

## D-013 Show the source, safely
Every version links to `/filing/{accession}`, which shows (1) the passage of extracted text around the
quote, highlighted; (2) the full extracted text, exactly what the extractors read; (3) the primary
document as filed, fetched from SEC on first view and cached. Filings are third-party HTML, so the
original is served with `Content-Security-Policy: default-src 'none'` (no scripts, no outbound
requests except SEC images) inside an `<iframe sandbox="">`. A `<base>` tag points relative image links
at SEC. The SHA-256 of the raw submission is shown, so the text can be tied to the exact bytes fetched.

## D-014 A dividend can't be cancelled after it is paid
New cancellations attach only to events whose pay date is on or after the filing date (3 days'
grace). Found when Hang Seng Bank's privatisation ("Scheme Shares ... will be cancelled") cancelled an
HSBC dividend paid two weeks earlier. Later repeats of a real cancellation still merge (D-007).

## D-015 Full raw archive, verified
Earlier versions kept only the extracted text and the SHA-256 of the raw submission, so the hash
proved what was read but couldn't be re-checked. Now the complete submission (every document,
images uuencoded inside it) is stored gzipped, byte for byte, as `<accession>.submission.txt.gz`.
`pipeline archive` backfills older filings by re-downloading and comparing hashes: `raw_verified = 1`
only when the bytes equal what the extractors originally read, and a mismatch is flagged, never replaced.
Every document and image is served from the archive, so the "as filed" view works offline. Each
statement records the code that produced it (`rules@<git commit>`, `-dirty` if uncommitted changes
were present; `llm@<model>`; `xbrl@companyfacts`). Cost: a few GB of disk for ~2,600 filings, which
is acceptable for lineage.

Known gap: event IDs are rebuilt on every resolve, so "event #N" is not a stable identifier. A
stable natural key (company + kind + pay/record date) is the next lineage step.

## D-016 Predictions: explainable projections, a fixed choice rule, honest point-in-time scoring
- **What is projected:** the next 4 regular dividends per company: date (pay, or record where no
  pay date is published) with a window, and amount with a range. Specials are not projected.
- **Models side by side:** no change, same slot last cycle (grown at the recent yoy rate), annual
  raise, payout ratio x trailing EPS (US, issuer XBRL), and the company's own proposal/forecast when
  one is public. A **fixed rule** picks one per company (guidance > variable → no change > US
  quarterly → annual raise > same slot). The scoreboard measures that policy, not hindsight. It shows
  when another model would have done better, as a candidate change.
- **Point-in-time everywhere:** a forecast made at T sees only versions, XBRL facts (by filed date) and
  text public at T. Amount ranges come from the 80th-percentile error of forecasts already resolved
  at T (default 10% with fewer than 5). Date windows come from how far same-slot dates have moved
  year to year.
- **Coverage rule:** no projection unless the dividend one year before the latest known one is in the
  history. Without a full recent cycle the cadence can't be read from the data, so it's skipped
  rather than guessed. This trades coverage for honesty.
- **Ledger:** live projections are stored with their date and code version, and are never deleted.
  Each `pipeline predict` run scores any whose dividend has since become public, and logs a summary
  row (`eval_runs`), so the effect of code changes is visible over time.
- **Risk:** a points scorecard (payout > 100%, negative or falling EPS, recent cut, dividend wording in
  filings: suspend / cancel / reduce / review / preserve capital / regulator; "raise" scores -1). Not a
  classifier: about 30 adverse events across 27 companies is far too few to train or validate one.

## D-011 Pinned dependency versions
The development machine's application-control policy only allows certain compiled wheels
(pydantic-core in particular) to load. Versions are pinned to ones known to work.
