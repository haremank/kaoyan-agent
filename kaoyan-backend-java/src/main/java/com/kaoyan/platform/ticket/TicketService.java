package com.kaoyan.platform.ticket;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.kaoyan.platform.config.BizException;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.data.redis.connection.RedisStreamCommands;
import org.springframework.data.redis.connection.stream.ByteRecord;
import org.springframework.data.redis.connection.stream.RecordId;
import org.springframework.data.redis.connection.stream.StreamRecords;
import org.springframework.data.redis.core.RedisCallback;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.List;
import java.util.Map;
import java.util.UUID;

/**
 * Unified Feedback & Ops Ticket SSOT.
 * NEW-03 fix: short per-item transactions (no holding DB row locks across 20 sync Redis calls)
 * + atomic XADD with approximate MAXLEN ~ 10000 + outbox dead-letter metric gauge.
 */
@Service
public class TicketService {
    private static final Logger log = LoggerFactory.getLogger(TicketService.class);
    private static final ZoneId TZ_CN = ZoneId.of("Asia/Shanghai");
    private static final String FIX_TASK_STREAM = "stream:ops:fix_tasks";
    private static final String FEED_PUBLISH_STREAM = "stream:feed:publish";

    private final JdbcTemplate jdbc;
    private final StringRedisTemplate redis;
    private final ObjectMapper objectMapper;
    private final TransactionTemplate txTemplate;
    private final java.util.concurrent.atomic.AtomicLong outboxDeadCount = new java.util.concurrent.atomic.AtomicLong(0);

    public TicketService(JdbcTemplate jdbc, StringRedisTemplate redis,
                         ObjectMapper objectMapper, TransactionTemplate txTemplate,
                         MeterRegistry meterRegistry) {
        this.jdbc = jdbc;
        this.redis = redis;
        this.objectMapper = objectMapper;
        this.txTemplate = txTemplate;
        // BS-06 fix: cache count in AtomicLong refreshed async (no sync DB query on Prometheus scrapes).
        meterRegistry.gauge("kaoyan_outbox_dead_total", outboxDeadCount);
    }

    @Scheduled(fixedDelay = 60_000L, initialDelay = 10_000L)
    public void refreshOutboxDeadGauge() {
        try {
            Long c = jdbc.queryForObject("SELECT COUNT(*) FROM outbox_events WHERE status = 'DEAD'", Long.class);
            outboxDeadCount.set(c == null ? 0L : c);
        } catch (Exception e) {
            log.debug("refreshOutboxDeadGauge skipped: {}", e.getMessage());
        }
    }

    @Transactional
    public Map<String, Object> submitUserFeedback(String owner, String fbType, String school,
                                                  String majorCode, Integer examYear,
                                                  String threadId, Long msgId,
                                                  String title, String summary) {
        String day = LocalDate.now(TZ_CN).toString();
        String normTitle = title == null ? "" : title.trim();
        String lane = "data_error".equals(fbType) ? "data_error" : "user_feedback";
        // Wave 6: data_error 车道按 (school, major_code, exam_year, fb_type) 聚合去重，避免高峰期同错误风暴
        String fp = "data_error".equals(lane)
                ? sha256Hex("data_error|" + safe(school) + "|" + safe(majorCode) + "|" + (examYear == null ? "" : String.valueOf(examYear))).substring(0, 24)
                : sha256Hex(owner + "|" + fbType + "|" + safe(school) + "|" + safe(majorCode) + "|" +
                        normTitle.toLowerCase() + "|" + day).substring(0, 24);
        String id = "tk:" + UUID.randomUUID().toString().replace("-", "").substring(0, 16);

        int slaHours = "data_error".equals(lane) ? 4 : 24;
        try {
            jdbc.update(
                    "INSERT INTO tickets(id, fingerprint, source_type, lane, status, version, owner, title, summary, fb_type, school, major_code, exam_year, thread_id, msg_id, sla_due_at) " +
                            "VALUES(?, ?, 'USER_FEEDBACK', ?, 'new', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, DATE_ADD(CURRENT_TIMESTAMP(3), INTERVAL ? HOUR))",
                    id, fp, lane, owner,
                    clip(normTitle, 200), clip(summary, 1000),
                    clip(fbType, 32), clipNull(school, 80), clipNull(majorCode, 32),
                    examYear, clipNull(threadId, 64), msgId, slaHours);
        } catch (DuplicateKeyException dup) {
            Map<String, Object> existing = jdbc.queryForMap(
                    "SELECT id, status FROM tickets WHERE fingerprint = ?", fp);
            String exId = String.valueOf(existing.get("id"));
            if ("data_error".equals(lane) && summary != null && !summary.isBlank()) {
                jdbc.update(
                        "INSERT INTO ticket_audit(ticket_id, actor, action, from_status, to_status, detail) VALUES(?,?,?,?,?,?)",
                        exId, owner, "ticket.supplement", existing.get("status"), existing.get("status"), clip(summary, 500));
            }
            return Map.of("ok", true, "duplicate", true,
                    "ticket_id", exId, "status", existing.get("status"));
        }

        jdbc.update(
                "INSERT INTO ticket_audit(ticket_id, actor, action, from_status, to_status, detail) VALUES(?,?,?,?,?,?)",
                id, owner, "ticket.create", null, "new", "user_feedback");
        return Map.of("ok", true, "duplicate", false, "ticket_id", id, "status", "new");
    }

