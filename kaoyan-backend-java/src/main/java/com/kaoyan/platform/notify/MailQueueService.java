package com.kaoyan.platform.notify;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import jakarta.mail.internet.MimeMessage;
import org.springframework.mail.javamail.JavaMailSenderImpl;
import org.springframework.mail.javamail.MimeMessageHelper;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

import java.net.URI;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executor;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Async mail dispatcher backed by MySQL mail_outbox_jobs (SSOT).
 * NEW-04 + R3-03 + BS-03: claim-then-send with 5m DISPATCHING lease, catches RejectedExecutionException,
 * removes unused write-only Redis stream XADD, and caches kaoyan_mail_dead_total asynchronously.
 */
@Service
public class MailQueueService {
    private static final Logger log = LoggerFactory.getLogger(MailQueueService.class);

    private final JdbcTemplate jdbc;
    private final Executor mailExecutor;
    private final TransactionTemplate txTemplate;
    private final ObjectMapper objectMapper;
    private final boolean enabled;
    private final JavaMailSenderImpl mailSender;
    private final String fromAddress;
    private final AtomicLong mailDeadCount = new AtomicLong(0);
    private final ConcurrentHashMap<String, Long> recipientLastSentMs = new ConcurrentHashMap<>();
    private static final long RECIPIENT_COOLDOWN_MS = 60_000L;

    public MailQueueService(
            JdbcTemplate jdbc,
            @Qualifier("mailExecutor") Executor mailExecutor,
            TransactionTemplate txTemplate,
            ObjectMapper objectMapper,
            MeterRegistry meterRegistry,
            @Value("${kaoyan.mail.enabled:false}") boolean enabled,
            @Value("${kaoyan.mail.host:}") String host,
            @Value("${kaoyan.mail.port:465}") int port,
            @Value("${kaoyan.mail.username:}") String username,
            @Value("${kaoyan.mail.password:}") String password,
            @Value("${kaoyan.mail.from:}") String fromAddress,
            @Value("${kaoyan.mail.socks-proxy:}") String socksProxy) {
        this.jdbc = jdbc;
        this.mailExecutor = mailExecutor;
        this.txTemplate = txTemplate;
        this.objectMapper = objectMapper;
        this.enabled = enabled;
        this.fromAddress = (fromAddress == null || fromAddress.isBlank()) ? username : fromAddress;
        this.mailSender = buildSender(host, port, username, password, socksProxy);
        meterRegistry.gauge("kaoyan_mail_dead_total", mailDeadCount);
    }

    @Scheduled(fixedDelay = 60_000L, initialDelay = 15_000L)
    public void refreshMailDeadGauge() {
        try {
            Long c = jdbc.queryForObject("SELECT COUNT(*) FROM mail_outbox_jobs WHERE status = 'DEAD'", Long.class);
            mailDeadCount.set(c == null ? 0L : c);
        } catch (Exception e) {
            log.debug("refreshMailDeadGauge skipped: {}", e.getMessage());
        }
    }

    private static JavaMailSenderImpl buildSender(String host, int port, String user, String pass, String socksProxy) {
        JavaMailSenderImpl sender = new JavaMailSenderImpl();
        sender.setHost(host);
        sender.setPort(port);
        sender.setUsername(user);
        sender.setPassword(pass);
        sender.setDefaultEncoding("UTF-8");
        Properties props = sender.getJavaMailProperties();
        props.put("mail.smtp.auth", "true");
        props.put("mail.smtp.ssl.enable", String.valueOf(port == 465));
        props.put("mail.smtp.ssl.checkserveridentity", "true");
        props.put("mail.smtp.starttls.enable", String.valueOf(port == 587));
        props.put("mail.smtp.starttls.required", String.valueOf(port == 587));
        props.put("mail.smtp.connectiontimeout", "10000");
        props.put("mail.smtp.timeout", "15000");
        props.put("mail.smtp.writetimeout", "15000");
        if (socksProxy != null && !socksProxy.isBlank()) {
            try {
                URI uri = URI.create(socksProxy.trim());
                if (uri.getHost() != null && uri.getPort() > 0) {
                    props.put("mail.smtp.socks.host", uri.getHost());
                    props.put("mail.smtp.socks.port", String.valueOf(uri.getPort()));
                }
            } catch (Exception e) {
                log.warn("Invalid KAUYAN_SMTP_PROXY URI ignored: {}", e.getMessage());
            }
        }
        return sender;
    }

