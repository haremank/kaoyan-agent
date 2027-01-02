-- Wave 6: Add nullable business idempotency key to mail_outbox_jobs to prevent duplicate notification emails.
ALTER TABLE mail_outbox_jobs
    ADD COLUMN biz_idem_key VARCHAR(128) NULL AFTER job_id,
    ADD UNIQUE KEY uk_mail_outbox_biz_idem (biz_idem_key);
