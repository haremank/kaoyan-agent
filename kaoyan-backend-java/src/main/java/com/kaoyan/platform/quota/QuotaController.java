package com.kaoyan.platform.quota;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.kaoyan.platform.auth.JwtService;
import com.kaoyan.platform.config.BizException;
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

import java.time.Instant;
import java.util.List;
import java.util.Map;

@RestController
public class QuotaController {
    private final JdbcTemplate jdbc;
    private final RateLimitService rateLimitService;
    private final InviteService inviteService;
    private final SurveyService surveyService;
    private final ObjectMapper objectMapper;

    public QuotaController(JdbcTemplate jdbc, RateLimitService rateLimitService,
                           InviteService inviteService, SurveyService surveyService,
                           ObjectMapper objectMapper) {
        this.jdbc = jdbc;
        this.rateLimitService = rateLimitService;
        this.inviteService = inviteService;
        this.surveyService = surveyService;
        this.objectMapper = objectMapper;
    }

    public record CreateInviteBatchRequest(
            @Min(1) @Max(100) int count,
            @Min(1) @Max(1000) int maxUses,
            @Size(max = 200) String note,
            @Size(max = 16) String grantTier,
            @Min(0) @Max(3650) int grantDays,
            Instant expiresAt
    ) {}

    public record SurveySubmitRequest(
            @NotBlank @Size(max = 64) String campaignId,
            Map<String, Object> answers
    ) {}

    @GetMapping("/api/limits/me")
    public Map<String, Object> myLimits(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        List<Map<String, Object>> tiers = jdbc.queryForList(
                "SELECT ask_per_min, ask_per_day FROM tier_limits WHERE tier = ?", claims.tier());
        int askMin = tiers.isEmpty() ? 20 : ((Number) tiers.get(0).get("ask_per_min")).intValue();
        int askDay = tiers.isEmpty() ? 50 : ((Number) tiers.get(0).get("ask_per_day")).intValue();

        int bonusAskDay = 0;
        List<Map<String, Object>> overrides = jdbc.queryForList(
                "SELECT ask_per_min, ask_per_day, bonus_ask_day FROM user_limits WHERE user_id = ?", claims.userId());
        if (!overrides.isEmpty()) {
            if (overrides.get(0).get("ask_per_min") != null) {
                askMin = ((Number) overrides.get(0).get("ask_per_min")).intValue();
            }
            if (overrides.get(0).get("ask_per_day") != null) {
                askDay = ((Number) overrides.get(0).get("ask_per_day")).intValue();
            }
            if (overrides.get(0).get("bonus_ask_day") != null) {
                bonusAskDay = Math.max(0, ((Number) overrides.get(0).get("bonus_ask_day")).intValue());
            }
        }
        int effectiveAskDay = askDay > 0 ? askDay + bonusAskDay : askDay;
        long usedToday = rateLimitService.currentDayUsed("user", claims.subject());
        return Map.of(
                "tier", claims.tier(),
                "limits", Map.of("ask_per_min", askMin, "ask_per_day", effectiveAskDay, "bonus_ask_day", bonusAskDay),
                "usage", Map.of(
                        "asks_today", usedToday,
                        "remaining_today", effectiveAskDay > 0 ? Math.max(0, effectiveAskDay - usedToday) : -1
                )
        );
    }

    @PostMapping("/api/survey/submit")
    public Map<String, Object> submitSurvey(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @Valid @RequestBody SurveySubmitRequest body) throws Exception {
        var dec = rateLimitService.checkAndConsume("survey_submit", claims.subject(), 10, 30, true);
        if (!dec.allowed()) {
            throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "RATE_LIMITED", "提交过于频繁，请稍后再试");
        }
        String json = objectMapper.writeValueAsString(body.answers() == null ? Map.of() : body.answers());
        return surveyService.submitAndGrant(body.campaignId(), claims.userId(), claims.subject(), json);
    }

    @GetMapping("/api/admin/invites")
    @PreAuthorize("hasAnyRole('OPS','SUPER_ADMIN')")
    public Map<String, Object> listInvites(@RequestParam(defaultValue = "100") int limit) {
        int lim = Math.max(1, Math.min(limit, 200));
        // F-08 fix: NEVER return plaintext code_plain in list responses.
        var items = jdbc.queryForList(
                "SELECT id, code_hint, note, grant_tier, grant_days, max_uses, used_count, active, expires_at, created_at " +
                        "FROM invite_codes ORDER BY id DESC LIMIT ?",
                lim);
        return Map.of("items", items);
    }

    @PostMapping("/api/admin/invites")
    @PreAuthorize("hasRole('SUPER_ADMIN')")
    public Map<String, Object> createInvites(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @Valid @RequestBody CreateInviteBatchRequest body) {
        var created = inviteService.createBatch(
                body.count(), body.maxUses(), body.note(),
                body.grantTier(), body.grantDays(), body.expiresAt(),
                claims.subject());
        return Map.of("created", created);
    }
}
