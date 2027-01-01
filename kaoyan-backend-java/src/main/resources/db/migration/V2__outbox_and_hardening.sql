-- V2__outbox_and_hardening.sql
-- Adds transactional outbox_events so ticket transitions never silently drop Redis Stream messages.

CREATE TABLE outbox_events (
    id             BIGINT PRIMARY KEY AUTO_INCREMENT,
    stream_key     VARCHAR(64)  NOT NULL,
    payload_json   JSON         NOT NULL,
    status         ENUM('PENDING','SENT','DEAD') NOT NULL DEFAULT 'PENDING',
    attempts       INT          NOT NULL DEFAULT 0,
    next_retry_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    last_error     VARCHAR(255) NULL,
    created_at     DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    sent_at        DATETIME(3)  NULL,
    KEY idx_outbox_pending (status, next_retry_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
