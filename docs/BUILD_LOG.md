# Build log

## 2026-11-21: first build (one session)

- EDGAR access checked: `data.sec.gov` and `/Archives` answer a generic client name, and
  `www.sec.gov/files` needs a contact. The client reads `SEC_USER_AGENT` from `.env`.
- All 27 CIKs checked against EDGAR company names before use.
- 6-K volume measured: HSBC furnishes ~300 a year, mostly buyback notices. UK filers title their 6-Ks,
  so a title skip-list removes the noise. Japanese, Korean, German and French filers use generic
  titles, so those are full-text screened inside narrow windows.
- Ollama benchmark on one press release: qwen2.5-coder 7b took 52 s and mislabelled a US
  quarterly dividend as "interim". The 3b model took 27 s. Decision D-003 (rules first).
- First resolve on US data: COST and NVDA timelines correct, including the NVDA 2024 10-for-1
  split showing as $0.04 → $0.01. META had one event only: later declarations are absent from its
  8-Ks. Added 10-Q / 10-K scanning (D-009) and a coverage-gap check.
- HSBC 2020 cancellation found in the filings ("in response to a request from the Bank of England
  through the UK's Prudential Regulation Authority..."). Four extractor bugs fixed from that data:
  ADR-fee "cancellation" false positive, a cancellation applied to all open events (D-007),
  preference/ADS amounts (D-008), undated cancellation not linked.
- Point-in-time replay bugs found by testing HSBC on 1 Feb / 1 Mar / 1 May 2020: an undated
  declaration attached to the wrong event (now must match on amount), and later filings citing a
  cancelled dividend revived it (cancellation is now sticky).
- Plain-text 6-Ks are hard-wrapped at ~70 characters, splitting "cancelled" from "$0.21". Added
  line unwrapping, after which the 1 April 2020 HSBC statement extracts correctly on its own filing date.
- XBRL reconciliation caught a parser error on Costco: "...from 57 to 65 cents per share, or $2.60
  per share on an annualized basis" had produced a $2.60 dividend. Annualised amounts are now skipped;
  recon is special-aware (Costco's tag excludes specials).
- First LLM review item (Shell, Mar 2020): the LLM correctly called "The Board expects that the first
  quarter 2020 interim dividend will be $0.47" a forecast, and correctly ignored "cancelling the Scrip
  Dividend Programme". The rules were right that "on the register at" is a record date (the LLM said ex-date).
  Both lessons went into the rules, with tests. The LLM also hung on one document: output is now capped.
- Japan: Toyota's resolution table parsed. The FY2026 year-end (¥50, record date 31 Mar 2026) is still
  "scheduled to be resolved" on 13 May 2026. Korea: KB's 6-Ks describe the record-date reform in two
  steps (annual first, quarterly after the 21 Jan 2025 law change), which corrected markets.yaml.
- KB pairs dividends with "cancellation of treasury shares": share cancellations are now excluded.
- Payment calendar (year x month per company) and a cross-company month calendar. The calendar
  immediately showed a false "cancelled" on HSBC's Sep 2025 dividend: Hang Seng Bank's privatisation
  text. Fixed in the rules and by D-014. Years outside the scan windows are now labelled "not scanned".
- Source viewer (D-013): highlighted passage, full extracted text, original document in a sandbox.

## 2026-11-22
- Explorer is now the home page: companies searchable and grouped by country on the left; the selected
  company's dividend history on the right (mini chart, newest first by year, announced → ex → record →
  paid, a source link on every dividend, every filing that touched it on expand). URL keeps the selection.
- The mini chart breaks its line over gaps longer than ~13 months: a flat line through unscanned years
  would claim the dividend was unchanged.
- Resolver: a dated statement older than 120 days at filing can now confirm an existing event (not
  create one). Toyota's FY2025 ¥50 was stuck at "proposed" because its confirmation came a year later.
- Raw archive backfill: 2,643 filings verified against their first-read SHA-256, 0 mismatched; 7.2 GB
  raw stored as 1.9 GB gzipped.
- Predictions (D-016). The first backtest said timing was 55 days off (median). Debugging found:
  1. **An extraction regression of mine:** the "skip annualised amounts" rule also dropped the real
     dividend in "from $1.16 to $1.30 per share, $5.20 on an annualized basis", so Costco lost every
     raise announcement worded that way. Fixed with tests, plus "from X to Y" no longer extracts X.
  2. Positional "same slot last year" broke on any missing event: now matched by date.
  3. Near-duplicate events made HSBC look monthly: merged within 20 days.
  4. Projector and scorer counted "k ahead" from different starting points (cancelled dividends).
  5. Cadence guessed from gappy history: coverage rule added.
  Result: US timing 3 days median error, 78% inside the window; US amounts 0.19% median error.
  Non-US is honestly worse: Korea (annual totals read as quarterly), France (AGM finals missing
  from the extracted history), UK (6 forecasts only). The payout-ratio model is poor everywhere
  (12-16%) and is never chosen.

## 2026-12-01: schema v2, append-only, Postgres, hosted

- Moved from SQLite to Postgres 16 (D-021) and stopped deleting anything (D-017). The schema is one
  migration, `001_schema_v2.sql`: issuers keyed on CIK, securities with FIGIs (26 of 27 mapped; WBA,
  taken private in 2025, is `not_found`), statements keyed by source + extractor version, events with
  permanent ids, versions, a match log, a review queue with decisions appended, and derived tables
  stamped with their run.
- Replaced `resolve.py` (rebuild everything) with `matcher.py` (link new statements only, D-018) and
  the closed-event rule (D-019). Dropped `forecast.py` and the `forecasts` table: `projections` covers it.
- Rebuilt from the raw archive, not migrated: the current rules re-read 1,448 dividend filings and
  produced exactly v1's 1,432 statements. The v1 file contributed only what can't be rebuilt (filing
  register, 23 LLM readings, XBRL facts, the 22 Nov live forecasts).
- First replay sent 92 statements to review. Reading them showed two rules too eager: a repeated
  cancellation of an already-cancelled dividend was flagged as a conflict (34 items, HSBC and
  Barclays 2020), and undated pending dividends attracted unrelated declarations (a TTE €3.40 annual
  proposal against a €0.90 interim). Fixed; 29 remain, and they are the right ones to ask a person
  about (D-018). v1 had silently applied 16 of them as dividend cancellations: they were share
  cancellations.
- Results unchanged where they should be: 311 events (v1 309); backtest 439 scored, median amount
  error 0.89%, timing median 4 days; check counts within a few of v1. Risk precision rose from 36% to
  40% because the false cancellations no longer count as adverse events.
- Small fixes on the way: the LLM grounding check now compares the whole quote (it compared the
  first 120 characters); EPS and dividend XBRL facts are filtered to the `USD/shares` unit; XBRL
  statements no longer need placeholder `filings` rows; `statements.confidence` and
  `events.last_changed` (never read) are gone.
- 34 tests (rules, matcher, storage, API) against a real Postgres. Production setup rehearsed end to
  end on a throwaway Postgres 16: roles, restore, grants, the pipeline as `fructus_pipeline`, the
  web container taking a review decision as `fructus_web`, and both roles refused DELETE and TRUNCATE.

## 2026-12-01 (later): live, then the first re-read

- Live at the project's hostname: the web container (≈130 MB) on the host, the database inside the
  host's existing Postgres, the pipeline writing from the laptop through an SSH tunnel.
- First production refresh: 159 new filings (149 older 10-Q/10-Ks that v1 only knew from XBRL, now
  read, plus 10 filed since 22 Nov); 49 confirmations, 2 new events. One was real (GE's $0.28 of
  April 2024, found only in a 10-Q). The other was a preferred-stock redemption price ($1,000).
- Append-only meant it could not just be deleted, which exposed the missing half of re-extraction:
  what happens to an event when a new rule version stops producing its reading (D-023). Built that,
  fixed the rules, and rehearsed on a copy of production before running it there.
- Added a read-only `fructus_reader` role for browsing the production data from the laptop.
- Explorer: country headings stand out (shaded, pinned while scrolling), a Ticker / Company / Dividends
  header names the count column, and a legend explains the ✕.
- Re-reads made atomic per company (D-023): seen live as the explorer stuck on "Loading AAPL…" mid-run.

## 2026-12-01 (evening): explorer chart with forecasts (D-024)

- The chart under "Next dividends" now shows forecasts in their own colour, with amount and date ranges,
  a "today" line and a past/future window picker (default 5 years back, 1 ahead); amounts split-adjusted.
- Past dividends: a compact table (latest 8, "show all") instead of a card per dividend grouped by year.
- Projections dated before the day they were made are no longer shown as next dividends (BP, Shell,
  Intel, and one Devon row); the page says why instead.

## 2026-12-02: explorer first screen reordered (D-025)

- Chart first, then the cut / suspension risk, then the forecast details.
- An identifiers tile (ticker, name, FIGI, share-class FIGI, CIK) beside the latest dividend; the
  dividend count moved to the past-dividends heading; "cancelled" shows only when there is one.
- "Checks to look at" now jumps to a list of the flagged checks with their sources. Counting them
  showed XBRL reconciliations counted twice (e.g. AAPL 4 → 3); fixed.
- Fix: the share-class FIGI linked to openfigi.com/id/<figi>, which is 404 for share-class FIGIs (OpenFIGI
  has pages for listing-level FIGIs only). Now plain text; all 26 listing-FIGI links checked: 200.
- Home-market listings and FIGI levels (D-026): the 14 ADR issuers' ordinary shares mapped on OpenFIGI
  (14/14 unique); WBA mapped with `includeUnlistedEquities` (27/27 now); rate limits from the response
  headers; the identifiers tile shows one column per listing with listing, composite and share-class FIGIs.

## 2026-12-02: data-quality bugs in extraction and XBRL matching (D-027)

- Phantom and misread dividends removed at the extractor: AAPL 28 Aug 2020 (a past raise dated by the
  split sentence), Boeing's preferred-stock $15.00 shown as a common dividend, AT&T's $1.11 annual level,
  3M's $0.01 par value.
- XBRL-only quarters no longer chain together; zero facts link nowhere; earlier wrong links repaired in
  place, append-only. Rehearsed on a copy of production (reextract match compare checks predict): 10 events
  withdrawn (the AAPL phantom, Boeing's 8 preferred rows, 3M's par value), 43 XBRL readings moved, flagged
  checks GE 38 → 10, T 24 → 3, MMM 16 → 1, META 10 → 2, BA 8 → 0, AAPL 3 → 0; open review items 22 → 17;
  chosen-model median error 0.89% → 0.81%; risk precision 36% → 38%, recall 47% → 52% (two Shell "suspensions"
  that were boilerplate no longer count as adverse events).
- Risk lexicon skips employee-award sentences (GE's false "elevated"). Devon's one-off raise is no longer
  repeated by the annual-raise model.
- Review queue: four misreads removed (NVDA's old $0.01 in "from $0.01 per share to $0.25", POSCO's treasury-share
  cancellation, Shell's scrip-dividend cancellation, buyback suspension and "may be suspended" boilerplate), and
  NVDA's "record revenue" no longer read as a record date; what is left are judgement calls.
- A company whose last dividend is old, with nothing after it, now says just that: the last dividend found and
  "none since" (overview), and "no dividend found after it in the filings scanned (through <date>)" (explorer).
- Pages: "payable" for a future pay date on the overview cards, "N open checks" (singular when 1),
  a suspended issuer with no regular dividend says so; forecasts page: no double full stop and the US
  first; markets page: the Korea note wraps instead of being cut off; an unknown filing says "filing not
  found"; review items no longer print "6-K FORM 6-K"; a company with only forecasts says so on the
  explorer's latest-dividend tile instead of "—".
- After the deploy: a company the latest prediction run no longer projects (Boeing, once its preferred-stock rows
  were withdrawn) showed the previous day's projections as "next dividends". Projections now count as current
  only when they come from the latest projection day; a company with no dividend at all says so.

## 2026-12-02 (late): basics audit of every company (D-028)

- A read-only audit of all 27 companies (per-year counts vs cadence and XBRL quarters, dated share, duplicates,
  staleness, risk quotes). Findings: press-release-only issuers have XBRL amounts but no dates (GE, AT&T, 3M,
  Walgreens); XBRL comparatives sat a year late; AT&T's risk "high" came from Series A preferred boilerplate;
  scan windows closed in 2020-21 were shown as "none since".
- Fixes: `v_events.quarter_end` (migration 005) orders and labels XBRL quarter totals; preferred/debt sentences out
  of the risk lexicon; scope stated where a scan window closed; non-US "unknown"-type dividends count as latest.
  Rehearsed on the production copy: AT&T now 4 dividends a year = 4 XBRL quarters (2022-25), no duplicates, risk
  low; risk backtest false positives 79 -> 73.

## 2026-12-02 (night): breaks from an external reconciliation (D-029)

- A private one-off comparison with an external dividend history, every mismatch classified by root cause.
- Fixed (ours): Alphabet's previous-dividend figure and its preferred+common sentences (a D-027 regression), Disney's
  two-instalment declarations, "October 1 st , 2024" dates (TotalEnergies, Shinhan), approvals filed after payment
  (Sanofi), a cash dividend typed special beside an in-kind one, META's 10-Q/10-K dividend tables, derived Q4 from
  annual XBRL (`xbrl-derive`), and duplicates merged append-only (`merge_duplicates`).
- Not ours (missing source): press-release issuers' dates, Intel 2022, Boeing 2019, Devon's fixed/variable split,
  German AGM results.
- Production sequence for this change: `reextract xbrl-derive match compare checks predict`.

## 2026-12-02 (night): what a visitor would read as a bug (D-030)

- Walked all 27 company pages through the API: 15 flagged (empty charts with rows, pages with no dividend, false
  "elevated" risk on 5 companies, unexplained "no projection").
- Risk lexicon: hypotheticals, cash-flow narrative, stock dividends, employee awards, "Supervisory Board" out; tests
  for both directions (tests/test_risk.py).
- Chart: undated XBRL quarter totals plotted at quarter end (hollow square); one-episode companies framed on their
  own data; empty charts say why. "What we read for this company" panel with hand-written coverage notes.

## 2026-12-02 (late): euro cents, Alphabet's missing quarters, phone width (D-031)

- Extractor: bare "cents" takes the issuer's currency (DE/FR: EUR); "dividend of $X payable on" is per share.
  Deutsche Bank loses 3 phantom dollar rows; Alphabet gains 4 dated 2025-26 quarters and a projection.
- Matcher: a dated declaration dates an XBRL-only event only inside that event's quarter (test reproduces the
  Alphabet case and fails without the rule).
- Risk lexicon: buyback approvals and "regulatory deductions" are not regulator warnings.
- Pages: coverage card counts the table's rows by status; "Start here" card points at Sanofi (SAP has no
  dated regular dividend yet); explorer fits a phone (single column no longer widened by the identifiers table,
  shorter company list, nav wraps).
- Five rehearsals on copies of production; the shipped version's result is identical to the second, and a second
  `match` changes nothing. A broader XBRL repair was tried and backed out (see D-031).
- Production sequence for this change: `reextract match compare checks predict`.

## 2026-12-02 (night): order-aware retractions, one quarter rule, comparison figures (D-032)

- D-031 deployed to production first: data steps identical to the rehearsal (4 created, 6 withdrawn, n=495).
- Matcher: retractions end a link only until a later link (migration 006); one `place` rule for which quarter a
  dividend belongs to; the XBRL repair moves only what matching would place elsewhere; `resync` refolds stored events.
- Extractor: period ends are not dividend dates; past raises told "Beginning in ..."; comparison and history figures;
  "suggesting" is guidance; "proposes annual dividend of EUR X" is per share (not TotalEnergies' "/share" totals).
- Reading-level diff of old vs new rules over all 1,601 filings: 27 readings change, each checked by hand.
- Rehearsed on a copy of production twice more after the last rule changes; a second `match` changes nothing.
- Production sequence for this change: `migrate reextract match compare checks predict` (the script migrates first).

## 2026-12-02 (night): whose dividend, and one payment or a year's total (D-033)

- D-032 deployed to production first (box rebuilt, migration 006, data steps identical to the rehearsal).
- Live walk of TotalEnergies' page: a false "suspended" (a Myanmar joint venture's payouts), a EUR 3.40 "proposed"
  year total, and no July finals before 2026. The same questions found 11 KB and Shinhan subsidiary payouts read as
  the groups' dividends, a Toyota "cancelled" year-end from Hino Motors' attached results, and two false Shinhan
  cancellations (bond terms, a depositary's record date).
- Extractor: subsidiary payers and attached subsidiary results skipped; explicit finals; "subject to approval" is a
  proposal; TotalEnergies' fiscal-year and February final timetables parsed; "already been paid" is history; the date
  lookahead goes three sentences and stops at a buyback.
- Matcher: a year's total at an interim payer is logged, not matched; a final is never linked to an interim; undated
  non-US declarations merge like proposals.
- Reading-level diff over all 1,601 filings (85 readings), then six rehearsals on copies of production; the last
  matches the one before it and a second `match` changes nothing.
- Phone width checked at a true 390 px on all eight pages: the company page and the overview no longer scroll sideways.
- Production sequence for this change: `reextract match compare checks predict` (no migration).

## 2026-12-02 (late night): part-year tables, excluded amounts, year-end top-ups (D-034)

- D-033 deployed to production (data steps identical to the rehearsal, box rebuilt).
- Extractor: TotalEnergies' part-year interim tables (one to four columns), with the Board's sentence kept as the
  evidence where both exist; "excluding the ... dividend amount of KRW 750" is not a dividend; KR "per share as of
  <date>" is the record date; a sentence that refers back to a subsidiary's resolution is skipped.
- Matcher: a figure that says what it excludes is not a year total; "ordinary plus special" is.
- Risk backtest: a quarterly payer's cut must be below the quarter before and the same quarter a year before.
- Checks: undated XBRL quarters count at their quarter end in the gap check (Meta, GE).
- Rehearsed on a copy of production; production sequence: `reextract match compare checks predict` (no migration),
  then the box rebuild so the deployed commit matches main (no page changed).
- Deployed. The live forecasts page then showed a false KB cut (2,190 -> 500); fixed in the follow-up: a first-year
  top-up is told by the same slot a year later being well above the ordinary quarter. Production: `predict` only.

## 2026-12-03: one Docs page (D-035)

- Overview and Markets merged into `/docs`; FastAPI's API page moved to `/docs/api`; old addresses redirect.
- Duplicates dropped (company cards: Explorer; accuracy: Forecasts), with `/api/accuracy`. Per-market detail and the
  matching table are folded so the page reads in one screen.
- Tests: `tests/test_pages.py` (pages, redirects, nav). No migration, no data step: a deploy is the box rebuild only.
- Deployed (box 3e0c7db). The live screenshot showed the markets table clipped at the South Korea column: the
  table card now breaks out of the 900px text column to the full page width, and long status badges wrap.
- Explorer: "Full analysis →" is an outlined button next to the company's name instead of at the pane's far edge, and
  the open company in the list has an accent-tinted band, a wider accent bar and a brighter ticker and name, so it no
  longer looks like a hovered row.

## 2026-12-03 (later): review decisions need a commit step and the reviewer key (D-036)

- Review queue: choose a decision, then Commit decision (or Cancel); committing sends `X-Review-Key`.
- `POST /api/review/{id}` refuses without the right key, and refuses everything when `REVIEW_KEY` is unset.
- Host: `REVIEW_KEY` in `deploy/.env` (passed through by compose); without it the live queue is read-only.
- Tests: `tests/test_review_key.py`; the two review tests in `test_storage.py` now send a key. 100 passing.

## 2026-12-03 (evening): Korean dividend notices (D-037)

- Ground truth gathered for the six weakest issuers (issuers' IR pages, Sony's 20-Fs, SAP's own table); KB and Shinhan
  already matched it. POSCO (0 events), Sony, Toyota and SAP did not.
- POSCO: `rules.extract_kr_resolutions` reads its dividend-notice 6-Ks; subsidiary notices skipped. 16 events.
- Rehearsed on fructus_r25 (copy of production): `reference reextract match compare checks predict` -> +16 PKX events,
  347 -> 363; nothing else changed; 11 open review items and 25 warnings before and after.
- Production sequence: `reference reextract match compare checks predict` (no migration), then the box rebuild
  (config text changed).

## 2026-12-03 (night): reconciliation against issuers' figures (D-038)

- `python -m fructus.reconcile <truth.yaml>`: per-company PASS/FAIL against independent figures (truth file private).
- Before: KB, Shinhan pass; POSCO (fixed in D-037), Toyota, SAP, Sony fail. After: KB, Shinhan, POSCO, Toyota, SAP
  pass (20, 20, 16, 10, 6 payments); Sony retired (migration 007, `retired:` in companies.yaml).
- Rule fixes: Japanese annual dividend tables, bracketed prior-year figures, components, year totals, approvals, nearest
  "per share", forecast scope. Matcher/checks: pay-date-only readings placed a month before payment.
- Rehearsed on fructus_r32 (copy of production after D-037): `migrate reference reextract match compare checks
  predict`; other companies' changes: Costco, Devon (x2), GE, Lloyds corrected, Shinhan two kind labels; review queue
  (11) and warnings (25) unchanged. 110 tests.
- Production sequence: `deploy/pipeline-production.sh migrate reference reextract match compare checks predict`, then
  the box rebuild.
