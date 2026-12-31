-- Sales OS MVP-3 assist rollout, migration 004: response tracks the executor
-- send lifecycle (send_key, receipt, reconcile flag), followup carries attempt
-- bookkeeping for the follow-up loop, and alert_outbox grows retry counters.

ALTER TABLE response ADD COLUMN send_key TEXT;
ALTER TABLE response ADD COLUMN send_mode TEXT;
ALTER TABLE response ADD COLUMN receipt TEXT;
ALTER TABLE response ADD COLUMN last_attempt_at TEXT;
ALTER TABLE response ADD COLUMN reconcile_required INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX idx_response_send_key ON response (send_key) WHERE send_key IS NOT NULL;

CREATE INDEX idx_response_status ON response (status);

ALTER TABLE followup ADD COLUMN kind TEXT;
ALTER TABLE followup ADD COLUMN attempt_no INTEGER NOT NULL DEFAULT 1;
ALTER TABLE followup ADD COLUMN sent_at TEXT;
ALTER TABLE followup ADD COLUMN updated_at TEXT;

CREATE INDEX idx_followup_status_due ON followup (status, due_at);

ALTER TABLE alert_outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE alert_outbox ADD COLUMN last_error TEXT;
ALTER TABLE alert_outbox ADD COLUMN updated_at TEXT;

CREATE INDEX idx_alert_outbox_status ON alert_outbox (status, id);
