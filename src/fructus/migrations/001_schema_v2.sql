-- Schema v2: Postgres, append-only (decisions D-016 .. D-021).
--
-- The rule for every table below: new information is ADDED or LINKED to what is already there.
-- Nothing is deleted and re-inserted. Where a row does change (an event's cached current state,
-- descriptive reference data), the change is also recorded somewhere append-only, so history can
-- always be replayed.
--
-- Layers, from evidence to derived:
--   reference     issuers, securities (OpenFIGI), splits
--   evidence      filings, xbrl_facts                      what the sources said, with hashes
--   facts         statements                               dividend facts read out of the evidence
--   identity      events, event_versions, match_log        one permanent id per dividend, and its history
--   people        review_items (+ statements, candidates, decisions)
--   derived       runs, check_results, risk_*, projections, projection_scores   stamped with the run that made them

-- ============================================================================ reference

CREATE TABLE issuers (
    issuer_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cik           bigint NOT NULL UNIQUE,              -- SEC's id for the filer; never changes (tickers do)
    name          text NOT NULL,
    market        text NOT NULL CHECK (market IN ('US', 'UK', 'DE', 'FR', 'JP', 'KR')),
    filer_form    text NOT NULL CHECK (filer_form IN ('8-K', '6-K')),
    look_for      text,                                -- why the company is tracked (written before the data was pulled)
    windows       jsonb NOT NULL,                      -- filing-date ranges scanned: [[from, to], ...]
    match_window_days integer CHECK (match_window_days BETWEEN 1 AND 366),  -- override; NULL = derived from cadence
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- A tradable line of an issuer's shares. Each issuer has exactly one PRIMARY security: the US-traded
-- line this project follows (common stock for US issuers, the ADR for foreign ones). Its ticker is the
-- issuer's handle in URLs. Home-market lines are reference data only.
CREATE TABLE securities (
    security_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    ticker        text NOT NULL,
    exch_code     text NOT NULL,                       -- OpenFIGI exchange code: US, LN, GY, FP, JT, KS ...
    is_primary    boolean NOT NULL DEFAULT false,
    figi          text UNIQUE,                         -- listing-level FIGI
    composite_figi text,                               -- country-level FIGI
    share_class_figi text,                             -- same for every listing of the share class
    security_type text,                                -- "Common Stock", "ADR" ...
    figi_name     text,
    figi_checked_at timestamptz,                       -- last OpenFIGI lookup (NULL = never looked up)
    figi_status   text CHECK (figi_status IN ('mapped', 'not_found', 'ambiguous')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ticker, exch_code)
);
CREATE UNIQUE INDEX ux_securities_primary ON securities (issuer_id) WHERE is_primary;

CREATE TABLE splits (
    split_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    effective_date date NOT NULL,
    ratio         numeric(12, 6) NOT NULL CHECK (ratio > 0),   -- new shares per old share (0.125 = 1-for-8 reverse)
    source        text NOT NULL,                       -- where we know it from: 'config' (hand-entered) for now
    source_accession text,                             -- the filing that announced it, when known
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (issuer_id, effective_date)
);

-- ============================================================================ evidence

CREATE TABLE filings (
    accession     text PRIMARY KEY,                    -- SEC accession number, e.g. 0000909832-23-000041
    issuer_id     bigint NOT NULL REFERENCES issuers,
    form          text NOT NULL,                       -- 8-K, 6-K, 10-Q, 10-K, ...
    filing_date   date NOT NULL,
    accepted_at   timestamptz NOT NULL,                -- EDGAR acceptance time: the KNOWLEDGE TIME of everything in it
    title         text,                                -- the filer's own description, exactly as filed
    items         text,                                -- 8-K item codes ("2.02,8.01"), when given
    url           text NOT NULL,                       -- primary document on sec.gov
    sha256        text NOT NULL,                       -- of the complete raw submission, at first read
    n_chars       integer,                             -- length of the extracted text
    mentions_dividend boolean NOT NULL,
    fetched_at    timestamptz NOT NULL,
    raw_bytes     integer,
    raw_verified  boolean,                             -- archive re-hashed equal to sha256 (NULL = not checked)
    archived_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_filings_issuer ON filings (issuer_id, accepted_at);

-- Per-share facts from the issuer's XBRL (SEC company facts API). Raw, as reported, one row per fact
-- per filing that reported it; the same period re-reported later is a separate row (restatements).
CREATE TABLE xbrl_facts (
    fact_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    concept       text NOT NULL,
    unit          text NOT NULL,                       -- USD/shares; a few filers tag 'pure' by mistake (kept, filtered on read)
    period_start  date,
    period_end    date NOT NULL,
    value         numeric(20, 6) NOT NULL,
    form          text,
    filed         date NOT NULL,
    accession     text NOT NULL,                       -- the 10-Q / 10-K that reported it (not necessarily in `filings`)
    loaded_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (issuer_id, concept, unit, period_start, period_end, accession)
);

-- ============================================================================ facts

-- One dividend fact read out of the evidence. Written once, never changed except to mark it
-- superseded when a newer version of the same extractor re-reads the same filing.
CREATE TABLE statements (
    statement_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    method        text NOT NULL CHECK (method IN ('rule', 'llm', 'xbrl')),
    accession     text REFERENCES filings,             -- the filing it was read from (rule, llm)
    fact_id       bigint REFERENCES xbrl_facts,        -- or the XBRL fact it came from (xbrl)
    extractor     text NOT NULL,                       -- rules@<hash of rules.py>, llm@<model>, xbrl@companyfacts
    ordinal       integer NOT NULL,                    -- position within (source, extractor): the stable natural key
    code_version  text,                                -- git commit of the code that ran
    known_at      timestamptz NOT NULL,                -- when the market could know it: the source's acceptance time
    dividend_type text NOT NULL CHECK (dividend_type IN ('regular', 'special', 'variable', 'unknown')),
    slot          text CHECK (slot IN ('interim', 'final')),
    status        text NOT NULL CHECK (status IN ('declared', 'proposed', 'approved', 'cancelled', 'suspended',
                                                  'company_forecast', 'mention')),
    amount        numeric(18, 6) CHECK (amount >= 0),
    currency      text CHECK (currency ~ '^[A-Z]{3}$'),
    unit          text CHECK (unit IN ('per_share', 'per_ads')),
    ex_date       date,
    record_date   date,
    pay_date      date,
    period_start  date,                                -- XBRL statements describe a fiscal period, not a dated event
    period_end    date,
    quote         text,                                -- the words it was read from (verbatim for rule/llm)
    context       text,                                -- ~1,500 characters around the quote, so the source can be shown without the archive
    grounded      boolean,                             -- quote found in the filing text; NULL = not applicable (xbrl)
    superseded_at timestamptz,                         -- a newer extractor version re-read this source
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((method = 'xbrl') = (fact_id IS NOT NULL)),
    CHECK ((method = 'xbrl') = (accession IS NULL))
);
CREATE UNIQUE INDEX ux_statements_doc ON statements (accession, extractor, ordinal) WHERE accession IS NOT NULL;
CREATE UNIQUE INDEX ux_statements_xbrl ON statements (fact_id, extractor) WHERE fact_id IS NOT NULL;
CREATE INDEX ix_statements_issuer ON statements (issuer_id, known_at);

-- Which extractor version has read which filing (including reads that found nothing), so a
-- re-run only reads what that version has not read yet.
CREATE TABLE extractions (
    accession     text NOT NULL REFERENCES filings,
    extractor     text NOT NULL,
    n_statements  integer NOT NULL,
    run_id        bigint,
    extracted_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (accession, extractor)
);

-- ============================================================================ identity

-- One row per dividend, created the first time it is identified and kept for life. The columns
-- after `issuer_id` are a CACHE of the fold of its event_versions (see matcher.fold): updated in the
-- same transaction as each new version, and always reproducible from them.
CREATE TABLE events (
    event_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    dividend_type text NOT NULL CHECK (dividend_type IN ('regular', 'special', 'variable', 'unknown')),
    slot          text CHECK (slot IN ('interim', 'final')),
    status        text NOT NULL CHECK (status IN ('company_forecast', 'proposed', 'declared', 'cancelled', 'merged')),
    amount        numeric(18, 6),
    currency      text,
    unit          text,
    ex_date       date,
    ex_date_derived boolean NOT NULL DEFAULT false,    -- computed from the record date by the market's rule
    record_date   date,
    pay_date      date,
    first_known_at timestamptz NOT NULL,
    last_known_at timestamptz NOT NULL,
    n_versions    integer NOT NULL,
    merged_into   bigint REFERENCES events,            -- set by a reviewer's merge; the id stays resolvable forever
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'merged') = (merged_into IS NOT NULL))
);
CREATE INDEX ix_events_issuer ON events (issuer_id);

