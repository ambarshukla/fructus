-- 002: readings that a newer extractor version no longer produces stop counting (decision D-023).
--
-- A statement superseded by a re-read stays on record, linked where it was. If the new reading has an
-- identical statement, that one is carried to the same event. If not, the old reading simply stops
-- counting: an event's state is folded from its IN-FORCE readings only (not superseded, not retracted).
-- An event left with no reading in force is WITHDRAWN: kept, with its id and history, but no longer shown.

ALTER TABLE events DROP CONSTRAINT events_status_check;
ALTER TABLE events ADD CONSTRAINT events_status_check
    CHECK (status IN ('company_forecast', 'proposed', 'declared', 'cancelled', 'merged', 'withdrawn'));

ALTER TABLE policy_actions ADD COLUMN withdrawn_at timestamptz;   -- every statement behind it was superseded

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
             (e.first_known_at AT TIME ZONE 'America/New_York')::date)), 6) AS split_adj_amount
FROM events e JOIN v_issuers i USING (issuer_id)
WHERE e.status NOT IN ('merged', 'withdrawn');
