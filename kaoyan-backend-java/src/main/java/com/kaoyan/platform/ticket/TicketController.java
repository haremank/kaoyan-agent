package com.kaoyan.platform.ticket;

import com.kaoyan.platform.auth.JwtService;
import com.kaoyan.platform.config.BizException;
import com.kaoyan.platform.quota.RateLimitService;
import jakarta.validation.Valid;
import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.*;

import java.util.List;
import java.util.Map;

@RestController
public class TicketController {
    private final TicketService ticketService;
    private final JdbcTemplate jdbc;
    private final RateLimitService rateLimitService;

    public TicketController(TicketService ticketService, JdbcTemplate jdbc, RateLimitService rateLimitService) {
        this.ticketService = ticketService;
        this.jdbc = jdbc;
        this.rateLimitService = rateLimitService;
    }

    public record FeedbackRequest(
            @NotBlank @Size(max = 32) String fbType,
            @Size(max = 80) String school,
            @Size(max = 32) String majorCode,
            @Min(2020) @Max(2035) Integer examYear,
            @Size(max = 64) String threadId,
            Long msgId,
            @NotBlank @Size(max = 200) String title,
            @Size(max = 1000) String summary
    ) {}

    public record TransitionRequest(
            @NotBlank @Size(max = 24) String toStatus,
            @Min(0) int expectedVersion,
            @Size(max = 300) String reason,
            @Size(max = 64) String resolvedRelease
    ) {}

    @PostMapping("/api/feedback")
    public Map<String, Object> submitFeedback(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @Valid @RequestBody FeedbackRequest body) {
        var dec = rateLimitService.checkAndConsume("feedback", claims.subject(), 10, 30, true);
        if (!dec.allowed()) {
            throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "RATE_LIMITED", "提交过于频繁，请稍后再试");
        }
        return ticketService.submitUserFeedback(
                claims.subject(), body.fbType(), body.school(), body.majorCode(),
                body.examYear(), body.threadId(), body.msgId(), body.title(), body.summary());
    }

    @GetMapping("/api/feedback/mine")
    public Map<String, Object> myFeedback(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        List<Map<String, Object>> items = jdbc.queryForList(
                "SELECT id, fb_type, school, major_code, exam_year, title, status, resolved_release, created_at, updated_at " +
                        "FROM tickets WHERE owner = ? AND source_type = 'USER_FEEDBACK' ORDER BY updated_at DESC LIMIT 50",
                claims.subject());
        return Map.of("items", items);
    }

    @GetMapping("/api/admin/ops/tickets")
    @PreAuthorize("hasAnyRole('OPS','SUPER_ADMIN')")
    public Map<String, Object> listTickets(
            @RequestParam(defaultValue = "") String status,
            @RequestParam(defaultValue = "50") int limit) {
        int lim = Math.max(1, Math.min(limit, 200));
        List<Map<String, Object>> items;
        if (status.isBlank()) {
            items = jdbc.queryForList(
                    "SELECT id, source_type, lane, status, version, owner, title, school, resolved_release, sla_due_at, updated_at " +
                            "FROM tickets ORDER BY updated_at DESC LIMIT ?", lim);
        } else {
            items = jdbc.queryForList(
                    "SELECT id, source_type, lane, status, version, owner, title, school, resolved_release, sla_due_at, updated_at " +
                            "FROM tickets WHERE status = ? ORDER BY updated_at DESC LIMIT ?", status, lim);
        }
        return Map.of("items", items);
    }

    @PostMapping("/api/admin/ops/tickets/{ticketId}/transition")
    @PreAuthorize("hasAnyRole('OPS','SUPER_ADMIN')")
    public Map<String, Object> transition(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @PathVariable String ticketId,
            @Valid @RequestBody TransitionRequest body) {
        return ticketService.transition(
                ticketId, body.toStatus(), body.expectedVersion(),
                claims.subject(), body.reason(), body.resolvedRelease());
    }
}
