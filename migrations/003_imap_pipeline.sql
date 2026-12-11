-- Applied automatically by initialize_schema; do not run twice manually.
ALTER TABLE imap_migrations ADD COLUMN phase VARCHAR(16) NOT NULL DEFAULT 'DOWNLOAD';
ALTER TABLE imap_migrations ADD COLUMN download_ready_at DATETIME;
