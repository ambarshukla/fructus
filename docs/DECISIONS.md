# Decisions

A log, kept in the order decisions were made. Earlier entries are not rewritten when a later one changes
them; a **Now:** line says what replaced them. D-017 to D-023 describe the current design.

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
**Now:** an event is identified by a permanent id assigned when first seen, not by its dates (D-017,
D-018), and knowledge time is the EDGAR acceptance timestamp, not the filing date (D-021).

## D-003 Rules first, LLM second, human last
A 7B local model takes 30-60 s per filing and mislabels things (in testing it called a US quarterly
dividend "interim"). The deterministic extractor reads everything in seconds and is reproducible.
The LLM is used only where rules are weak, must quote its source (checked verbatim against the
filing), and can't change an event without a reviewer's decision. The comparison between the two
extractors is itself a quality signal.

## D-004 SQLite, not DuckDB (superseded by D-021)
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
treated as historical, not news. **Now:** the matcher records these as `ignored` (`no_usable_fact`)
and `historical` in `match_log`; the 120 days is `HISTORICAL_DAYS` in `matcher.py`.

## D-007 Cancellations attach to one event
An undated "the dividend was cancelled" applies to the most recent unpaid event announced before
the filing, or is merged with a cancellation already recorded in the past 120 days. The first version
applied it to every open event and wrongly cancelled a dividend that had already been paid.
**Now:** it attaches automatically only when exactly one unpaid dividend fits, or the amount is given;
with several candidates it goes to review, and with none it goes to review too (D-018).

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
**Now:** replaced by D-016 (five models, a fixed choice rule, a scored ledger). `forecast.py` and its
table were removed in v2.

## D-012 Short write transactions
The pipeline steps run concurrently (ingest is network-bound, the LLM is CPU-bound, the API reads
throughout). Two early runs died with "database is locked": a reparse held one transaction for
minutes, and ingest ran the extractor on large annual reports inside its transaction. The rule now:
do the slow work (fetch, extract, model call) first, then open a write, commit per filing.
**Now:** Postgres (D-021) has no file lock, but the rule stays: one filing (or one company, for
matching) is one transaction, so a failure leaves the database as it was before that unit.

## D-013 Show the source, safely
Every version links to `/filing/{accession}`, which shows (1) the passage of extracted text around the
quote, highlighted; (2) the full extracted text, exactly what the extractors read; (3) the primary
document as filed, fetched from SEC on first view and cached. Filings are third-party HTML, so the
original is served with `Content-Security-Policy: default-src 'none'` (no scripts, no outbound
requests except SEC images) inside an `<iframe sandbox="">`. A `<base>` tag points relative image links
at SEC. The SHA-256 of the raw submission is shown, so the text can be tied to the exact bytes fetched.
**Now:** where the raw archive is present (the laptop) documents come from it; on the hosted site,
which has no archive, the passage stored with each statement is shown and the "as filed" view is
fetched from SEC once and cached (D-022).

## D-014 A dividend can't be cancelled after it is paid
New cancellations attach only to events whose pay date is on or after the filing date (3 days'
grace). Found when Hang Seng Bank's privatisation ("Scheme Shares ... will be cancelled") cancelled an
HSBC dividend paid two weeks earlier. Later repeats of a real cancellation still merge (D-007).
**Now:** generalised by the closed-event rule (D-019).

## D-015 Full raw archive, verified
Earlier versions kept only the extracted text and the SHA-256 of the raw submission, so the hash
proved what was read but couldn't be re-checked. Now the complete submission (every document,
images uuencoded inside it) is stored gzipped, byte for byte, as `<accession>.submission.txt.gz`.
`pipeline archive` backfills older filings by re-downloading and comparing hashes: `raw_verified = true`
only when the bytes equal what the extractors originally read, and a mismatch is flagged, never replaced.
Every document and image is served from the archive, so the "as filed" view works offline. Each
statement records the code that produced it (`llm@<model>`; `xbrl@companyfacts`; for the rules,
see below). Cost: a few GB of disk for ~2,600 filings, which is acceptable for lineage.
**Now:** the rules' version is `rules@<hash of rules.py and markets.yaml>` (a rules change, and only a
rules change, means a re-read: D-023), and the git commit is kept beside it in `code_version`. The
"known gap" recorded here (event ids rebuilt on every run) was closed by permanent ids (D-017); the
natural-key idea it proposed was rejected because a key made of dates changes when a date does.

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
  Each `pipeline predict` run scores any whose dividend has since become public (a row in
  `projection_scores`; the projection itself is never changed) and logs its headline metrics in
  `eval_summaries`, so the effect of code changes is visible over time.
- **Risk:** a points scorecard (payout > 100%, negative or falling EPS, recent cut, dividend wording in
  filings: suspend / cancel / reduce / review / preserve capital / regulator; "raise" scores -1). Not a
  classifier: about 30 adverse events across 27 companies is far too few to train or validate one.

## D-011 Pinned dependency versions
The development machine's application-control policy only allows certain compiled wheels
(pydantic-core in particular) to load. Versions are pinned to ones known to work (psycopg's binary
build included).

## D-017 Append-only: the database is treated as production
Before v2, `resolve` deleted every event and version and rebuilt them on each run, so "event #N"
meant nothing from one run to the next, and a reparse orphaned past review decisions (19 of the 53
statement ids `review` pointed at no longer existed). From v2 nothing is deleted and re-inserted:
- **Facts** (filings, statements, XBRL facts) are written once, keyed by their source
  (accession + extractor version + position). A new extractor version adds a second reading beside
  the first and marks the first `superseded`; both stay.
- **Identity**: an event gets a permanent id the first time it is seen. Later filings are linked to
  it as versions; nothing moves it.
- **Derived results** (checks, backtests, risk scores, eval summaries) are appended under the run
  that produced them, and pages read the latest run. A forecast is written once; its score is a
  separate row added later (`projection_scores`), so the ledger can show the prediction was not touched.
- **Human decisions** are appended. Deciding again replaces the decision in force; both stay.
- The only cached state that is updated is an event's current state, recomputed in the same
  transaction as each new version (D-018).
The database enforces it too: the runtime roles have no DELETE or TRUNCATE (D-021).

