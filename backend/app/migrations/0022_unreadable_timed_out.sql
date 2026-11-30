-- A probe that only timed out is no verdict on the file; the scanner retries those after a while
-- (issue #30). Flagged exactly, instead of matching the reason's text (Sentry N1 on #31).
ALTER TABLE unreadable_files ADD COLUMN timed_out boolean NOT NULL DEFAULT false;
UPDATE unreadable_files SET timed_out = true WHERE starts_with(reason, 'ffprobe timed out');