-- Every statement linked to an event, in the order it was linked. A statement is ACTIVE on at most one
-- event at a time; a retraction is a later row for the same statement with change 'retracted', after
-- which a reviewer may link it elsewhere. (Enforced by the matcher, which retracts before relinking:
-- a plain UNIQUE index can't express "unique among links not later retracted".)
CREATE TABLE event_versions (
    event_id      bigint NOT NULL REFERENCES events,
    seq           integer NOT NULL,                    -- 1, 2, 3 ... in the order linked (recorded time)
    statement_id  bigint NOT NULL REFERENCES statements,
    known_at      timestamptz NOT NULL,                -- copied from the statement: when it became public
    change        text NOT NULL CHECK (change IN ('new', 'confirmed', 'amended', 'proposed', 'approved',
                                                  'company_forecast', 'cancelled', 'suspended', 'xbrl_confirms',
                                                  'xbrl_differs', 'restated_for_split', 'retracted')),
    amount_changed boolean NOT NULL DEFAULT false,
    match_rule    text NOT NULL,                       -- how the link was made (see matcher.py)
    match_score   numeric(4, 3),
    linked_by     text NOT NULL CHECK (linked_by IN ('auto', 'human')),
    run_id        bigint,
    recorded_at   timestamptz NOT NULL DEFAULT clock_timestamp(),   -- real time of writing (now() is the transaction start)
    PRIMARY KEY (event_id, seq)
);
CREATE INDEX ix_versions_statement ON event_versions (statement_id);

-- Issuer-level dividend policy actions (a suspension of the whole programme). Not a dividend, so not an event.
CREATE TABLE policy_actions (
    policy_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    action        text NOT NULL CHECK (action IN ('suspended')),
    first_known_at timestamptz NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE policy_versions (
    policy_id     bigint NOT NULL REFERENCES policy_actions,
    statement_id  bigint NOT NULL UNIQUE REFERENCES statements,
    known_at      timestamptz NOT NULL,
    run_id        bigint,
    recorded_at   timestamptz NOT NULL DEFAULT clock_timestamp(),   -- real time of writing (now() is the transaction start)
    PRIMARY KEY (policy_id, statement_id)
);

-- What the matcher did with each statement, once. A statement with no row here has not been
-- processed yet: that is how a run knows what is new. Later human decisions are added in
-- review_decisions; this row is never rewritten.
CREATE TABLE match_log (
    statement_id  bigint PRIMARY KEY REFERENCES statements,
    outcome       text NOT NULL CHECK (outcome IN ('linked', 'created', 'policy', 'review', 'historical', 'ignored')),
    event_id      bigint REFERENCES events,
    rule          text NOT NULL,
    score         numeric(4, 3),
    detail        jsonb NOT NULL DEFAULT '{}',          -- the evidence for the choice: window used, candidates seen
    run_id        bigint,
    decided_at    timestamptz NOT NULL DEFAULT now()
);

-- ============================================================================ people (human in the loop)

CREATE TABLE review_items (
    review_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind          text NOT NULL CHECK (kind IN ('extraction', 'match')),
    issuer_id     bigint NOT NULL REFERENCES issuers,
    accession     text REFERENCES filings,
    reason_code   text NOT NULL,                       -- e.g. llm_found_extra, ambiguous_candidates, closed_event_conflict
    detail        text NOT NULL,                       -- one plain-English sentence with the numbers
    run_id        bigint,
    created_at    timestamptz NOT NULL DEFAULT now(),
    superseded_at timestamptz                          -- the statements it was about were superseded by a re-read
);
CREATE TABLE review_item_statements (
    review_id     bigint NOT NULL REFERENCES review_items,
    statement_id  bigint NOT NULL REFERENCES statements,
    role          text NOT NULL CHECK (role IN ('rule', 'llm', 'subject')),
    PRIMARY KEY (review_id, statement_id)
);
CREATE TABLE review_item_candidates (
    review_id     bigint NOT NULL REFERENCES review_items,
    event_id      bigint NOT NULL REFERENCES events,
    score         numeric(4, 3),
    why           text,
    PRIMARY KEY (review_id, event_id)
);
-- Decisions are appended; the latest one for an item is the one in force (a mistake is fixed by
-- deciding again, and both stay on record).
CREATE TABLE review_decisions (
    decision_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_id     bigint NOT NULL REFERENCES review_items,
    decision      text NOT NULL CHECK (decision IN ('accept_rule', 'accept_llm', 'reject_both',
                                                    'link', 'new_event', 'ignore')),
    target_event_id bigint REFERENCES events,
    note          text,
    decided_at    timestamptz NOT NULL DEFAULT now(),
    applied_at    timestamptz,                         -- when the matcher acted on it
    CHECK ((decision = 'link') = (target_event_id IS NOT NULL))
);

-- ============================================================================ derived (stamped with a run)

CREATE TABLE runs (
    run_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    step          text NOT NULL,                       -- ingest, xbrl, llm, match, checks, predict, ...
    code_version  text,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    status        text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'ok', 'failed')),
    summary       jsonb NOT NULL DEFAULT '{}'
);
ALTER TABLE event_versions ADD FOREIGN KEY (run_id) REFERENCES runs;
ALTER TABLE policy_versions ADD FOREIGN KEY (run_id) REFERENCES runs;
ALTER TABLE match_log ADD FOREIGN KEY (run_id) REFERENCES runs;
ALTER TABLE review_items ADD FOREIGN KEY (run_id) REFERENCES runs;
ALTER TABLE extractions ADD FOREIGN KEY (run_id) REFERENCES runs;

