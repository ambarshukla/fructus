-- 006: a reading counts on an event unless its LAST version there is a retraction (decision D-032). Until now any
-- retraction was final, so an XBRL total moved off an event and later moved back counted nowhere. Same view as 005
-- except `r.seq > v.seq`: only a retraction AFTER a link takes it out of force.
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
                                  AND r.statement_id = v.statement_id AND r.change = 'retracted'
                                  AND r.seq > v.seq))
            THEN (SELECT s.period_end FROM event_versions v JOIN statements s USING (statement_id)
                  WHERE v.event_id = e.event_id AND v.seq = 1 AND s.method = 'xbrl')
       END AS quarter_end
FROM events e JOIN v_issuers i USING (issuer_id)
WHERE e.status NOT IN ('merged', 'withdrawn');
