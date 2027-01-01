package com.kaoyan.platform.notify;

import com.kaoyan.platform.auth.JwtService;
import com.kaoyan.platform.config.BizException;
import com.kaoyan.platform.quota.RateLimitService;
import jakarta.validation.Valid;
import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

import java.util.List;
import java.util.Map;

/**
 * P0 SaaS Feature: Target School Watchlist (冲/稳/保个人志愿夹) + Feed SSE stream.
 * F-18 fix: DTO length/range validation, 50-item cap per user, rate limiting.
 */
@RestController
public class WatchlistController {
    private static final int MAX_WATCHLIST_PER_USER = 50;

    private final JdbcTemplate jdbc;
    private final FeedSseHub sseHub;
    private final RateLimitService rateLimitService;

    public WatchlistController(JdbcTemplate jdbc, FeedSseHub sseHub, RateLimitService rateLimitService) {
        this.jdbc = jdbc;
        this.sseHub = sseHub;
        this.rateLimitService = rateLimitService;
    }

    public record WatchlistUpsertRequest(
            @NotBlank @Size(max = 16) String bucket,
            @NotBlank @Size(max = 80) String school,
            @Size(max = 32) String majorCode,
            @Size(max = 128) String majorName,
            @Min(2020) @Max(2035) Integer examYear,
            @Min(0) @Max(500) Integer targetScore,
            @Size(max = 500) String note,
            Boolean subscribeNotices
    ) {}

    @GetMapping("/api/watchlist")
    public Map<String, Object> list(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        List<Map<String, Object>> items = jdbc.queryForList(
                "SELECT w.id, w.bucket, w.school, w.major_code, w.major_name, w.exam_year, w.target_score, w.note, w.updated_at, " +
                        "EXISTS(SELECT 1 FROM subscriptions s WHERE s.user_id = w.user_id AND s.kind = 'school' " +
                        "AND s.school = w.school AND s.major_code = w.major_code AND s.exam_year = w.exam_year) AS subscribed " +
                        "FROM user_watchlist w WHERE w.user_id = ? ORDER BY FIELD(w.bucket,'REACH','MATCH','SAFE'), w.updated_at DESC",
                claims.userId());
        return Map.of("items", items);
    }

    @PostMapping("/api/watchlist")
    public Map<String, Object> upsert(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @Valid @RequestBody WatchlistUpsertRequest body) {
        var dec = rateLimitService.checkAndConsume("watchlist", claims.subject(), 20, 120, true);
        if (!dec.allowed()) {
            throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "RATE_LIMITED", "操作过于频繁，请稍后再试");
        }
        String majorCode = body.majorCode() == null ? "" : body.majorCode().trim();
        int year = body.examYear() == null ? 2027 : body.examYear();
        String school = body.school().trim();

        Long existingId = jdbc.query(
                "SELECT id FROM user_watchlist WHERE user_id = ? AND school = ? AND major_code = ? AND exam_year = ?",
                rs -> rs.next() ? rs.getLong(1) : null,
                claims.userId(), school, majorCode, year);
        if (existingId == null) {
            Long total = jdbc.queryForObject("SELECT COUNT(*) FROM user_watchlist WHERE user_id = ?",
                    Long.class, claims.userId());
            if (total != null && total >= MAX_WATCHLIST_PER_USER) {
                throw new BizException(HttpStatus.BAD_REQUEST, "WATCHLIST_FULL", "志愿清单最多保留 50 条");
            }
        }

        String bucket = switch (body.bucket().toUpperCase()) {
            case "REACH", "SAFE" -> body.bucket().toUpperCase();
            default -> "MATCH";
        };
        String note = body.note() == null ? "" : body.note().trim();

        jdbc.update(
                "INSERT INTO user_watchlist(user_id, bucket, school, major_code, major_name, exam_year, target_score, note) " +
                        "VALUES(?,?,?,?,?,?,?,?) " +
                        "ON DUPLICATE KEY UPDATE bucket=VALUES(bucket), major_name=VALUES(major_name), " +
                        "target_score=VALUES(target_score), note=VALUES(note)",
                claims.userId(), bucket, school, majorCode,
                body.majorName() == null ? "" : body.majorName().trim(),
                year, body.targetScore(), note);

        if (Boolean.TRUE.equals(body.subscribeNotices())) {
            jdbc.update(
                    "INSERT IGNORE INTO subscriptions(user_id, kind, school, major_code, exam_year, topic) " +
                            "VALUES(?, 'school', ?, ?, ?, '')",
                    claims.userId(), school, majorCode, year);
        } else if (Boolean.FALSE.equals(body.subscribeNotices())) {
            jdbc.update(
                    "DELETE FROM subscriptions WHERE user_id = ? AND kind = 'school' AND school = ? AND major_code = ? AND exam_year = ?",
                    claims.userId(), school, majorCode, year);
        }
        return Map.of("ok", true);
    }

    @DeleteMapping("/api/watchlist/{id}")
    public Map<String, Object> delete(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @PathVariable long id) {
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT school, major_code, exam_year FROM user_watchlist WHERE id = ? AND user_id = ?",
                id, claims.userId());
        int deleted = jdbc.update("DELETE FROM user_watchlist WHERE id = ? AND user_id = ?", id, claims.userId());
        if (deleted > 0 && !rows.isEmpty()) {
            var r = rows.get(0);
            jdbc.update(
                    "DELETE FROM subscriptions WHERE user_id = ? AND kind = 'school' AND school = ? AND major_code = ? AND exam_year = ?",
                    claims.userId(),
                    String.valueOf(r.get("school")),
                    String.valueOf(r.get("major_code") == null ? "" : r.get("major_code")),
                    ((Number) r.get("exam_year")).intValue());
        }
        return Map.of("ok", deleted > 0);
    }

    @GetMapping(value = "/api/feed/stream", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
    public SseEmitter stream(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        return sseHub.subscribe(claims.userId(), claims.subject());
    }
}
