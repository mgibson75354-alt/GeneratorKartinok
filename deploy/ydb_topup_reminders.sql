-- Apply once to the existing Image Generator database before enabling the timer.
ALTER TABLE igk_topups ADD COLUMN reminder_state Utf8;