CREATE TABLE check_results (
    run_id        bigint NOT NULL REFERENCES runs,
    issuer_id     bigint NOT NULL REFERENCES issuers,
    event_id      bigint REFERENCES events,
    check_name    text NOT NULL,
    result        text NOT NULL CHECK (result IN ('pass', 'warn', 'fail', 'info')),
    detail        text NOT NULL
);
CREATE INDEX ix_checks_run ON check_results (run_id, issuer_id);

CREATE TABLE risk_signals (
    accession     text NOT NULL REFERENCES filings,
    signal        text NOT NULL,
    lexicon_version text NOT NULL,
    weight        integer NOT NULL,
    quote         text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (accession, signal, lexicon_version)
);

CREATE TABLE risk_scores (
    run_id        bigint NOT NULL REFERENCES runs,
    mode          text NOT NULL CHECK (mode IN ('live', 'backtest')),
    issuer_id     bigint NOT NULL REFERENCES issuers,
    as_of         date NOT NULL,
    score         integer NOT NULL,
    level         text NOT NULL CHECK (level IN ('low', 'elevated', 'high')),
    details       jsonb NOT NULL,
    adverse_12m   boolean,                             -- backtest label: a cut, cancellation or suspension within a year
    adverse_detail text,
    PRIMARY KEY (run_id, mode, issuer_id, as_of)
);

