"""SQLite storage. One file, safe for the API to read while the pipeline writes (WAL mode).

Layers, from raw to derived:
  filings     one row per SEC filing scanned (the evidence; raw text cached on disk with its SHA-256)
  statements  dividend facts read out of a filing, by method ('rule' or 'llm'), with the quote they came from
  events      one row per dividend (company + kind + pay/record date), the resolved view
  versions    every statement that touched an event, in filing order: the event's history
  checks      data-quality results per event
  review      human-in-the-loop queue: statements where rule and LLM disagree, or grounding failed
  forecasts   point-in-time baseline forecasts per event and horizon
  xbrl        per-share dividends declared, from the issuer's own XBRL financial data (US only)
"""

from __future__ import annotations

import sqlite3

from .settings import DATA_DIR, DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS filings (
    accession     TEXT PRIMARY KEY,
    ticker        TEXT NOT NULL,
    cik           INTEGER NOT NULL,
    form          TEXT NOT NULL,
    filing_date   TEXT NOT NULL,
    accepted_at   TEXT,
    title         TEXT,
    url           TEXT NOT NULL,
    sha256        TEXT,
    n_chars       INTEGER,
    mentions_dividend INTEGER,
    fetched_at    TEXT
);
CREATE INDEX IF NOT EXISTS ix_filings_ticker ON filings(ticker, filing_date);

CREATE TABLE IF NOT EXISTS statements (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    accession     TEXT NOT NULL REFERENCES filings(accession),
    ticker        TEXT NOT NULL,
    method        TEXT NOT NULL,          -- rule | llm
    kind          TEXT,                   -- regular | special | variable | interim | final | unknown
    status        TEXT,                   -- declared | proposed | approved | cancelled | suspended | forecast | mention
    amount        REAL,
    currency      TEXT,
    unit          TEXT,                   -- per_share | per_ads
    ex_date       TEXT,
    record_date   TEXT,
    pay_date      TEXT,
    quote         TEXT,
    grounded      INTEGER,                -- quote found verbatim (normalised) in the source text
    confidence    REAL
);
CREATE INDEX IF NOT EXISTS ix_statements_acc ON statements(accession, method);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker        TEXT NOT NULL,
    market        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL,          -- current lifecycle state
    amount        REAL,
    currency      TEXT,
    unit          TEXT,
    ex_date       TEXT,
    ex_date_derived INTEGER,
    record_date   TEXT,
    pay_date      TEXT,
    first_seen    TEXT,                   -- filing date of the first statement (knowledge time)
    last_changed  TEXT,
    n_versions    INTEGER,
    split_adj_amount REAL                 -- amount restated to today's share count
);
CREATE INDEX IF NOT EXISTS ix_events_ticker ON events(ticker);

CREATE TABLE IF NOT EXISTS versions (
    event_id      INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    statement_id  INTEGER NOT NULL,
    known_at      TEXT NOT NULL,          -- filing date: when this became public
    change        TEXT NOT NULL,          -- new | confirmed | amended | cancelled | suspended | forecast | proposed | approved
    PRIMARY KEY (event_id, seq)
);

CREATE TABLE IF NOT EXISTS checks (
    event_id      INTEGER,
    ticker        TEXT,
    check_name    TEXT NOT NULL,
    result        TEXT NOT NULL,          -- pass | fail | warn | info
    detail        TEXT
);

CREATE TABLE IF NOT EXISTS review (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    accession     TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    rule_ids      TEXT,                   -- comma-separated statement ids
    llm_ids       TEXT,
    decision      TEXT,                   -- NULL (open) | accept_rule | accept_llm | reject_both
    decided_at    TEXT,
    note          TEXT
);

CREATE TABLE IF NOT EXISTS forecasts (
    event_id      INTEGER NOT NULL,
    ticker        TEXT NOT NULL,
    model         TEXT NOT NULL,
    made_at       TEXT NOT NULL,          -- knowledge time: only data public on this date was used
    horizon       INTEGER NOT NULL,       -- how many dividends ahead
    predicted     REAL,
    actual        REAL,
    abs_pct_error REAL
);