    @Transactional
    public Map<String, Object> transition(String ticketId, String toStatus, int expectedVersion,
                                          String actor, String reason, String resolvedRelease) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT id, status, version, owner, title, source_type FROM tickets WHERE id = ?",
                ticketId);
        if (rows.isEmpty()) {
            throw new BizException(HttpStatus.NOT_FOUND, "TICKET_NOT_FOUND", "工单不存在");
        }
        Map<String, Object> row = rows.get(0);
        String current = String.valueOf(row.get("status"));
        int currentVer = ((Number) row.get("version")).intValue();

        if (currentVer != expectedVersion) {
            throw new BizException(HttpStatus.CONFLICT, "OPTIMISTIC_LOCK_CONFLICT",
                    "工单已被其他人更新，请刷新后重试");
        }
        TicketStateMachine.assertValidTransition(current, toStatus, reason);

        String termReason = TicketStateMachine.TERMINAL_STATES.contains(toStatus) ? clip(reason, 300) : null;
        int updated = jdbc.update(
                "UPDATE tickets SET status = ?, version = version + 1, terminal_reason = ?, " +
                        "resolved_release = COALESCE(?, resolved_release) " +
                        "WHERE id = ? AND version = ?",
                toStatus, termReason, clipNull(resolvedRelease, 64), ticketId, expectedVersion);
        if (updated != 1) {
            throw new BizException(HttpStatus.CONFLICT, "OPTIMISTIC_LOCK_CONFLICT", "并发流转冲突，请重试");
        }

        jdbc.update(
                "INSERT INTO ticket_audit(ticket_id, actor, action, from_status, to_status, detail) VALUES(?,?,?,?,?,?)",
                ticketId, actor, "ticket.transition", current, toStatus, clip(reason, 500));
        jdbc.update(
                "INSERT INTO admin_audit(actor, action, target, detail) VALUES(?,?,?,?)",
                actor, "ticket.transition", ticketId, current + "->" + toStatus + ": " + clip(reason, 200));

        String owner = row.get("owner") == null ? null : String.valueOf(row.get("owner"));
        String title = String.valueOf(row.get("title"));
        String srcType = String.valueOf(row.get("source_type"));

        if ("fix_ready".equals(toStatus)) {
            String runId = "run_" + UUID.randomUUID().toString().replace("-", "").substring(0, 12);
            jdbc.update(
                    "INSERT INTO ticket_runs(id, ticket_id, kind, status) VALUES(?, ?, 'sandbox_fix', 'PENDING')",
                    runId, ticketId);
            enqueueOutbox(FIX_TASK_STREAM, Map.of(
                    "schema_version", "1",
                    "ticket_id", ticketId,
                    "run_id", runId,
                    "actor", actor,
                    "full_gate", "false",
                    "ts", Instant.now().toString()
            ));
        }
        if ("USER_FEEDBACK".equals(srcType) && owner != null &&
                ("verified".equals(toStatus) || "closed".equals(toStatus))) {
            enqueueOutbox(FEED_PUBLISH_STREAM, Map.of(
                    "schema_version", "1",
                    "kind", "ticket_update",
                    "owner", owner,
                    "title", "你的反馈已更新：" + title,
                    "body", "状态变更为 " + toStatus + (resolvedRelease != null ? "（修正版本 " + resolvedRelease + "）" : ""),
                    "ts", Instant.now().toString()
            ));
        }

        return Map.of(
                "ok", true,
                "ticket_id", ticketId,
                "from", current,
                "to", toStatus,
                "version", expectedVersion + 1
        );
    }

    private void enqueueOutbox(String streamKey, Map<String, String> payload) {
        try {
            String json = objectMapper.writeValueAsString(payload);
            jdbc.update(
                    "INSERT INTO outbox_events(stream_key, payload_json, status) VALUES(?, CAST(? AS JSON), 'PENDING')",
                    streamKey, json);
        } catch (Exception e) {
            throw new IllegalStateException("Failed to serialize outbox payload", e);
        }
    }

    /**
     * Short per-item transaction + single atomic XADD MAXLEN ~ 10000 (NEW-03 fix).
     */
    @Scheduled(fixedDelay = 3000L, initialDelay = 3000L)
    public void relayPendingOutbox() {
        List<Long> ids = jdbc.queryForList(
                "SELECT id FROM outbox_events WHERE status = 'PENDING' AND next_retry_at <= CURRENT_TIMESTAMP(3) " +
                        "ORDER BY id LIMIT 20",
                Long.class);
        for (Long id : ids) {
            txTemplate.executeWithoutResult(status -> relaySingle(id));
        }
    }

    private void relaySingle(Long id) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT stream_key, payload_json, attempts FROM outbox_events " +
                        "WHERE id = ? AND status = 'PENDING' FOR UPDATE SKIP LOCKED", id);
        if (rows.isEmpty()) return;
        Map<String, Object> ev = rows.get(0);
        String streamKey = String.valueOf(ev.get("stream_key"));
        String payloadJson = String.valueOf(ev.get("payload_json"));
        int attempts = ((Number) ev.get("attempts")).intValue();
        try {
            Map<String, String> payload = objectMapper.readValue(payloadJson, new TypeReference<>() {});
            RecordId rid = atomicXadd(streamKey, payload);
            jdbc.update("UPDATE outbox_events SET status = 'SENT', sent_at = CURRENT_TIMESTAMP(3) WHERE id = ?", id);
            // F-R4-05: isolate best-effort Pub/Sub fan-out from durable XADD so transient Pub/Sub glitches never duplicate stream rows.
            if (FEED_PUBLISH_STREAM.equals(streamKey)) {
                try {
                    redis.convertAndSend(com.kaoyan.platform.notify.FeedSseHub.FEED_CHANNEL, payloadJson);
                } catch (Exception pubEx) {
                    log.warn("Feed Pub/Sub notify failed after durable XADD id={}: {}", id, pubEx.getClass().getSimpleName());
                }
            }
            log.debug("Outbox relayed id={} stream={} rid={}", id, streamKey, rid);
        } catch (Exception e) {
            int nextAttempts = attempts + 1;
            String nextStatus = nextAttempts >= 5 ? "DEAD" : "PENDING";
            jdbc.update(
                    "UPDATE outbox_events SET status = ?, attempts = ?, last_error = ?, " +
                            "next_retry_at = DATE_ADD(CURRENT_TIMESTAMP(3), INTERVAL ? SECOND) WHERE id = ?",
                    nextStatus, nextAttempts, clip(e.getClass().getSimpleName(), 200),
                    Math.min(300, 5 * nextAttempts), id);
            log.warn("Outbox relay failed id={} attempt={} status={}", id, nextAttempts, nextStatus);
        }
    }

    private RecordId atomicXadd(String streamKey, Map<String, String> payload) {
        Map<byte[], byte[]> raw = new java.util.LinkedHashMap<>();
        payload.forEach((k, v) -> raw.put(
                k.getBytes(StandardCharsets.UTF_8),
                (v == null ? "" : v).getBytes(StandardCharsets.UTF_8)));
        ByteRecord rec = StreamRecords.rawBytes(raw).withStreamKey(streamKey.getBytes(StandardCharsets.UTF_8));
        return redis.execute((RedisCallback<RecordId>) conn -> conn.streamCommands().xAdd(
                rec, RedisStreamCommands.XAddOptions.maxlen(10_000L).approximateTrimming(true)));
    }

    private static String safe(String s) { return s == null ? "" : s.trim(); }
    private static String clip(String s, int max) {
        if (s == null) return "";
        return s.length() <= max ? s : s.substring(0, max);
    }
    private static String clipNull(String s, int max) {
        if (s == null || s.isBlank()) return null;
        String t = s.trim();
        return t.length() <= max ? t : t.substring(0, max);
    }
    private static String sha256Hex(String input) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] dig = md.digest(input.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder(dig.length * 2);
            for (byte b : dig) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            throw new IllegalStateException("SHA-256 failure", e);
        }
    }
}
