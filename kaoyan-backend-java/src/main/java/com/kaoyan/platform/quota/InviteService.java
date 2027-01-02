package com.kaoyan.platform.quota;

import com.kaoyan.platform.config.BizException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.env.Environment;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.*;

/**
 * Invite issuance & atomic redemption.
 * F-02 fix: idempotency check strictly binds (user_id, code_hash, idem_key).
 * F-08 fix: never persists plaintext code_plain to DB; fails fast if invite secret is empty/weak in prod.
 */
@Service
public class InviteService {
    private static final String ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    private static final SecureRandom RNG = new SecureRandom();

    private final JdbcTemplate jdbc;
    private final byte[] inviteSecret;
    private final boolean inviteRequired;

    public record RedeemResult(String codeHashPrefix, String grantTier, int grantDays, boolean replayed) {}

    public InviteService(
            JdbcTemplate jdbc,
            @Value("${kaoyan.auth.invite-secret:}") String inviteSecret,
            @Value("${kaoyan.auth.require-invite:true}") boolean inviteRequired,
            Environment env) {
        this.jdbc = jdbc;
        boolean isProd = Arrays.asList(env.getActiveProfiles()).contains("prod")
                || "prod".equalsIgnoreCase(env.getProperty("KAOYAN_ENV", ""));
        byte[] keyBytes = inviteSecret == null ? new byte[0] : inviteSecret.getBytes(StandardCharsets.UTF_8);
        if (keyBytes.length == 0 || (isProd && keyBytes.length < 32)) {
            throw new IllegalStateException("KAUYAN_INVITE_SECRET must be set (>=32 UTF-8 bytes in prod)");
        }
        this.inviteSecret = keyBytes;
        this.inviteRequired = inviteRequired;
    }

    public boolean isInviteRequired() {
        return inviteRequired;
    }

    public String normalizeCode(String raw) {
        return raw == null ? "" : raw.replaceAll("[\\s-]", "").toUpperCase(Locale.ROOT);
    }

    public String hashCode(String raw) {
        String norm = normalizeCode(raw);
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(inviteSecret, "HmacSHA256"));
            byte[] out = mac.doFinal(norm.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder(out.length * 2);
            for (byte b : out) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            throw new IllegalStateException("HMAC failure", e);
        }
    }

    /**
     * Read-only pre-flight check invoked BEFORE burning Argon2id CPU/heap permits on bogus invite codes.
     */
    public void validateInviteUsable(String rawCode) {
        String norm = normalizeCode(rawCode);
        if (norm.isEmpty()) {
            throw new BizException(HttpStatus.BAD_REQUEST, "INVALID_INVITE", "邀请码无效或已用完");
        }
        String ch = hashCode(norm);
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT id FROM invite_codes WHERE code_hash = ? AND active = 1 AND used_count < max_uses " +
                        "AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP(3))",
                ch);
        if (rows.isEmpty()) {
            throw new BizException(HttpStatus.BAD_REQUEST, "INVALID_INVITE", "邀请码无效或已用完");
        }
    }

    @Transactional
    public RedeemResult redeemInTx(String rawCode, long userId, String username, String idempotencyKey) {
        String norm = normalizeCode(rawCode);
        if (norm.isEmpty()) {
            throw new BizException(HttpStatus.BAD_REQUEST, "INVALID_INVITE", "邀请码无效或已用完");
        }
        String ch = hashCode(norm);

        // Strict idempotency check: MUST match same user_id AND same code_hash (blocks cross-user VIP replay!).
        if (idempotencyKey != null && !idempotencyKey.isBlank()) {
            List<Map<String, Object>> existing = jdbc.queryForList(
                    "SELECT r.code_hash, c.grant_tier, c.grant_days FROM invite_redemptions r " +
                            "JOIN invite_codes c ON r.code_hash = c.code_hash " +
                            "WHERE r.idem_key = ? AND r.user_id = ? AND r.code_hash = ?",
                    idempotencyKey, userId, ch);
            if (!existing.isEmpty()) {
                Map<String, Object> m = existing.get(0);
                return new RedeemResult(
                        String.valueOf(m.get("code_hash")).substring(0, 8),
                        String.valueOf(m.get("grant_tier")),
                        ((Number) m.get("grant_days")).intValue(),
                        true);
            }
        }

        // Atomic conditional UPDATE prevents overselling under arbitrary concurrency.
        int updated = jdbc.update(
                "UPDATE invite_codes SET used_count = used_count + 1 " +
                        "WHERE code_hash = ? AND active = 1 AND used_count < max_uses " +
                        "AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP(3))",
                ch);
        if (updated != 1) {
            throw new BizException(HttpStatus.BAD_REQUEST, "INVALID_INVITE", "邀请码无效或已用完");
        }

        try {
            jdbc.update(
                    "INSERT INTO invite_redemptions(code_hash, user_id, username, idem_key) VALUES(?,?,?,?)",
                    ch, userId, username, (idempotencyKey == null || idempotencyKey.isBlank()) ? null : idempotencyKey);
        } catch (DuplicateKeyException ex) {
            throw new BizException(HttpStatus.CONFLICT, "INVITE_ALREADY_REDEEMED", "该邀请码或幂等键已使用");
        }

        Map<String, Object> codeRow = jdbc.queryForMap(
                "SELECT grant_tier, grant_days FROM invite_codes WHERE code_hash = ?", ch);
        return new RedeemResult(
                ch.substring(0, 8),
                String.valueOf(codeRow.get("grant_tier")),
                ((Number) codeRow.get("grant_days")).intValue(),
                false);
    }

    @Transactional
    public List<Map<String, Object>> createBatch(int count, int maxUses, String note,
                                                 String grantTier, int grantDays,
                                                 Instant expiresAt, String actor) {
        int n = Math.max(1, Math.min(count, 100));
        int uses = Math.max(1, Math.min(maxUses, 1000));
        String tier = "VIP".equalsIgnoreCase(grantTier) ? "VIP" : "USER";
        List<Map<String, Object>> created = new ArrayList<>();
        for (int i = 0; i < n; i++) {
            String plain = generateCode();
            String ch = hashCode(plain);
            String hint = plain.substring(0, 4) + "****";
            // Never store plaintext code in DB; return it ONLY once in creation response.
            jdbc.update(
                    "INSERT INTO invite_codes(code_hash, code_plain, code_hint, note, grant_tier, grant_days, max_uses, expires_at, created_by) " +
                            "VALUES(?,NULL,?,?,?,?,?,?,?)",
                    ch, hint, note, tier, Math.max(0, grantDays), uses,
                    expiresAt == null ? null : Timestamp.from(expiresAt), actor);
            created.add(Map.of(
                    "code", plain,
                    "hint", hint,
                    "grant_tier", tier,
                    "grant_days", Math.max(0, grantDays),
                    "max_uses", uses
            ));
        }
        jdbc.update(
                "INSERT INTO admin_audit(actor, action, target, detail) VALUES(?,?,?,?)",
                actor, "invite.create_batch", "count=" + n, "tier=" + tier + " days=" + grantDays + " uses=" + uses);
        return created;
    }

    private static String generateCode() {
        StringBuilder sb = new StringBuilder(12);
        for (int i = 0; i < 12; i++) {
            if (i == 4 || i == 8) sb.append('-');
            sb.append(ALPHABET.charAt(RNG.nextInt(ALPHABET.length())));
        }
        return sb.toString();
    }
}