CREATE TABLE IF NOT EXISTS xbrl (
    ticker        TEXT NOT NULL,
    concept       TEXT NOT NULL,
    period_start  TEXT,
    period_end    TEXT NOT NULL,
    value         REAL NOT NULL,
    unit          TEXT,
    form          TEXT,
    filed         TEXT,
    accession     TEXT
);

-- predictions: live projections (a ledger that is never deleted) and walk-forward backtest rows
CREATE TABLE IF NOT EXISTS projections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL,
    mode          TEXT NOT NULL,          -- live | backtest
    code_version  TEXT,
    ticker        TEXT NOT NULL,
    market        TEXT NOT NULL,
    cls           TEXT NOT NULL,          -- regular | variable
    made_at       TEXT NOT NULL,          -- knowledge time: only data public on this date was used
    base_anchor   TEXT NOT NULL,          -- latest known dividend date at made_at; horizon k = k-th dividend after it
    horizon       INTEGER NOT NULL,
    model         TEXT NOT NULL,
    chosen        INTEGER NOT NULL,       -- 1 = the model fructus picks for this company and horizon
    amount        REAL, amount_lo REAL, amount_hi REAL, currency TEXT,
    anchor_type   TEXT,                   -- pay | record
    anchor_date   TEXT, anchor_lo TEXT, anchor_hi TEXT,
    record_date   TEXT, ex_date TEXT, announce_date TEXT,
    why           TEXT,                   -- JSON list of plain-English reasons
    sources       TEXT,                   -- JSON list of {label, accession, statement_id, url}
    actual_amount REAL, actual_anchor TEXT, actual_status TEXT, actual_ref TEXT,
    ape           REAL, days_err INTEGER, amount_in_range INTEGER, date_in_range INTEGER,
    outcome       TEXT                    -- open | scored | cancelled | suspended
);
CREATE INDEX IF NOT EXISTS ix_proj ON projections(mode, ticker, made_at);

CREATE TABLE IF NOT EXISTS risk_signals (
    accession     TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    filing_date   TEXT NOT NULL,
    signal        TEXT NOT NULL,
    weight        INTEGER NOT NULL,
    quote         TEXT
);

CREATE TABLE IF NOT EXISTS risk_scores (
    run_id        INTEGER NOT NULL,
    mode          TEXT NOT NULL,          -- live | backtest
    ticker        TEXT NOT NULL,
    as_of         TEXT NOT NULL,
    score         INTEGER NOT NULL,
    level         TEXT NOT NULL,          -- low | elevated | high
    details       TEXT,                   -- JSON list of {signal, weight, why, source}
    adverse_12m   INTEGER,                -- backtest label: a cut / cancellation / suspension within 365 days
    adverse_detail TEXT
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at        TEXT NOT NULL,
    code_version  TEXT,
    summary       TEXT                    -- JSON: headline backtest metrics, kept so improvements are visible over time
);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    step          TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    detail        TEXT
);
"""


MIGRATIONS = [
    # XBRL-sourced statements describe a fiscal period, not a dated event
    "ALTER TABLE statements ADD COLUMN period_start TEXT",
    "ALTER TABLE statements ADD COLUMN period_end TEXT",
    # provenance: which code produced a statement, and the archived raw submission behind each filing
    "ALTER TABLE statements ADD COLUMN extractor TEXT",
    "ALTER TABLE filings ADD COLUMN raw_bytes INTEGER",
    "ALTER TABLE filings ADD COLUMN raw_verified INTEGER",   # 1 = archive hash equals the hash recorded at first read
    "ALTER TABLE filings ADD COLUMN archived_at TEXT",
]


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=120)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    for m in MIGRATIONS:
        try:
            con.execute(m)
        except sqlite3.OperationalError:
            pass  # already applied
    return con


def rows(con: sqlite3.Connection, sql: str, params: tuple | dict = ()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, params).fetchall()]
