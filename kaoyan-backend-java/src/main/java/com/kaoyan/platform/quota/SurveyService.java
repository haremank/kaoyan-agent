package com.kaoyan.platform.quota;

import com.kaoyan.platform.config.BizException;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;

/**
 * Simple campaign & survey reward service.
 * F-15 fix: enforces campaign starts_at / ends_at time window and caps payload JSON size <= 8192 bytes.
 */
@Service
public class SurveyService {
    private static final int MAX_PAYLOAD_BYTES = 8192;
    private final JdbcTemplate jdbc;

    public SurveyService(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    @Transactional
    public Map<String, Object> submitAndGrant(String campaignId, long userId, String owner, String payloadJson) {
        if (payloadJson != null && payloadJson.getBytes(StandardCharsets.UTF_8).length > MAX_PAYLOAD_BYTES) {
            throw new BizException(HttpStatus.BAD_REQUEST, "PAYLOAD_TOO_LARGE", "问卷内容过大");
        }
        List<Map<String, Object>> camps = jdbc.queryForList(
                "SELECT campaign_id, reward_ask_day FROM campaigns " +
                        "WHERE campaign_id = ? AND status = 'ACTIVE' " +
                        "AND (starts_at IS NULL OR starts_at <= CURRENT_TIMESTAMP(3)) " +
                        "AND (ends_at IS NULL OR ends_at > CURRENT_TIMESTAMP(3))",
                campaignId);
        if (camps.isEmpty()) {
            throw new BizException(HttpStatus.BAD_REQUEST, "CAMPAIGN_CLOSED", "问卷活动不存在或已结束");
        }
        int reward = ((Number) camps.get(0).get("reward_ask_day")).intValue();

        try {
            jdbc.update(
                    "INSERT INTO survey_responses(campaign_id, owner, payload_json, reward_granted, reward_delta) " +
                            "VALUES(?,?,CAST(? AS JSON),1,?)",
                    campaignId, owner, payloadJson, reward);
        } catch (DuplicateKeyException ex) {
            return Map.of("ok", true, "duplicate", true, "reward_granted", false, "reward_delta", 0);
        }

        Integer baseDay = jdbc.queryForObject(
                "SELECT COALESCE(ul.ask_per_day, t.ask_per_day) FROM users u " +
                        "LEFT JOIN user_limits ul ON ul.user_id = u.id " +
                        "JOIN tier_limits t ON t.tier = LOWER(IF(u.role IN ('OPS','SUPER_ADMIN'), 'admin', u.role)) " +
                        "WHERE u.id = ?",
                Integer.class, userId);
        if (baseDay != null && baseDay > 0) {
            int newDay = baseDay + reward;
            jdbc.update(
                    "INSERT INTO user_limits(user_id, ask_per_min, ask_per_day) VALUES(?, NULL, ?) " +
                            "ON DUPLICATE KEY UPDATE ask_per_day = ?",
                    userId, newDay, newDay);
        }

        return Map.of("ok", true, "duplicate", false, "reward_granted", true, "reward_delta", reward);
    }
}
