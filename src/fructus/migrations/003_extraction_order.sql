-- 003: two readings of one filing written in the same transaction must still have an order, because the
-- matcher supersedes the older one (D-023). now() is the transaction's start time; clock_timestamp() is
-- the time each row is actually written.
ALTER TABLE extractions ALTER COLUMN extracted_at SET DEFAULT clock_timestamp();
