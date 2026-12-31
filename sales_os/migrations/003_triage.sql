-- Sales OS deterministic triage, migration 003: assessment gains sendability /
-- priority / fit_axes (plus first_stage / risks for later agent assessments),
-- listing caches the latest triage result, proposal keeps agent assumptions
-- and proof references, and the job queue gets a (kind, status) index.

ALTER TABLE assessment ADD COLUMN sendability TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE assessment ADD COLUMN priority INTEGER;
ALTER TABLE assessment ADD COLUMN fit_axes TEXT;
ALTER TABLE assessment ADD COLUMN first_stage TEXT;
ALTER TABLE assessment ADD COLUMN risks TEXT;

ALTER TABLE listing ADD COLUMN fit REAL;
ALTER TABLE listing ADD COLUMN sendability TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE listing ADD COLUMN priority INTEGER;

ALTER TABLE proposal ADD COLUMN assumptions TEXT;
ALTER TABLE proposal ADD COLUMN proof_ids TEXT;

CREATE INDEX idx_job_kind_status ON job (kind, status);
