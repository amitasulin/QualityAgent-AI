-- Migration: revoke issued tokens when the password changes or the user signs
-- out everywhere. Safe to run more than once.

ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0;
