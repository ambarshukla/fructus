-- 007: a company can be retired from the site without deleting anything (decision D-038). Its filings, readings and
-- events stay in the tables, append-only as ever; v_issuers leaves it out, and every page and pipeline step reads
-- companies through v_issuers (v_events joins it), so a retired company disappears everywhere at once and comes back
-- by clearing retired_at. Set by the reference step from companies.yaml (`retired: <reason>`).
ALTER TABLE issuers ADD COLUMN retired_at timestamptz;

-- the columns are listed rather than i.*: the new column must not move the view's existing columns
CREATE OR REPLACE VIEW v_issuers AS
SELECT i.issuer_id, i.cik, i.name, i.market, i.filer_form, i.look_for, i.windows, i.match_window_days, i.created_at,
       i.updated_at, s.ticker, s.figi, s.composite_figi, s.share_class_figi, s.security_type
FROM issuers i JOIN securities s ON s.issuer_id = i.issuer_id AND s.is_primary
WHERE i.retired_at IS NULL;