## D-018 Incremental matching with a confidence threshold and a person for the rest
New statements (no row in `match_log`) are matched in the order they became public. Strongest rule
first: same pay/record date (1.0); fills an undated proposal of the same amount (0.9); same class,
currency and amount within the issuer's **match window** (0.85). Two or more candidates, a revised
amount, or a conflict go to the review queue instead. Scores at or above 0.75 link automatically.
- **The window comes from the issuer's own cadence**: a third of the median gap between its regular
  dividends, kept between 21 and 75 days (about 30 days for quarterly payers, 60 for semi-annual), unless
  overridden per company. A dividend moving within its window is the same dividend; the next one is
  outside it.
- **The first load is the live process replayed**, oldest filing first. No separate bulk path.
- **An event's state is a fold of its versions in knowledge-time order**, so an older filing ingested
  late slots into the history where it belongs rather than overwriting the newer figure.
- **Nothing is merged or split automatically.** A reviewer links, creates or ignores; a mistaken link
  is retracted (a `retracted` version), never deleted.
First replay: 1,616 statements; 477 linked, 311 events created, 49 suspensions, 724 with no usable fact,
3 historical mentions, 29 to review. v1 produced 309 events from the same statements. Of the 29,
16 are "cancellations" that are really share cancellations or buybacks (which v1 had applied
automatically as dividend cancellations), 9 are approvals of an annual total against a quarterly
interim, and 4 are genuine revisions (a forecast later declared at a different amount).
Those are the numbers of the first replay. The current ones are on the site's docs page ("How each
statement was matched") and in the review queue.

## D-019 A paid dividend is closed
Can a paid dividend's history change? Its facts almost never do; what changes is what we know:
late discovery (an old filing read now), corrections (8-K/A, XBRL restatements), the per-ADS amount
fixed at the payment-date FX rate, and splits (a presentation change). Cancellation after the
ex-date really happens (HSBC, 2020), so the ex-date is not the line; the pay date is. Rule: an event
whose pay date is more than 7 days before a statement became public is **closed**. A statement that
agrees with it is linked as a confirmation. One that disagrees goes to review; if it is only quoting
the past (a mention), it is set aside as `historical`. A disagreement fully explained by a known split
is linked as `restated_for_split` and does not change the amount.

## D-020 Reference data: issuers keyed on CIK, securities on FIGI
Tickers change (FB → META) and were the join key in every v1 table. Issuers are now keyed on the SEC
CIK; each has one primary security (the US-traded line: common stock or ADR) with its OpenFIGI
listing, composite and share-class FIGIs. A ticker OpenFIGI cannot map is stored as `not_found`, not an
error: WBA is the one today (taken private in 2025). Splits are their own table with a source; the
split-adjusted amount is computed when read, never stored over the original.

