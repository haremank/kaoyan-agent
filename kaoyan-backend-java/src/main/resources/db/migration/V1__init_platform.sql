-- V1__init_platform.sql
-- Kaoyan SaaS Platform Control Plane (MySQL 8.0 InnoDB, utf8mb4)
-- Aligned with kaoyan-agent runtime.db (SCHEMA_VERSION=9) & ops.db without double-entry bookkeeping.

-- ===================== Domain A: Identity, Invites & Audit =====================

CREATE TABLE users (
    id              BIGINT PRIMARY KEY AUTO_INCREMENT,
    username        VARCHAR(32)  NOT NULL,
    username_key    VARCHAR(32)  NOT NULL,
    password_hash   VARCHAR(255) NOT NULL COMMENT 'Argon2id compatible with Python auth.py (m=19456,t=2,p=1)',
    role            ENUM('USER','VIP','OPS','SUPER_ADMIN') NOT NULL DEFAULT 'USER',
    status          ENUM('ACTIVE','DISABLED') NOT NULL DEFAULT 'ACTIVE',
    token_version   INT          NOT NULL DEFAULT 1,
    invited_by      VARCHAR(64)  NULL,
    email           VARCHAR(254) NULL,
    email_verified  TINYINT(1)   NOT NULL DEFAULT 0,
    verified_email  VARCHAR(254) AS (IF(email_verified = 1, email, NULL)) STORED,
    vip_expires_at  DATETIME(3)  NULL,
    last_login_at   DATETIME(3)  NULL,
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_users_username_key (username_key),
    UNIQUE KEY uk_users_verified_email (verified_email),
    KEY idx_users_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE invite_codes (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    code_hash   VARCHAR(64)  NOT NULL,
    code_plain  VARCHAR(64)  NULL COMMENT 'Optional display copy for Tailscale-only admin console',
    code_hint   VARCHAR(16)  NULL,
    note        VARCHAR(200) NULL,
    grant_tier  ENUM('USER','VIP') NOT NULL DEFAULT 'USER',
    grant_days  INT          NOT NULL DEFAULT 0,
    max_uses    INT          NOT NULL DEFAULT 1,
    used_count  INT          NOT NULL DEFAULT 0,
    expires_at  DATETIME(3)  NULL,
    active      TINYINT(1)   NOT NULL DEFAULT 1,
    created_by  VARCHAR(64)  NULL,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_invite_code_hash (code_hash),
    KEY idx_invite_active (active, expires_at),
    CONSTRAINT chk_invite_uses CHECK (used_count >= 0 AND used_count <= max_uses)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE invite_redemptions (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    code_hash   VARCHAR(64) NOT NULL,
    user_id     BIGINT      NOT NULL,
    username    VARCHAR(32) NOT NULL,
    idem_key    VARCHAR(128) NULL,
    redeemed_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_redemption_code_user (code_hash, user_id),
    UNIQUE KEY uk_redemption_idem (idem_key),
    KEY idx_redemption_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE admin_audit (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    actor       VARCHAR(64)  NULL,
    action      VARCHAR(64)  NOT NULL,
    target      VARCHAR(128) NULL,
    detail      VARCHAR(500) NULL,
    request_id  VARCHAR(64)  NULL,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_audit_ts (created_at DESC),
    KEY idx_audit_action (action, created_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ===================== Domain B: Quota, Campaigns & Rollups =====================

CREATE TABLE tier_limits (
    tier         VARCHAR(16) PRIMARY KEY,
    ask_per_min  INT         NOT NULL,
    ask_per_day  INT         NOT NULL,
    updated_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE user_limits (
    user_id      BIGINT PRIMARY KEY,
    ask_per_min  INT         NULL,
    ask_per_day  INT         NULL,
    updated_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE app_settings (
    setting_key  VARCHAR(64)  PRIMARY KEY,
    setting_val  VARCHAR(512) NOT NULL,
    updated_at   DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE campaigns (
    campaign_id     VARCHAR(64) PRIMARY KEY,
    title           VARCHAR(128) NOT NULL,
    status          ENUM('ACTIVE','PAUSED','ENDED') NOT NULL DEFAULT 'ACTIVE',
    reward_ask_day  INT          NOT NULL DEFAULT 30,
    starts_at       DATETIME(3)  NULL,
    ends_at         DATETIME(3)  NULL,
    created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE survey_responses (
    id              BIGINT PRIMARY KEY AUTO_INCREMENT,
    campaign_id     VARCHAR(64) NOT NULL,
    owner           VARCHAR(80) NOT NULL COMMENT 'u:<username> or g:<device_id>',
    payload_json    JSON        NOT NULL,
    reward_granted  TINYINT(1)  NOT NULL DEFAULT 0,
    reward_delta    INT         NOT NULL DEFAULT 0,
    created_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_survey_campaign_owner (campaign_id, owner),
    KEY idx_survey_campaign_ts (campaign_id, created_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE usage_daily (
    owner              VARCHAR(80) NOT NULL,
    usage_day          DATE        NOT NULL,
    asks               INT         NOT NULL DEFAULT 0,
    prompt_tokens      BIGINT      NOT NULL DEFAULT 0,
    completion_tokens  BIGINT      NOT NULL DEFAULT 0,
    cached_tokens      BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, usage_day),
    KEY idx_usage_day (usage_day)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE ask_metrics_daily (
    metric_day       DATE PRIMARY KEY,
    ok_cnt           INT  NOT NULL DEFAULT 0,
    no_data_cnt      INT  NOT NULL DEFAULT 0,
    rejected_cnt     INT  NOT NULL DEFAULT 0,
    error_cnt        INT  NOT NULL DEFAULT 0,
    limited_cnt      INT  NOT NULL DEFAULT 0,
    lane_fast_cnt    INT  NOT NULL DEFAULT 0,
    lane_deep_cnt    INT  NOT NULL DEFAULT 0,
    lat_buckets_json JSON NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE cost_ledger_daily (
    metric_day         DATE          NOT NULL,
    channel            VARCHAR(64)   NOT NULL DEFAULT 'unattributed',
    model              VARCHAR(64)   NOT NULL DEFAULT 'unknown',
    stage              VARCHAR(32)   NOT NULL DEFAULT 'compose',
    usage_source       VARCHAR(32)   NOT NULL DEFAULT 'exact',
    calls              INT           NOT NULL DEFAULT 0,
    prompt_tokens      BIGINT        NOT NULL DEFAULT 0,
    completion_tokens  BIGINT        NOT NULL DEFAULT 0,
    cached_tokens      BIGINT        NOT NULL DEFAULT 0,
    est_cost_fen       DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    PRIMARY KEY (metric_day, channel, model, stage, usage_source)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ===================== Domain C: Unified Feedback & Ops Tickets =====================

CREATE TABLE tickets (
    id                VARCHAR(32)  PRIMARY KEY,
    fingerprint       VARCHAR(64)  NOT NULL,
    source_type       ENUM('USER_FEEDBACK','OPS_EVENT','SURVEY_CLUE') NOT NULL,
    lane              VARCHAR(32)  NOT NULL DEFAULT 'other',
    status            VARCHAR(24)  NOT NULL DEFAULT 'new',
    version           INT          NOT NULL DEFAULT 0 COMMENT 'Optimistic lock CAS version',
    owner             VARCHAR(80)  NULL COMMENT 'Reporter u:<username> for My Feedback Tracker',
    assignee          VARCHAR(64)  NULL,
    title             VARCHAR(200) NOT NULL DEFAULT '',
    summary           VARCHAR(1000) NOT NULL DEFAULT '',
    fb_type           VARCHAR(32)  NULL,
    school            VARCHAR(80)  NULL,
    major_code        VARCHAR(32)  NULL,
    exam_year         INT          NULL,
    msg_id            BIGINT       NULL,
    thread_id         VARCHAR(64)  NULL,
    resolved_release  VARCHAR(64)  NULL,
    terminal_reason   VARCHAR(300) NULL,
    sla_due_at        DATETIME(3)  NULL,
    created_at        DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at        DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_tickets_fingerprint (fingerprint),
    KEY idx_tickets_status_upd (status, updated_at DESC),
    KEY idx_tickets_owner_upd (owner, updated_at DESC),
    KEY idx_tickets_sla (status, sla_due_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE ticket_evidence (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    ticket_id   VARCHAR(32)   NOT NULL,
    kind        VARCHAR(40)   NOT NULL,
    ref_val     VARCHAR(200)  NULL,
    excerpt     VARCHAR(2000) NULL,
    created_at  DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_ev_ticket (ticket_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE ticket_audit (
    id           BIGINT PRIMARY KEY AUTO_INCREMENT,
    ticket_id    VARCHAR(32)  NOT NULL,
    actor        VARCHAR(64)  NOT NULL,
    action       VARCHAR(48)  NOT NULL,
    from_status  VARCHAR(24)  NULL,
    to_status    VARCHAR(24)  NULL,
    detail       VARCHAR(500) NULL,
    created_at   DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_ta_ticket (ticket_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE ticket_runs (
    id           VARCHAR(32) PRIMARY KEY,
    ticket_id    VARCHAR(32) NOT NULL,
    kind         VARCHAR(32) NOT NULL,
    status       ENUM('PENDING','RUNNING','PASSED','FAILED','BLOCKED','STUCK') NOT NULL DEFAULT 'PENDING',
    worker_id    VARCHAR(64) NULL,
    lease_until  DATETIME(3) NULL,
    result_json  JSON        NULL,
    created_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    KEY idx_runs_ticket (ticket_id, status),
    KEY idx_runs_lease (status, lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE suppression_rules (
    id          VARCHAR(32)  PRIMARY KEY,
    pattern     VARCHAR(160) NOT NULL,
    lane        VARCHAR(32)  NOT NULL DEFAULT 'other',
    action      VARCHAR(24)  NOT NULL DEFAULT 'suppress',
    note        VARCHAR(300) NULL,
    enabled     TINYINT(1)   NOT NULL DEFAULT 1,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_rule_pattern (pattern)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ===================== Domain D & New SaaS Features: Watchlist, Subs, Feed & Mail =====================

CREATE TABLE user_watchlist (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    user_id     BIGINT       NOT NULL,
    bucket      ENUM('REACH','MATCH','SAFE') NOT NULL DEFAULT 'MATCH',
    school      VARCHAR(80)  NOT NULL,
    major_code  VARCHAR(32)  NOT NULL DEFAULT '',
    major_name  VARCHAR(128) NOT NULL DEFAULT '',
    exam_year   INT          NOT NULL DEFAULT 2027,
    target_score INT         NULL,
    note        VARCHAR(500) NOT NULL DEFAULT '',
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_watchlist_item (user_id, school, major_code, exam_year),
    KEY idx_watchlist_user_bucket (user_id, bucket)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE subscriptions (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    user_id     BIGINT       NOT NULL,
    kind        VARCHAR(32)  NOT NULL,
    school      VARCHAR(80)  NOT NULL DEFAULT '',
    major_code  VARCHAR(32)  NOT NULL DEFAULT '',
    exam_year   INT          NOT NULL DEFAULT 0,
    topic       VARCHAR(64)  NOT NULL DEFAULT '',
    email_digest TINYINT(1)  NOT NULL DEFAULT 1,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_sub_unique (user_id, kind, school, major_code, exam_year, topic),
    KEY idx_sub_school (school, major_code, exam_year)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE feed_items (
    id            BIGINT PRIMARY KEY AUTO_INCREMENT,
    kind          VARCHAR(32)  NOT NULL,
    school        VARCHAR(80)  NOT NULL DEFAULT '',
    major_code    VARCHAR(32)  NOT NULL DEFAULT '',
    exam_year     INT          NOT NULL DEFAULT 0,
    topic         VARCHAR(64)  NOT NULL DEFAULT '',
    title         VARCHAR(200) NOT NULL,
    body          TEXT         NOT NULL,
    release_name  VARCHAR(64)  NOT NULL DEFAULT '',
    target_user_id BIGINT      NULL COMMENT 'Non-null for personal notifications (e.g., ticket resolved)',
    created_at    DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_feed_idem (release_name, kind, school, major_code, exam_year),
    KEY idx_feed_created (created_at DESC),
    KEY idx_feed_target_user (target_user_id, created_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE mail_outbox_jobs (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    job_id      VARCHAR(64)  NOT NULL,
    to_email    VARCHAR(254) NOT NULL,
    template    VARCHAR(40)  NOT NULL,
    vars_json   JSON         NOT NULL,
    status      ENUM('QUEUED','SENT','RETRY','DEAD') NOT NULL DEFAULT 'QUEUED',
    attempts    INT          NOT NULL DEFAULT 0,
    last_error  VARCHAR(300) NULL,
    created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    UNIQUE KEY uk_mail_job_id (job_id),
    KEY idx_mail_status (status, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ===================== Seed Defaults (aligned with Python auth.py) =====================

INSERT IGNORE INTO tier_limits (tier, ask_per_min, ask_per_day) VALUES
    ('guest', 3, 10),
    ('user',  20, 50),
    ('vip',   60, 2000),
    ('admin', 0, 0);

INSERT IGNORE INTO app_settings (setting_key, setting_val) VALUES
    ('global_ask_per_min', '300'),
    ('global_ask_per_day', '30000'),
    ('rate_limits_enabled', '1'),
    ('guest_global_ask_per_day', '500'),
    ('guest_global_tokens_per_day', '1000000'),
    ('ip_ask_soft_day', '180');
