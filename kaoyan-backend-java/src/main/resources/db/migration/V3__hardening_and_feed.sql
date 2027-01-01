-- V3__hardening_and_feed.sql
-- Non-breaking Expand migration addressing KY-SEP-P3 audit findings:
-- 1) Add index on tickets(updated_at DESC) to eliminate filesort on default admin list.
-- 2) Add nullable bonus_ask_day on user_limits so survey rewards never permanently lock VIP baseline after downgrade.
-- 3) Add nullable idem_key unique column on feed_items so personal notifications never collide on uk_feed_idem.

ALTER TABLE tickets
    ADD INDEX idx_tickets_updated (updated_at DESC);

ALTER TABLE user_limits
    ADD COLUMN bonus_ask_day INT NOT NULL DEFAULT 0 AFTER ask_per_day;

ALTER TABLE feed_items
    ADD COLUMN idem_key VARCHAR(128) NULL AFTER release_name,
    ADD UNIQUE KEY uk_feed_idem_key (idem_key);