    public String enqueue(String toEmail, String template, String varsJson, String subject, String body) {
        return enqueueIdempotent(null, toEmail, template, varsJson, subject, body);
    }

    public String enqueueIdempotent(String bizIdemKey, String toEmail, String template, String varsJson, String subject, String body) {
        String cleanKey = (bizIdemKey == null || bizIdemKey.isBlank()) ? null : bizIdemKey.trim();
        if (cleanKey != null) {
            List<String> existing = jdbc.queryForList(
                    "SELECT job_id FROM mail_outbox_jobs WHERE biz_idem_key = ?", String.class, cleanKey);
            if (!existing.isEmpty()) {
                return existing.get(0);
            }
        }
        String jobId = "mail_" + UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        Map<String, Object> mergedVars = new java.util.LinkedHashMap<>();
        if (varsJson != null && !varsJson.isBlank()) {
            try {
                mergedVars.putAll(objectMapper.readValue(varsJson, new TypeReference<>() {}));
            } catch (Exception ignored) {
                // fall back to subject/body only
            }
        }
        mergedVars.putIfAbsent("subject", subject);
        mergedVars.putIfAbsent("body", body);
        String enriched;
        try {
            enriched = objectMapper.writeValueAsString(mergedVars);
        } catch (Exception e) {
            enriched = "{}";
        }
        String initialError = enabled ? "DISPATCHING" : null;
        try {
            jdbc.update(
                    "INSERT INTO mail_outbox_jobs(job_id, biz_idem_key, to_email, template, vars_json, status, last_error) VALUES(?,?,?,?,CAST(? AS JSON),'QUEUED',?)",
                    jobId, cleanKey, toEmail, template, enriched, initialError);
        } catch (org.springframework.dao.DuplicateKeyException dup) {
            if (cleanKey != null) {
                return jdbc.queryForObject("SELECT job_id FROM mail_outbox_jobs WHERE biz_idem_key = ?", String.class, cleanKey);
            }
            throw dup;
        }
        if (enabled) {
            Runnable submit = () -> {
                try {
                    mailExecutor.execute(() -> dispatchNow(jobId, toEmail, subject, body));
                } catch (RejectedExecutionException rex) {
                    jdbc.update("UPDATE mail_outbox_jobs SET status = 'RETRY', last_error = 'ExecutorFull' WHERE job_id = ?", jobId);
                    log.warn("mailExecutor saturated; jobId={} marked RETRY for scheduled consumer", jobId);
                }
            };
            if (TransactionSynchronizationManager.isSynchronizationActive()) {
                TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                    @Override
                    public void afterCommit() {
                        submit.run();
                    }
                });
            } else {
                submit.run();
            }
        }
        return jobId;
    }

    /**
     * R3-03 fix: claim-then-send pattern releases DB lock & HikariCP connection BEFORE SMTP network I/O,
     * avoids racing in-flight enqueue() jobs via DISPATCHING lease (5m stale recovery), and runs send on mailExecutor.
     */
    @Scheduled(fixedDelay = 30_000L, initialDelay = 30_000L)
    public void retryPendingJobs() {
        if (!enabled) return;
        // Expire stale backlog older than 48h to avoid bursting obsolete notifications after mail downtime.
        jdbc.update(
                "UPDATE mail_outbox_jobs SET status = 'DEAD', last_error = 'Expired48h' " +
                        "WHERE status IN ('QUEUED','RETRY') AND updated_at < DATE_SUB(CURRENT_TIMESTAMP(3), INTERVAL 48 HOUR)");
        List<Long> ids = jdbc.queryForList(
                "SELECT id FROM mail_outbox_jobs " +
                        "WHERE status IN ('QUEUED','RETRY') " +
                        "AND (last_error IS NULL OR last_error <> 'DISPATCHING' OR updated_at < DATE_SUB(CURRENT_TIMESTAMP(3), INTERVAL 5 MINUTE)) " +
                        "ORDER BY updated_at LIMIT 10",
                Long.class);
        for (Long id : ids) {
            Map<String, String> claimed = txTemplate.execute(st -> {
                List<Map<String, Object>> rows = jdbc.queryForList(
                        "SELECT job_id, to_email, vars_json FROM mail_outbox_jobs " +
                                "WHERE id = ? AND status IN ('QUEUED','RETRY') " +
                                "AND (last_error IS NULL OR last_error <> 'DISPATCHING' OR updated_at < DATE_SUB(CURRENT_TIMESTAMP(3), INTERVAL 5 MINUTE)) " +
                                "FOR UPDATE SKIP LOCKED", id);
                if (rows.isEmpty()) return null;
                Map<String, Object> r = rows.get(0);
                String jobId = String.valueOf(r.get("job_id"));
                String to = String.valueOf(r.get("to_email"));
                String vars = String.valueOf(r.get("vars_json"));
                try {
                    Map<String, Object> m = objectMapper.readValue(vars, new TypeReference<>() {});
                    String subj = String.valueOf(m.getOrDefault("subject", "【考研问答助手】通知"));
                    String body = String.valueOf(m.getOrDefault("body", ""));
                    jdbc.update("UPDATE mail_outbox_jobs SET last_error = 'DISPATCHING', updated_at = CURRENT_TIMESTAMP(3) WHERE id = ?", id);
                    return Map.of("jobId", jobId, "to", to, "subject", subj, "body", body);
                } catch (Exception e) {
                    jdbc.update("UPDATE mail_outbox_jobs SET status = 'DEAD', last_error = 'InvalidPayload' WHERE id = ?", id);
                    return null;
                }
            });
            if (claimed == null) continue;
            try {
                mailExecutor.execute(() -> dispatchNow(
                        claimed.get("jobId"), claimed.get("to"), claimed.get("subject"), claimed.get("body")));
            } catch (RejectedExecutionException rex) {
                jdbc.update("UPDATE mail_outbox_jobs SET status = 'RETRY', last_error = 'ExecutorFull' WHERE id = ?", id);
                log.warn("mailExecutor saturated during retry; jobId={} released", claimed.get("jobId"));
            }
        }
    }

    private void dispatchNow(String jobId, String toEmail, String subject, String body) {
        if (!enabled) {
            log.debug("Mail disabled; queued jobId={} recorded without SMTP send", jobId);
            return;
        }
        long now = System.currentTimeMillis();
        String rKey = toEmail == null ? "" : toEmail.trim().toLowerCase();
        Long last = recipientLastSentMs.get(rKey);
        if (last != null && now - last < RECIPIENT_COOLDOWN_MS) {
            jdbc.update("UPDATE mail_outbox_jobs SET status = 'RETRY', last_error = 'RateCooldown' WHERE job_id = ?", jobId);
            return;
        }
        try {
            MimeMessage mime = mailSender.createMimeMessage();
            MimeMessageHelper helper = new MimeMessageHelper(mime, false, "UTF-8");
            helper.setFrom(fromAddress);
            helper.setTo(toEmail);
            helper.setSubject(subject);
            helper.setText(body, false);
            if (fromAddress != null && !fromAddress.isBlank()) {
                mime.addHeader("List-Unsubscribe", "<mailto:" + fromAddress + "?subject=unsubscribe>");
            }
            mailSender.send(mime);
            if (recipientLastSentMs.size() > 2000) recipientLastSentMs.clear();
            recipientLastSentMs.put(rKey, System.currentTimeMillis());
            jdbc.update("UPDATE mail_outbox_jobs SET status = 'SENT', attempts = attempts + 1, last_error = NULL WHERE job_id = ?", jobId);
        } catch (Exception e) {
            jdbc.update(
                    "UPDATE mail_outbox_jobs SET status = IF(attempts >= 2, 'DEAD', 'RETRY'), attempts = attempts + 1, last_error = ? WHERE job_id = ?",
                    e.getClass().getSimpleName(), jobId);
            log.warn("SMTP send failed jobId={}: {}", jobId, e.getClass().getSimpleName());
        }
    }
}