-- A projection is written once and never changed. Its score lives in projection_scores, so the
-- ledger can prove the original prediction was not touched after the fact.
CREATE TABLE projections (
    projection_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id        bigint NOT NULL REFERENCES runs,
    mode          text NOT NULL CHECK (mode IN ('live', 'backtest')),
    issuer_id     bigint NOT NULL REFERENCES issuers,
    series        text NOT NULL CHECK (series IN ('regular', 'variable')),
    made_at       date NOT NULL,                       -- only what was public on this date was used
    base_anchor   date NOT NULL,                       -- latest dividend date known at made_at; horizon k = k-th after it
    horizon       integer NOT NULL CHECK (horizon BETWEEN 1 AND 12),
    model         text NOT NULL,
    chosen        boolean NOT NULL,
    amount        numeric(18, 6),
    amount_lo     numeric(18, 6),
    amount_hi     numeric(18, 6),
    currency      text,
    anchor_type   text CHECK (anchor_type IN ('pay', 'record')),
    anchor_date   date,
    anchor_lo     date,
    anchor_hi     date,
    record_date   date,
    ex_date       date,
    announce_date date,
    why           jsonb NOT NULL,
    sources       jsonb NOT NULL,
    code_version  text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
-- one live forecast per company, series, horizon and model per day: a second run that day adds nothing
CREATE UNIQUE INDEX ux_projections_live ON projections (issuer_id, series, made_at, horizon, model) WHERE mode = 'live';
CREATE INDEX ix_projections_run ON projections (run_id, mode, issuer_id);

CREATE TABLE projection_scores (
    projection_id bigint NOT NULL REFERENCES projections,
    run_id        bigint NOT NULL REFERENCES runs,
    outcome       text NOT NULL CHECK (outcome IN ('scored', 'cancelled', 'suspended')),
    actual_event_id bigint REFERENCES events,          -- the dividend it turned out to be (permanent id)
    actual_amount numeric(18, 6),
    actual_anchor date,
    actual_status text,
    ape           double precision,                    -- absolute % error of the amount
    days_err      integer,
    amount_in_range boolean,
    date_in_range boolean,
    scored_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (projection_id, run_id)
);

-- Headline metrics of each predict run, kept so improvements (or regressions) stay visible.
CREATE TABLE eval_summaries (
    run_id        bigint PRIMARY KEY REFERENCES runs,
    summary       jsonb NOT NULL
);

-- ============================================================================ read views
-- The API reads through these: they join the handle (ticker) back on and derive what is a function
-- of time rather than a stored fact ("paid" = declared and the pay date has passed).

CREATE VIEW v_issuers AS
SELECT i.*, s.ticker, s.figi, s.composite_figi, s.share_class_figi, s.security_type
FROM issuers i JOIN securities s ON s.issuer_id = i.issuer_id AND s.is_primary;

-- cumulative split factor after a date: divide a per-share amount dated d by this to restate it today
CREATE FUNCTION split_factor(p_issuer bigint, p_when date) RETURNS numeric LANGUAGE sql STABLE AS $$
    SELECT COALESCE(EXP(SUM(LN(ratio))), 1)::numeric FROM splits WHERE issuer_id = p_issuer AND effective_date > p_when
$$;

CREATE VIEW v_events AS
SELECT e.event_id AS id, e.event_id, e.issuer_id, i.ticker, i.market,
       COALESCE(e.slot, e.dividend_type) AS kind, e.dividend_type, e.slot,
       CASE WHEN e.status = 'declared' AND e.pay_date < CURRENT_DATE THEN 'paid'
            WHEN e.status = 'company_forecast' THEN 'forecast'
            ELSE e.status END AS status,
       e.amount, e.currency, e.unit, e.ex_date, e.ex_date_derived, e.record_date, e.pay_date,
       e.first_known_at, (e.first_known_at AT TIME ZONE 'America/New_York')::date AS first_seen,
       (e.last_known_at AT TIME ZONE 'America/New_York')::date AS last_changed,
       e.n_versions, e.merged_into,
       ROUND(e.amount / split_factor(e.issuer_id, COALESCE(e.ex_date, e.pay_date,
             (e.first_known_at AT TIME ZONE 'America/New_York')::date)), 6) AS split_adj_amount
FROM events e JOIN v_issuers i USING (issuer_id)
WHERE e.status <> 'merged';

CREATE VIEW v_versions AS
SELECT v.event_id, v.seq, v.statement_id, v.known_at AS known_at_ts,
       (v.known_at AT TIME ZONE 'America/New_York')::date AS known_at,
       CASE v.change WHEN 'xbrl_confirms' THEN 'xbrl confirms' WHEN 'xbrl_differs' THEN 'xbrl differs'
                     WHEN 'company_forecast' THEN 'forecast' ELSE v.change END
       || CASE WHEN v.amount_changed AND v.change IN ('proposed', 'approved', 'company_forecast') THEN ' (amount changed)' ELSE '' END AS change,
       v.change AS change_type, v.amount_changed, v.match_rule, v.match_score, v.linked_by, v.recorded_at
FROM event_versions v;

CREATE VIEW v_statements AS
SELECT s.*, s.statement_id AS id, i.ticker,
       COALESCE(s.slot, s.dividend_type) AS kind,
       CASE s.status WHEN 'company_forecast' THEN 'forecast' ELSE s.status END AS status_label,
       (s.known_at AT TIME ZONE 'America/New_York')::date AS filing_date
FROM statements s JOIN v_issuers i USING (issuer_id);

-- the latest check run that covered each issuer
CREATE VIEW v_checks AS
SELECT c.*, i.ticker FROM check_results c JOIN v_issuers i USING (issuer_id)
WHERE c.run_id = (SELECT MAX(run_id) FROM check_results c2 WHERE c2.issuer_id = c.issuer_id);
