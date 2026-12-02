-- 005: an event that only XBRL describes is a quarter's total, with no dates. Its "first seen" is the filing that
-- reported it, which can be a YEAR later when the first report was a prior-year comparative (AT&T's Q1 2025 total
-- was first tagged in the Q1 2026 10-Q). Ordering such events by first seen put them in the wrong year, where they
-- looked like duplicates. `quarter_end` is the end of the fiscal quarter the total covers, so pages and checks can
-- place it; NULL for any event that filing text describes (decision D-028).
CREATE OR REPLACE VIEW v_events AS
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
             (e.first_known_at AT TIME ZONE 'America/New_York')::date)), 6) AS split_adj_amount,
       CASE WHEN NOT EXISTS (
                SELECT 1 FROM event_versions v JOIN statements s USING (statement_id)
                WHERE v.event_id = e.event_id AND s.method <> 'xbrl' AND s.superseded_at IS NULL AND v.change <> 'retracted'
                  AND NOT EXISTS (SELECT 1 FROM event_versions r WHERE r.event_id = v.event_id
                                  AND r.statement_id = v.statement_id AND r.change = 'retracted'))
            THEN (SELECT s.period_end FROM event_versions v JOIN statements s USING (statement_id)
                  WHERE v.event_id = e.event_id AND v.seq = 1 AND s.method = 'xbrl')
       END AS quarter_end
FROM events e JOIN v_issuers i USING (issuer_id)
WHERE e.status NOT IN ('merged', 'withdrawn');
