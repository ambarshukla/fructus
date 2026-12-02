-- 004: a company's checks are those of the latest check run that COVERED it, even when that run found
-- nothing to say about it. The old view took the latest run that WROTE a row for the company, so a company
-- whose last results all went away (Boeing, once its preferred-stock "dividends" were withdrawn) kept
-- showing the previous run's results. A checks run records what it covered in summary.tickers
-- ("all", or a list of tickers for a run after a review decision).
CREATE OR REPLACE VIEW v_checks AS
SELECT c.*, i.ticker FROM check_results c JOIN v_issuers i USING (issuer_id)
WHERE c.run_id = (SELECT MAX(r.run_id) FROM runs r
                  WHERE r.step = 'checks' AND r.status = 'ok'
                    AND (r.summary->>'tickers' = 'all' OR r.summary->'tickers' ? i.ticker));