## D-021 Postgres, separate roles, one production database
Replaces D-004. Postgres gives exact NUMERIC money, real DATE / TIMESTAMPTZ types (the EDGAR acceptance
timestamp is now the knowledge time, so two filings on one day are ordered correctly), CHECK
constraints on every enum-like column, enforced foreign keys, JSONB, and safe concurrent writes from
the pipeline and the API. Migrations are numbered SQL files applied once and checksummed; editing an
applied one is an error. In production the database lives inside the host's existing Postgres
(memory is the host's constraint), with four roles: an owner that runs migrations, pipeline and
web roles that cannot DELETE or TRUNCATE, and a read-only role for people browsing the data. The v1 SQLite file was read once (`pipeline import-v1`) for
what can't be rebuilt from the raw archive: the filing register, the 23 LLM readings, XBRL facts and
the 22 Nov live forecasts; everything else was rebuilt from the archive through the normal pipeline.

## D-022 Hosting: the site on the host, the pipeline on the laptop
The raw archive (several GB) and the local LLM stay on the laptop; only the web app (about 140 MB)
runs on the host. The pipeline writes to the production database through an SSH tunnel, so there is
one copy of the truth and no dump-and-replace. Without the archive, filing pages show the passage
stored with each statement and link documents to sec.gov. Code is deployed by pulling `main` on the
host and rebuilding the container. Deploying on merge, through a forced-command SSH key that can
only run a fixed script, is prepared (`deploy/host-deploy.sh`, the CI `deploy` job) but switched off.

## D-023 Re-reading with a new rule version: carry, or stop counting
A fix to the rules changes their version, and the next `reextract` reads every dividend filing
again. The earlier readings stay (marked `superseded`), and each new statement is matched like this:
- **identical to the reading it replaces** (same filing, same values): it takes over that reading's
  outcome, linked to the same event (`carried_from_previous_reading`), so ids and history don't churn;
- **different**: it goes through normal matching, like any new statement.
An event's state is folded only from readings **in force** (not superseded, not retracted). An event
left with none is **withdrawn**: kept with its id and history, hidden from pages and forecasts.
Suspensions whose readings are all superseded are withdrawn the same way, and open review items
about superseded readings are retired. Nothing is deleted.
**Atomic per company:** the old readings are marked superseded by the matcher, at the start of each
company's matching transaction, not by `reextract`. Found on the live site: in the minutes between
`reextract` and `match`, events showed with no reading in force and the explorer stopped on
"Loading AAPL…". Now a company is seen either fully before or fully after its re-read.
First use (1 Dec 2026): the rules learned to ignore preferred-stock redemption terms, spin-offs paid
in stock, and share cancellations listed beside dividends ("share cancellation and dividends",
"cancellation of acquired stocks", "shares held in treasury"). Rehearsed on a copy of production:
1,601 filings re-read; event #312 (a $1,000 GE Series D redemption price, from a 2019 10-Q) withdrawn;
open match reviews 29 → 14, every share-cancellation false positive gone.

## D-024 The explorer chart: forecasts beside history, and no stale "next" dividends
The explorer's chart shows the live forecasts next to the paid history on one time axis, in their own
colour (magenta, checked for colour-blind separation against the three dividend-kind colours in light
and dark mode) and with hollow markers and a dashed line, so colour is never the only cue. Each
forecast carries a cross: the vertical bar is the amount range, the horizontal bar the date window.
A Past (2y / 5y / All) and Future (1y / 2y) picker sets the window; the default is 5 years back, 1 ahead: 4 forecasts reach about a year
for a quarterly payer, and semi-annual and annual payers show their later forecasts under 2y.
- **Split-adjusted amounts on the chart.** Forecasts are per share today, so history is plotted on the
  same basis; otherwise a pre-split $0.73 next to a $0.27 forecast draws a cut that never happened.
  The table keeps the amount as filed, with the adjusted figure on hover.
- **The model looks 4 dividends ahead** (about a year for a quarterly payer), so the chart says so
  where the window runs past the last forecast, rather than leave the second year looking empty.
- **A projection dated before the day it was made is not shown as a next dividend.** The model projects
  from the latest dividend it has; when the filings stop yielding dividends (two UK issuers after 2021)
  or the dividend has stopped (a suspension), those dates are already history. The page says there is
  no current projection and gives the date of the latest dividend found. The rows stay in the database
  and in the scoreboard; fixing it at the source (not projecting from a stale base) is a model change.
Past dividends became a compact table (latest 8, "show all"), one row per dividend, with the
filing-by-filing history opening under the row.

## D-025 The explorer's first screen: what a data person looks for first
Order: who the company is and its latest dividend, then the chart (paid and forecast), then the
cut / suspension risk, then the forecast details, then past dividends and the checks.
- **Identifiers beside the latest dividend:** ticker, name, the OpenFIGI FIGI of the US-listed line
  (for a foreign issuer, its depositary receipt) with its security type, the share-class FIGI, and the
  SEC CIK, each linking to its registry. These are what a dataset is joined on.
- **Tiles only when they carry information:** the dividend count moved to the "Past dividends"
  heading; "cancelled" appears only for a company with a cancelled dividend; "checks to look at" links
  to a list of the warning and failing checks on the same page (result, check, dividend, finding,
  source; first 8, then "show all"), or says every check passes. XBRL reconciliations come back both
  under their dividend and in the company's checks: each is counted once.

## D-026 Every listing, and FIGI at all three levels
D-020 stored one security per issuer, the US line. For the 14 issuers followed through a US
depositary receipt that is not the share the dividend is declared on, so the home-market ordinary
share is now stored too (`home:` in companies.yaml: ticker and OpenFIGI exchange code, e.g. HSBA LN,
7203 JT, 105560 KS), as a non-primary security of the same issuer. No migration: the schema already
allowed several securities per issuer.
- **The link between an ADR and its ordinary share is the issuer, not FIGI.** The two are different
  instruments with different share-class FIGIs (HSBC: BBG001SCZVC0 for the ADR, BBG001S696H2 for HSBA).
- **Unlisted and delisted equities.** OpenFIGI's mapping excludes them unless a job sets
  `includeUnlistedEquities`. A security not found is asked for again with it, and one recorded as
  `not_found` is retried on the next run. WBA (taken private in 2025) maps this way: BBG000BWLMJ4.
- **Rate limits** follow the response headers: on HTTP 429 wait `retry-after` seconds; when
  `ratelimit-remaining` reaches 0, wait `ratelimit-reset`. (Keyless: 25 requests a minute, 10 jobs each.)
- **The identifiers tile** shows one column per listing and the three levels: listing FIGI (one
  venue), composite (one country; for a US line the same id) and share class (all countries). Only the
  listing FIGI links to openfigi.com/id/: every listing FIGI has a page there, while share-class FIGIs
  and most home-market composites answer 404 (checked 2 Dec: 14 of 14 listing pages, 2 of 8 composites).

## D-027 Wrong-looking data fixed at the source, and XBRL links repaired in place
Found by walking every live page (2 Dec). Each was a reading or matching mistake,
not a display one, so each is fixed where it starts and the stored data is corrected by the normal
append-only path (D-017, D-023): a re-read supersedes old readings, events left with nothing in force
are withdrawn, nothing is deleted.
- **Extractor.** (a) The date look-ahead stops at a share-split sentence: AAPL's 2020 10-K paired "raised
  its quarterly dividend from $0.1925 to $0.205 ... beginning in May 2020" with the split's record and
  effective dates, a phantom $0.205 dividend on 28 Aug 2020 that showed as $0.0513 after split
  adjustment. (b) Such a past raise told as history, without its own dates, is a mention. (c) A sentence
  whose subject is a preferred stock named up to three sentences before (and that does not itself say
  common or ordinary shares) is not a common dividend: Boeing's $15.00 a quarter is its mandatory
  convertible preferred; the common dividend has been suspended since 2020. (d) "an expected annual dividend
  level of $1.11" is a year's total (AT&T 2022) and "par value $0.01 per share" is not a dividend (3M 2024).
  A plain "ordinary annual dividend of EUR 4.12" is kept: annual payers declare exactly that (a first,
  broader version of this rule withdrew Sanofi's 2026 dividend in the rehearsal and was narrowed).
- **XBRL matching.** An XBRL-only event is dated by the 10-Q that reported it, which falls in the next
  quarter, so matching by date let it swallow the next quarter's fact (GE, META, MMM, T: quarters
  missing, and 30+ failed reconciliations for GE). It now matches only a restatement of its own period.
  A zero per-share fact links nowhere (it showed as GE's $0.00 row).
- **Misreads that reached the review queue.** "from $0.01 per share to $0.25 per share": the first figure is the
  old dividend (NVDA 2026). Cancel / suspend applied to shares or a buyback ("treasury shares cancellation",
  "suspension of the share buyback programme", "cancellation of the scrip dividend"), and modal boilerplate
  ("may be suspended or terminated at any time"), is blanked out before the status is classified. "record"
  followed by revenue, earnings, quarter and the like is not a record date (NVDA's "record revenue for the
  quarter ended April 26" had turned its headline raise into a second dividend). The queue keeps only judgement calls: totals vs instalments, fixed + variable,
  a forecast revised by the declaration, rules vs LLM on a cancellation.
- **Old last dividend, nothing since: say only that.** No guess about why (stopped, or stated in a form not
  read): the explorer gives the last dividend found and the date the scanned filings reach; the overview
  card says "none since" once the last pay date is more than about 15 months old.
- **Repair in place** (`repair_xbrl_links`, every match run): XBRL readings that today's rules would not
  have linked where they are get a `retracted` version and are matched again. The statement's
  `match_log` row keeps the first decision (it is never rewritten); `event_versions` records the move
  with rule `xbrl_rehome`. On a copy of production: 43 readings moved; quarters that had been swallowed
  gained their own event (GE 15, T 7, MMM 5, META 3, WBA 3, GOOGL 1).
- **Checks.** A quarter with an XBRL total but no declaration read from filing text is `info` ("no
  declaration found in the filings scanned; XBRL used instead"), not a failed reconciliation: it is a
  coverage note, and the XBRL-only event already stands in.
- **Stale checks** (migration 004): `v_checks` now reads the latest checks run that covered a company,
  not the latest that wrote a row for it. Boeing, left with no events, kept showing 8 old warnings.
- **Risk lexicon.** Sentences about employee awards (RSUs, dividend equivalents, options) are skipped:
  "such RSU vests or is cancelled" had scored GE's risk as elevated.
- **Forecasts.** `annual_raise` does not repeat a raise above 20% a year later: a step that size is a
  reset (Devon's +33% after its 2026 merger), not a habit.

## D-028 Basics audit of every company: XBRL quarters placed by their quarter, scope stated, preferred text out of risk
A read-only audit graded every company on its own terms: dividends per year against the cadence and the issuer's
XBRL quarters, the share of dividends with dates, suspected duplicates, the age of the latest dividend, and risk
signals quoting preferred stock or debt. Triggered by AT&T and GE pages that could not be reconciled with an
external dividend history.
- **Source gap, not a bug:** GE, AT&T, 3M and Walgreens (and partly META, Alphabet) announce dividends by press
  release, not on SEC filings. SEC has the XBRL quarterly total, so these companies have correct amounts but no ex,
  record or pay dates. Shown as "quarter to <date>" rows; nothing is invented.
- **XBRL quarters placed by their quarter** (migration 005, `v_events.quarter_end`): an XBRL-only event is first
  seen when a filing first tagged its quarter, which can be a later year's comparative (AT&T's Q1 2025 total was
  first tagged in the Q1 2026 10-Q). Ordered by first seen, it sat in the wrong year and looked like a duplicate,
  and checks compared it with the wrong neighbours. Checks, the overview and the explorer now order such events
  by `quarter_end`; the explorer labels them "quarter to 31 Mar 2025" (first-reported date on hover).
- **Risk lexicon:** sentences about preferred stock, a Series, arrears, notes or debentures are skipped. AT&T's
  10-K boilerplate "We will not pay interest ... on any dividend payment that may be in arrears on the Series A"
  had scored its risk as high in six filings.
- **Scope stated, not implied:** some companies are scanned only for one episode (BP and Shell Jan 2020 – Mar 2021,
  Barclays and Lloyds 2020: the 2020 dividend cuts). Where a company's last scan window closed more than a year
  ago, pages say "filings scanned Jan 2020 – Mar 2021 only" and "later dividends are outside the scope of this
  site, not missing", instead of "none since". Elsewhere "none since" became "none found since".
- **Overview "latest":** dividends of type `unknown` (most non-US readings) now count, shown as "dividend"
  (Sanofi showed its 2025 €3.92 with "none since" while its 2026 €4.12 was on record).

## D-029 Breaks found against an external dividend history, fixed at the source
A one-off private reconciliation against an external vendor's dividend history (kept off the site: vendor data is
not ours to republish) classified every mismatch by root cause: our extraction, our matching, a missing source,
scope, or vendor noise. Those that are ours are fixed here, each with tests on what a rule must still accept as well
as what it rejects.
- **The previous dividend is not the dividend:** "a 5% increase from the previous quarterly dividend of $0.21"
  (Alphabet, Apr 2026) gave $0.21 for a $0.22 payment.
- **Preferred and common declared in one sentence** (Alphabet's 2026 8-Ks, after it issued mandatory convertible
  preferred): D-027's preferred filter dropped the whole sentence, losing the common dividend and its dates. Such a
  sentence is now read for the amount that belongs to the common subject ("Class A, Class B, and Class C stock"
  counts as common), with dates from the clause about the common dividend in the next sentence. Only sentences
  whose noise is purely preferred-stock wording are rescued (a spin-off "dividend of SpinCo Common Stock" stays out).
- **Instalments:** "a dividend of $2.00 per share, payable in two installments of $1.00 per share on January 22,
  2027 (record date December 16, 2026) and on July 13, 2027 (record date June 11, 2027)" (Disney) is two dividends
  with their own dates; the total is not one.
- **Spaced ordinal dates:** "paid in cash on October 1 st , 2024" (TotalEnergies 6-Ks) was not a date, so the
  interim had only an ex-date and was folded into the next one of the same amount.
- **Approvals:** "shareholders approved the proposed dividend" is an approval; an approval reported after the
  payment links to the dividend just paid (rule `approval_after_payment`, approvals only, within 150 days) instead
  of creating an undated duplicate (Sanofi). A cash dividend beside a dividend "in kind" takes its kind from its
  own clause (Sanofi's 2022 €3.33 was typed special because of the EUROAPI in-kind distribution).
- **Dividend tables in periodic reports:** "Record Date | Payment Date | Dividend Per Share" tables (META's 10-Q and
  10-K) are read row by row, only under a header that names both date columns. An XBRL quarter total also matches
  an event known only after the quarter ended whose record date is inside the quarter, and the repair moves an
  XBRL-only quarter onto such an event.
- **Derived Q4** (`xbrl-derive` step, extractor `xbrl-q4@derived`): issuers tag three quarters a year; the fourth is
  the annual figure minus the three, knowable from the 10-K. The statement quotes the arithmetic.
- **Not ours to fix (missing source):** dated declarations for press-release issuers (GE, AT&T, 3M, Walgreens),
  Intel 2022, Boeing 2019, Devon's fixed/variable split ("in a separate release", not filed), and German AGM
  results (SAP, Deutsche Bank file no 6-K for them).
- **Duplicates that outlive a fixed rule are merged** (`merge_duplicates`, every match run): an identical re-read is
  carried to the event its earlier reading was on, so a duplicate made by an old rule survives the fix (Alphabet's
  Dec 2026 dividend existed twice; Sanofi's paid dividends had undated twins made of later approvals). Two dated
  events with the same amount and pay or record date, or an undated proposal/approval that today's matching would
  place on a dated event, are merged: readings retracted and relinked, the loser marked `merged` with
  `merged_into` (the schema's merge, until now only for reviewers).
- **Rehearsed on the production copy** (`reextract xbrl-derive match compare checks predict`): 4 merges, 3 XBRL
  readings moved, 18 events created (Alphabet, Disney instalments, META table rows, TotalEnergies and Shinhan
  interims). Against the external history: Alphabet 8 → 10 of 11 matched, Disney 4 → 6, META 8 → 10, 3M 14 → 15,
  GE 31 → 32, TotalEnergies 14 → 17, Shinhan 8 → 13, Sanofi 4 → 5 with its 3 duplicates gone. The backtest's
  median error moved 0.81% → 0.94% because 37 more forecasts are now scored in the hardest markets (Shinhan 30 → 54,
  TotalEnergies 27 → 38); no US company's score changed.

## D-030 What a visitor would read as a bug: risk false alarms, empty charts, unexplained pages
A walk of all 27 company pages through the live API flagged what a visitor would take for a bug, whatever the data
underneath: a risk rating built on boilerplate, a table of dividends above an empty chart, a page with no dividend
and no reason.
- **Risk lexicon** (`sentence_signals`, now testable on its own): hypotheticals and conditions ("could undertake
  other measures ... such as reducing or not declaring future dividends", "the amount of dividends may be reduced
  or limited if ..."), cash-flow narrative ("dividend payments further reduced cash"), a stock dividend creating a
  share class, employee awards ("share units ... suspension, forfeiture, or clawback") and German governance
  ("Supervisory Board" is not a regulator) no longer count. Five companies had shown "elevated" on such sentences
  (Disney, Meta, 3M, Deutsche Bank, KB); rehearsed, only Boeing (a real suspension) stays elevated, and the risk backtest's false positives fell 71 -> 64 with true positives unchanged. Tests also assert that real warnings (a suspension, a cancellation at the
  regulator's request, a decided cut) still count.
- **Undated quarter totals are plotted** at the end of the quarter they cover, with their own hollow-square marker
  and legend entry (AT&T, 3M, Walgreens, GE, Meta). A table of dividends above an empty chart read as a bug.
- **A company scanned for one episode** (BP, Shell: Jan 2020 - Mar 2021) gets a chart framed on its own data, marked
  "filings scanned ... only", instead of an empty recent window. An empty chart says why: nothing dated at all
  (SAP's proposals) is not "nothing in this window".
- **"What we read for this company"** on every explorer page: the filing types read, the scan window, how many
  dividends were found and how many are dated, and, where the SEC filings don't carry something, a one-sentence
  `coverage_note` written in companies.yaml from the reconciliation (press-release issuers, German AGM results,
  tables not read yet). An empty or sparse page now explains itself.
- **"No projection"** for a history of undated quarter totals says the real reason (no past pay or record dates to
  project from), not "no full recent year".

## D-031 Bare "cents", a dividend without "per share", and which XBRL quarter a declaration may date
A walk of the live pages after D-030 found three more things a visitor would read as bugs; each traced to a rule.
- **A bare "cents" is the issuer's own cents** (`CENTS_CURRENCY` in rules.py: EUR for DE and FR, USD otherwise).
  "We will propose a dividend of 68 cents per share" (Deutsche Bank) had become USD 0.68 beside the real EUR 0.68
  proposal: three phantom dollar rows on DB's page. "US cents" stays USD wherever it is written; UK issuers in scope
  (BP, Shell, HSBC) declare in US cents, and pence have their own pattern.
- **"a dividend of $0.21 payable on ..." is a per-share amount** even without the words "per share" (Alphabet's
  earnings 8-Ks, 2025-26, say "for each of the Company's Class A, Class B, and Class C shares"). Accepted only in
  exactly that shape, so totals ("dividend payments of $2.4 billion", "dividends of $87 were declared") stay out.
  Four Alphabet quarters had been missed; the hole a year back from the latest dividend meant no projection.
- **A dated declaration fills an undated XBRL-only event only if it belongs to that event's quarter** (announced in
  it, or with a record date in it: the test `quarter_events` already used from the other side). Without this, the
  newly read Dec 2025 declaration filled the Q2 2025 XBRL event, which then claimed to be known in July.
- **Risk lexicon**: a supervisor *approving* a buyback, and "regulatory deductions" in capital accounting, no longer
  count as the regulator signal.
- **Coverage card counts the table's rows** and splits them by status ("5 dividends found (2 declared or paid,
  3 proposed)"); it had said "2 found" above a table of 8.
- **Rehearsed** on a copy of production (`reextract match compare checks predict`, then `match` again: no changes):
  3 DB phantoms and 3 Alphabet XBRL-only events withdrawn, 4 dated Alphabet quarters created, nothing else changed;
  risk backtest and live risk levels unchanged (only Boeing elevated); scored forecasts 441 -> 495, median error 0.89%.
- **Not fixed here, on purpose**: links made before this rule stay (Alphabet's Dec 2026 dividend still holds Q1
  2026's XBRL total, so it shows "announced 30 Apr 2026" and one reconciliation fails). Moving such totals runs into
  `in_force`: a reading once retracted from an event is out of force there for good, so a total moved back to an
  event it left ends up in force nowhere (two such orphans already exist: GE Q1 2019, META Q4 2025). A repair rule
  tried in rehearsal moved META's totals round in circles for four runs. It needs `in_force` to respect the order of
  versions, a change to the fold, and is parked with that analysis.

## D-032 A retraction ends a link only until a later one; one rule for which quarter a dividend belongs to
D-031 left three things open; tracing them led to two rules in the matcher and a handful in the extractor.
- **Order-aware retractions** (`out_of_force`; SQL: `r.seq > v.seq`; migration 006 for `v_events`). A reading counts
  on an event unless its LAST version there is a retraction. Until now any retraction was final, so an XBRL total moved
  off an event and later moved back counted nowhere (two such orphans in production: GE Q1 2019, META Q4 2025).
  `active_event` already worked this way; `in_force`, `fold`, the views and the API queries now agree with it. A
  reviewer's rejection stays final for a different reason: a statement is matched once (match_log), so nothing
  re-links it. `in_force` returns one version per reading (its latest link). Stored events are a cache of the fold,
  so `match` now refolds them and writes only real differences (`resync`).
- **One placement rule** (`place`): a dividend belongs to the quarter it was announced in, unless it became known
  only after its record or pay date (a later report's dividend table: META), when that date places it. `quarter_events`
  (an XBRL total looking for its dividend) and `in_quarter` (a declaration looking for an XBRL-only event) both use it.
  Before, the first used "first known", which META's late tables and events created from XBRL totals both got wrong,
  and the XBRL repair and match_xbrl undid each other on every run. The repair now also moves a total only if
  matching would place it elsewhere, so it cannot cycle.
- **XBRL repair**: an event created from one quarter's total and then dated by text about another quarter gives its
  totals back (Alphabet's Dec 2026 dividend held Q1 2026's total: "announced 30 Apr 2026", a failed reconciliation).
- **Extractor**: a reporting period's end ("for the year ended December 31, 2025") is never a dividend date (META's
  past raise became a phantom 31 Dec dividend; TotalEnergies' FY2025 final had been set aside with that date and is
  now an event, paid 2 Jul 2026); "Beginning in ..., we increased ... from X to Y" is a past raise; figures given for
  comparison ("up from", "compared to the dividend of") or as history ("after having paid a dividend of ...") are not
  proposals (Deutsche Bank's 2023 dividend showed EUR 0.30, the 2022 figure; it is EUR 0.45); "suggesting a dividend"
  is guidance; "proposes [annual] dividend of EUR 3.56" is a per-share proposal (Sanofi's five annual proposals, so
  each dividend is now first seen when proposed, not at the AGM), but not "EUR 3.22/share for fiscal year 2024",
  TotalEnergies' annual total of its interims.
- **Fold**: a later report of the payment settles a proposal (Sanofi 2023 stayed "proposed" with a past pay date).
- **Risk**: "ECB" is a regulator. **Pages**: a kind the filing doesn't state shows as "dividend", not "unknown".
- **Rehearsed** on a copy of production (`migrate reextract match compare checks predict`, then `match` again: no
  changes): 0 orphaned XBRL totals (was 2); Alphabet, META reconciliation failures gone (2 old ones remain: Costco
  2017, GE 2024); 1 event created (TotalEnergies' final); risk unchanged; backtest n=497, median 0.89%.
- **Still open**: TotalEnergies' annual total (EUR 3.40 for 2025, the sum of its four interims) still shows as a
  proposed dividend of its own; it needs a rule for annual totals of interim payers.

## D-033 Whose dividend is it, and is it one payment or a year's total
A walk of the live TotalEnergies page after D-032 found a red "suspended" marker in 2021 and no July finals before
2026. Following those led to the same two questions across four issuers: is the dividend the issuer's own, and is a
figure one payment or a year's total.
- **Not the issuer's dividend.** Dividends another company pays the issuer ("suspend distribution of dividends from gas
  transport company in Myanmar": TotalEnergies' false suspension); a subsidiary paying its parent ("the board of
  Kookmin Bank, a wholly-owned subsidiary of KB Financial Group, ... declare a cash dividend of KRW 2,550"; "As the sole
  shareholder of Shinhan Bank, the Company is entitled to receive ...", also when a line break cut the sentence); a
  Japanese parent's attached subsidiary results ("Hino Motors, Ltd. (7205) Financial Results ... we will not pay a
  year-end dividend" inside Toyota's 6-K: text under another securities code's results header is skipped, so
  `extract` now takes the issuer's home code); bond terms ("if it is decided not to pay out dividends"); a depositary
  moving a date ("has cancelled the ADS Record Date"). These made 11 KB and Shinhan events, a Toyota "cancelled"
  year-end, two Shinhan "cancelled" dividends and TotalEnergies' "suspended".
- **A year's total is not a payment** (matcher, `annual_total`). At an issuer with interim dividends on record, an
  undated figure without a slot that is described as a year's ("for the 2021 fiscal year", "global dividend",
  "ordinary plus special", "Approval of the 2021 financial statements and payment of the EUR 2.64 dividend") or that an
  AGM approves is the sum of the year's payments: logged as `annual_total`, not matched. Annual payers (SAP, Sanofi,
  Deutsche Bank) have no interims on record, so their single dividend, told in the same words, is unaffected.
- **Finals.** An explicit final wins over the interims its sentence mentions ("considering the first three interim
  dividends ..., the final ordinary dividend ... will be EUR 0.79"; "i.e. a balance of EUR 0.66"), but not "in lieu of a
  final dividend" (HSBC). "Subject to approval at the Shareholders' Meeting, ... will be" is a proposal. TotalEnergies'
  half-year table of the last fiscal year ("Dividend 2021 | First interim | ... | Final | Amount | ... | Ex-dividend date
  | ... | Payment date | ...") and its February "the final dividend for fiscal year 2023 will be 0.79 EUR/share ...
  timetable" are parsed, so every final has its dates and is first seen when proposed. The matcher never links a final
  to an interim (both are "regular"), and merges an undated non-US declaration into the dated event it describes, as it
  already did for proposals.
- **History is not a dividend**: "the quarterly dividends that have already been paid (KRW 2,762 per share)" (KB), as
  "after having paid" already was. With that figure gone, the record date three sentences on ("The record date is
  February 27, 2026") reaches KB's own year-end dividend: the date lookahead is three sentences, still stopping at a
  sentence with its own amount, and now also at a buyback ("Effective February 7, 2024, the Board authorized ... to
  repurchase" is not the pay date of Disney's dividend before it).
- **Version log** (looked at, not changed): about three in four `event_versions` rows are `carried_from_previous_reading`.
  Each extractor version writes new statements for every filing and each is linked once; that is the provenance of
  every reading, not duplication, and the database is append-only.
- **Rehearsed** six times on copies of production; the last: 7 events created (6 TotalEnergies finals, Devon's Sep 2021
  dividend), 12 withdrawn (11 KB and Shinhan subsidiary payouts, TotalEnergies' EUR 3.40 total), 2 merged, a second
  `match` changes nothing. Forecast backtest n=510, median error 0.84%; TotalEnergies' timing error 182 -> 3 days
  (amount 5.7% -> 1.1%), KB 49 -> 4 days, Shinhan 54 -> 3 days. Reading-level diff over all 1,601 filings: 85 readings,
  each checked.
- **Still open**: TotalEnergies' Oct 2021 interim (declared before the scan window, reported in a table 9 months after
  payment, so it is history to the matcher); KB's FY2021 interim (KRW 750) is labelled final and undated; the risk
  backtest reads Shinhan's move from a year-end to quarterly dividends as a cut.
- **Phone width, checked at a true 390 px** (Chrome's DevTools device emulation; a headless window stops at ~500 px):
  every page now fits the screen. Two pages overflowed sideways: below 960 px the company page's grid column took the
  events table's full width (`1fr` keeps an automatic minimum; now `minmax(0, 1fr)`, so the table scrolls in its own
  box), and the overview's matching table now scrolls in its card. Event dates no longer break at the hyphen.

## D-034 What a table, an aside and a year-end top-up really say

The three small items D-033 left open, each a case of reading too little or too much into one line.

- **Part-year tables.** TotalEnergies' July and October releases tabulate the current fiscal year's interims so far
  ("Dividend 2021 | First interim | Second interim | Amount | ... | Set date | ... | Ex-dividend date | ... | Payment
  date | ..."). The fiscal-year table parser now reads one to four columns, always in the company's order (first,
  second, third interim, final); any other order is not this table. It is the only record of the FY2021 first interim
  (set in April 2021, before the scan window; paid 1 Oct 2021), now an event first seen 29 Jul 2021. Table rows only add
  what no sentence said: where the Board's own sentence ("the Board of Directors decided to set the second interim
  dividend ... at 0.66 euro") describes the same dividend, the sentence stays the evidence.
- **The part a figure leaves out.** KB's year-end declaration "a cash dividend of KRW 2,190 per common share (excluding
  the quarterly dividend amount of KRW 750 per common share that has already been paid) for a total dividend amount of
  KRW 853,299,193,650" read as two dividends, and the year-total rule (D-033) set the 2,190 aside because of "total
  dividend amount". Now the amount right after "excluding the ... dividend amount of" is not read, and a figure that says
  what it excludes is the rest of the year, not the year. For Korean issuers "per share as of June 30, 2021" is the
  record date (elsewhere "as of" is a balance date, so KR only). Together: event 174, which showed a KRW 750 "final"
  with no dates, is merged into the real FY2021 year-end (KRW 2,190, record date 31 Dec 2021, first seen 8 Feb 2022);
  the KRW 750 interim, reported only after it was paid, is history. KB's FY2022 year-end is first seen when it was
  declared (7 Feb 2023), not on a November 2022 mention of the 2021 interim.
- **A subsidiary named one sentence back.** "The New Resolution declared a cash dividend of KRW 334" refers to the
  sentence before, which names KB Securities as a wholly-owned subsidiary. A sentence that only refers back ("The New
  Resolution", "This declaration") is skipped when one of the two fragments before it names a subsidiary payer.
- **A year total that includes a special.** "dividend for fiscal year 2022 (ordinary plus special) would be EUR 3.81"
  is a total even though it mentions a special; specials are otherwise still their own payment.
- **Year-end top-ups are not cuts.** The risk backtest's outcomes compared each payment with the one before, so a
  quarterly payer that tops up the last quarter (Shinhan: 400, 400, 400, 865, then 525 a quarter; KB; HSBC) "cut" its
  dividend every spring. A quarterly payer's cut must now be below both the quarter before and the same quarter a year
  before (Intel 0.365 -> 0.125 is). In the first year of data there is no year-ago quarter; a top-up is then told by its
  coming back a year later (HSBC 2025). Looking ahead is fair here: these are the backtest's outcomes, not inputs to a
  forecast. Seven false cuts go (KB x3, Shinhan x2, HSBC x2); BP, GE, Shell and Intel's real cuts stay.
- **Gaps between dividends** count an undated XBRL quarter at its quarter end: Meta's 2026 quarters, declared but with
  dates never filed, made the check ask "344 days with no dividend event ... suspension?". Four GE warnings of the same
  kind go too (GE's USD 0.01 quarters, 2019-2024, are known from XBRL).
- **Not changed**: KB's and Shinhan's February "declare ... subject to shareholder approval" stays read as approved.
  Read as proposed, a year-end with no later approval on file (KB FY2023, paid April 2024) would show "proposed" forever.
- **Rehearsed** on a copy of production after D-033: 1 event created (TotalEnergies' Oct 2021 interim) and 1 (KB's FY2021
  year-end) into which the KRW 750 event is merged; a second `match` changes nothing. Reading-level diff over all 1,601
  filings: 16 readings, each checked. Risk backtest tp/fp/fn/tn 51/65/32/280 -> 48/68/17/295 (the false cuts were
  counted as warnings "predicted"; 15 fewer misses). Forecast backtest n=510 -> 518, median error 0.84% -> 0.89%: KB and
  TotalEnergies each have one more year of real history to be scored on.
- **Correction after deploying D-034**: with KB's real FY2021 year-end on record, KB's first year in the data starts with
  a top-up (2,190, then 500 a quarter), and the next year-end (1,450) was lower, so "it comes back" (at least 90% of the
  last top-up) failed and the live page showed a cut 2,190 -> 500. The year's total was flat (2,940 vs 2,950). A top-up
  now comes back if the same slot a year later is well above the ordinary quarter (over 1.5 times); Shell's 2020 cut
  stays down and still counts. Only BP, GE, Shell and Intel's cuts remain; risk backtest 48/68/15/297.

## D-035 One Docs page instead of Overview, Markets and the API tab

The nav had seven tabs. Read as a visitor: Explorer, Forecasts, Calendar and Review queue are the tools; Overview and
Markets were mostly explanation, and long. Overview repeated two other pages (company cards by market are the Explorer's
sidebar; backtest accuracy is the Forecasts page) around its useful part, the guided examples. Markets' comparison table
is useful (company pages link to it); the six long per-market sections below it were most of its length.

- **One `/docs` page**: what this is (three counts), the guided examples one line each, how it works in four steps
  (the matching table folded), and the markets table with each market's detail folded.
- **Dropped**: Overview's company cards and accuracy table, and `/api/accuracy`, which only that table read.
- **FastAPI's API reference moves to `/docs/api`** (ReDoc off): it is for developers, so it leaves the nav and gets one
  line at the foot of the Docs page. `/openapi.json` is unchanged.
- **Old addresses redirect** (301): `/overview` to `/docs`, `/markets` to `/docs#markets`.
- Nav: Explorer · Forecasts · Calendar · Review queue · Docs.
- **After deploying**: the 900px column clipped the six-market table (it scrolled sideways from South Korea). Text
  stays in the centred 900px column; the table card alone breaks out to the full page width.

## D-036 A review decision is chosen, then committed with the reviewer key

The review queue's buttons wrote straight away: one click appended a decision and re-ran the matcher, changing
published events for every visitor, and the endpoint had no authentication. On a public site anyone could rewrite a
company's history by accident or out of curiosity.

- **Two steps.** A decision button only selects the decision. A panel then shows "Your decision: …" with
  **Commit decision** and **Cancel**; nothing is sent before Commit.
- **Committing needs the reviewer key** (`REVIEW_KEY` on the host, sent as `X-Review-Key`, compared in constant time).
  Visitors can still explore every item, its evidence and the choices. The browser keeps the key for the tab only,
  and only once the server has accepted it.
- **Fails closed.** With no key configured the server refuses every decision ("switched off"), so a forgotten setting
  leaves the site read-only, never open. Local development sets `REVIEW_KEY` in `.env` to decide items.
- Not chosen: a confirm step alone (it stops accidents, not a curious visitor), and user accounts (one maintainer).

## D-037 Korean dividend notices are read as forms

POSCO Holdings showed no dividends at all, though it pays every quarter. Its declarations are 6-Ks of their own, set out
as a form, not a sentence: "Resolution on Cash Dividend Payment ... resolved to pay cash dividend of the 2nd quarter ...
Cash Dividend per Share (KRW) | 2,500 | ... Record Date | June 30, 2023 | Provisional Dividend Payment Date | August 28,
2023". The sentence extractor needs "per share" after a figure, so it read nothing from them, and the few sentences that
did mention a POSCO dividend had no dates.

- **A form reader for KR** (`extract_kr_resolutions`), like the Japanese and US table readers: one dividend per notice,
  amount from the labelled per-share line, record date, and the payment date when it is printed (a year-end's is
  often a dash: left empty, not guessed). Quarters are `regular`, the year-end `final`, all `declared` (the board resolved).
- **A year-end notice restates the year** ("Total Annual Dividend per Share (KRW) 10,000 ... Quarterly Dividend per Share
  (KRW) 7,500"): only the labelled payment line is read.
- **Notices about a subsidiary are skipped**: "(Disclosure of POSCO HOLDINGS' Subsidiary Company POSCO) ... POSCO resolved
  to pay" is the steel company's dividend to its parent (KRW 6,113, 3,450, 6,278 and an interim of 687), the same trap as
  Kookmin Bank's (D-033).
- Checked against POSCO's own IR table (2023-2025: KRW 10,000 a year = 3 x 2,500 + a 2,500 year-end; FY2022 year-end
  2,000) and its 2026 quarters (2,000 each, the new policy). Rehearsed on a copy of production: 16 POSCO events created,
  every other company unchanged, review queue and warnings unchanged.

## D-038 Reconcile against the issuers' own figures; retire what cannot pass

Fixes kept arriving one at a time because nothing compared the site with an independent source outside the US (where
XBRL does that job). Each walk of the pages found the next problem. Ground truth now exists for the six weakest issuers
(their IR dividend tables, Sony's and SAP's own figures; IR_GROUND_TRUTH in the private repo), and `fructus.reconcile`
checks every live dividend against it: each listed payment on the site with the same amount at the same time, nothing
on the site that is not listed. A company passes only with nothing missing, nothing extra and no amount different.

Fixes it drove (each rehearsed on a copy of production, every other company's events diffed):
- **Japanese results tables** (`extract_jp_annual_tables`): "Annual dividends per share | First quarter-end | ... |
  Year-end | Total", actual rows only, a finished year must add up to its Total. Toyota: 10/10.
- **SAP**: a prior year's figure in brackets ("(€2.20 per share for fiscal year 2023)") amended the year before and
  shifted every later year by one; now a comparison. "Which includes an extraordinary dividend component of €0.50" is a
  component, not a payment, and does not make the €2.45 special. "The dividend proposal ... was approved" is an approval.
  SAP: 6/6.
- **Year totals and history**: "Full-year dividend (forecast): 90 yen", "total annual", "total ordinary dividend", "has
  increased by 5 per cent from 3.21 pence", "the interim ... that was announced in the half year results". A plain UK
  "full year dividend" stays a payment (it is the final).
- **"Per share" belongs to the nearest figure**: Sony's exchange-rate row before "Dividend per Share (Planned)" was read
  as six yen dividends.
- **A forecast word applies to the figures it precedes**: Toyota's "Interim dividend: 40 yen ... Full-year dividend
  (forecast): 90 yen" no longer makes the interim a forecast.
- **Matcher**: a reading with only a pay date is placed a month before payment when matched to an XBRL quarter (GE's
  "declared in December 2018, paid 25 January 2019" now completes Q4 2018's event instead of duplicating it); the
  XBRL check places events the same way.
- Found by the diff and correct now: Lloyds' cancelled 2019 final is 2.25p (was the 2018 figure, 2.14p); Costco's 2017
  special is $7.00 (was $0.50, the regular paid with it, which cleared a standing XBRL warning); Devon's March 2021
  variable is $0.19; a Devon "$1.35 variable" that was the fixed-plus-variable total is withdrawn.

**Sony is retired from the site.** Its SEC filings give dividends as forecasts and confirm the payments months later
(results tables in August, the 20-F in June), so four of its eight payments could only appear as known after they were
paid. Retiring is not deleting (D-017): migration 007 adds `issuers.retired_at`, v_issuers leaves a retired company
out, and so every page and step drops it at once; its filings, readings and events stay, and clearing `retired` in
companies.yaml brings it back. Japan stays on the site through Toyota.

Not changed: SAP's FY2020 dividend stays "proposed" (its approval was never filed with the SEC); Toyota's interims
and KB's dividends have no pay date (not in their 6-Ks).
