package com.kaoyan.platform.auth;

import com.kaoyan.platform.config.BizException;
import com.kaoyan.platform.quota.InviteService;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.support.GeneratedKeyHolder;
import org.springframework.jdbc.support.KeyHolder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.support.TransactionTemplate;

import java.sql.PreparedStatement;
import java.sql.Statement;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;

@Service
public class AuthService {
    // F-R4-03: bound concurrent pure-Java Argon2id (~19 MB heap each) to cap peak heap at ~76 MB inside -Xmx256m.
    private static final int MAX_CONCURRENT_ARGON2 = 4;
    private static final long ARGON2_ACQUIRE_TIMEOUT_MS = 2_000L;
    private static final String DUMMY_ARGON2_HASH =
            "$argon2id$v=19$m=19456,t=2,p=1$ifcu0v5W4XgDA+u4mTiC1A$k3cuxnsE5UfJUDTDiDuTza9i8B9h2xl9bSocdGLzy3E";

    private final JdbcTemplate jdbc;
    private final PasswordEncoder passwordEncoder;
    private final JwtService jwtService;
    private final SessionService sessionService;
    private final InviteService inviteService;
    private final TransactionTemplate tx;
    private final Semaphore argon2Permits = new Semaphore(MAX_CONCURRENT_ARGON2, true);

    public record AuthResult(String accessToken, long expiresIn, String sessionId, Map<String, Object> user) {}
    public record AuthSessionPair(AuthResult result, String refreshToken) {}

    public AuthService(JdbcTemplate jdbc,
                       PasswordEncoder passwordEncoder,
                       JwtService jwtService,
                       SessionService sessionService,
                       InviteService inviteService,
                       org.springframework.transaction.PlatformTransactionManager txManager) {
        this.jdbc = jdbc;
        this.passwordEncoder = passwordEncoder;
        this.jwtService = jwtService;
        this.sessionService = sessionService;
        this.inviteService = inviteService;
        this.tx = new TransactionTemplate(txManager);
    }

    public AuthSessionPair login(String username, String password, boolean allowPrivileged,
                                 String userAgent, String clientIp) {
        String key = username.trim().toLowerCase();
        // NEW-01 fix: evaluate vip_expired directly in MySQL (avoids Timestamp vs LocalDateTime bug!).
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT id, username, password_hash, role, status, token_version, " +
                        "(vip_expires_at IS NOT NULL AND vip_expires_at < CURRENT_TIMESTAMP(3)) AS vip_expired " +
                        "FROM users WHERE username_key = ?",
                key);
        if (rows.isEmpty()) {
            // F-R4-09: dummy Argon2id check minimizes username-enumeration timing oracle (~1ms vs ~64ms).
            verifyPasswordBounded(password, DUMMY_ARGON2_HASH);
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_CREDENTIALS", "用户名或密码错误");
        }
        Map<String, Object> u = rows.get(0);
        String hash = String.valueOf(u.get("password_hash"));
        if (!verifyPasswordBounded(password, hash)) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_CREDENTIALS", "用户名或密码错误");
        }
        if (!"ACTIVE".equals(String.valueOf(u.get("status")))) {
            throw new BizException(HttpStatus.FORBIDDEN, "ACCOUNT_DISABLED", "账号已停用");
        }
        long userId = ((Number) u.get("id")).longValue();
        String realName = String.valueOf(u.get("username"));
        String role = String.valueOf(u.get("role"));
        int ver = ((Number) u.get("token_version")).intValue();

        if (!allowPrivileged && ("OPS".equals(role) || "SUPER_ADMIN".equals(role))) {
            throw new BizException(HttpStatus.FORBIDDEN, "ADMIN_LOGIN_RESTRICTED", "管理账号请通过内网管理台登录");
        }

        Object expiredRaw = u.get("vip_expired");
        boolean vipExpired = expiredRaw instanceof Number n ? n.intValue() == 1 : Boolean.TRUE.equals(expiredRaw);
        if ("VIP".equals(role) && vipExpired) {
            role = "USER";
            jdbc.update("UPDATE users SET role = 'USER' WHERE id = ?", userId);
        }

        jdbc.update("UPDATE users SET last_login_at = CURRENT_TIMESTAMP(3) WHERE id = ?", userId);
        // F-R4-07: create session + refresh token atomically inside one Redis Lua script.
        var created = sessionService.createSessionWithRefresh(userId, realName, userAgent, clientIp);
        String token = jwtService.issueAccessToken(realName, userId, role, created.sessionId(), ver);

        return new AuthSessionPair(
                new AuthResult(token, jwtService.getAccessTtlSeconds(), created.sessionId(), Map.of(
                        "id", userId, "owner", "u:" + realName, "name", realName, "role", role)),
                created.refreshToken()
        );
    }

    private boolean verifyPasswordBounded(String raw, String encoded) {
        boolean acquired = false;
        try {
            acquired = argon2Permits.tryAcquire(ARGON2_ACQUIRE_TIMEOUT_MS, TimeUnit.MILLISECONDS);
            if (!acquired) {
                throw new BizException(HttpStatus.SERVICE_UNAVAILABLE, "AUTH_BUSY", "登录请求繁忙，请稍后重试");
            }
            return passwordEncoder.matches(raw, encoded);
        } catch (InterruptedException ie) {
            Thread.currentThread().interrupt();
            throw new BizException(HttpStatus.SERVICE_UNAVAILABLE, "AUTH_BUSY", "登录请求被中断，请重试");
        } finally {
            if (acquired) argon2Permits.release();
        }
    }

    private String encodePasswordBounded(String raw) {
        boolean acquired = false;
        try {
            acquired = argon2Permits.tryAcquire(ARGON2_ACQUIRE_TIMEOUT_MS, TimeUnit.MILLISECONDS);
            if (!acquired) {
                throw new BizException(HttpStatus.SERVICE_UNAVAILABLE, "AUTH_BUSY", "请求繁忙，请稍后重试");
            }
            return passwordEncoder.encode(raw);
        } catch (InterruptedException ie) {
            Thread.currentThread().interrupt();
            throw new BizException(HttpStatus.SERVICE_UNAVAILABLE, "AUTH_BUSY", "请求被中断，请重试");
        } finally {
            if (acquired) argon2Permits.release();
        }
    }

    public AuthSessionPair refresh(String oldRefreshToken) {
        var rotated = sessionService.rotateRefreshToken(oldRefreshToken);
        List<Map<String, Object>> rows = jdbc.queryForList(
                "SELECT id, username, role, status, token_version, " +
                        "(vip_expires_at IS NOT NULL AND vip_expires_at < CURRENT_TIMESTAMP(3)) AS vip_expired " +
                        "FROM users WHERE id = ?",
                rotated.userId());
        if (rows.isEmpty() || !"ACTIVE".equals(String.valueOf(rows.get(0).get("status")))) {
            sessionService.revokeSessionOwned(rotated.userId(), rotated.sessionId());
            throw new BizException(HttpStatus.UNAUTHORIZED, "ACCOUNT_INACTIVE", "账号不可用，请重新登录");
        }
        Map<String, Object> u = rows.get(0);
        String realName = String.valueOf(u.get("username"));
        String role = String.valueOf(u.get("role"));
        int ver = ((Number) u.get("token_version")).intValue();
        Object expiredRaw = u.get("vip_expired");
        boolean vipExpired = expiredRaw instanceof Number n ? n.intValue() == 1 : Boolean.TRUE.equals(expiredRaw);
        if ("VIP".equals(role) && vipExpired) {
            role = "USER";
            jdbc.update("UPDATE users SET role = 'USER' WHERE id = ?", rotated.userId());
        }
        String token = jwtService.issueAccessToken(realName, rotated.userId(), role, rotated.sessionId(), ver);
        return new AuthSessionPair(
                new AuthResult(token, jwtService.getAccessTtlSeconds(), rotated.sessionId(), Map.of(
                        "id", rotated.userId(), "owner", "u:" + realName, "name", realName, "role", role)),
                rotated.newRefreshToken()
        );
    }

    public AuthSessionPair register(String username, String password, String email,
                                    String inviteCode, String idempotencyKey,
                                    String userAgent, String clientIp) {
        String cleanUser = username.trim();
        String key = cleanUser.toLowerCase();
        String cleanEmail = (email == null || email.isBlank()) ? null : email.trim().toLowerCase();
        // KY-SEP-P0 + Wave 6: Reject missing/invalid invite AND duplicate username BEFORE burning an Argon2id permit (~19MB heap + CPU).
        boolean hasInvite = inviteCode != null && !inviteCode.isBlank();
        if (!hasInvite && inviteService.isInviteRequired()) {
            throw new BizException(HttpStatus.BAD_REQUEST, "INVITE_REQUIRED", "当前注册需要有效邀请码");
        }
        if (hasInvite) {
            inviteService.validateInviteUsable(inviteCode);
        }
        Integer dupCount = jdbc.queryForObject(
                "SELECT COUNT(*) FROM users WHERE username_key = ?", Integer.class, key);
        if (dupCount != null && dupCount > 0) {
            throw new BizException(HttpStatus.CONFLICT, "DUPLICATE_USER", "用户名已被占用");
        }
        String hash = encodePasswordBounded(password);

        Object[] regResult = tx.execute(status -> {
            KeyHolder kh = new GeneratedKeyHolder();
            try {
                jdbc.update(con -> {
                    PreparedStatement ps = con.prepareStatement(
                            "INSERT INTO users(username, username_key, password_hash, role, status, token_version, email, email_verified) " +
                                    "VALUES(?, ?, ?, 'USER', 'ACTIVE', 1, ?, 0)",
                            Statement.RETURN_GENERATED_KEYS);
                    ps.setString(1, cleanUser);
                    ps.setString(2, key);
                    ps.setString(3, hash);
                    ps.setString(4, cleanEmail);
                    return ps;
                }, kh);
            } catch (DuplicateKeyException ex) {
                throw new BizException(HttpStatus.CONFLICT, "DUPLICATE_USER", "用户名已被占用");
            }
            Number newIdNum = kh.getKey();
            if (newIdNum == null) {
                throw new IllegalStateException("Failed to obtain generated user ID");
            }
            long uid = newIdNum.longValue();
            String r = "USER";
            if (inviteCode != null && !inviteCode.isBlank()) {
                var redeemed = inviteService.redeemInTx(inviteCode, uid, cleanUser, idempotencyKey);
                r = redeemed.grantTier();
                if ("VIP".equals(r) && redeemed.grantDays() > 0) {
                    jdbc.update(
                            "UPDATE users SET invited_by = ?, role = ?, vip_expires_at = DATE_ADD(CURRENT_TIMESTAMP(3), INTERVAL ? DAY) WHERE id = ?",
                            redeemed.codeHashPrefix(), r, redeemed.grantDays(), uid);
                } else {
                    jdbc.update("UPDATE users SET invited_by = ?, role = ? WHERE id = ?",
                            redeemed.codeHashPrefix(), r, uid);
                }
            } else if (inviteService.isInviteRequired()) {
                throw new BizException(HttpStatus.BAD_REQUEST, "INVITE_REQUIRED", "当前注册需要有效邀请码");
            }
            return new Object[]{uid, r};
        });
        long userId = (Long) regResult[0];
        String role = (String) regResult[1];

        // F-R4-07: atomic session + refresh creation.
        var created = sessionService.createSessionWithRefresh(userId, cleanUser, userAgent, clientIp);
        String token = jwtService.issueAccessToken(cleanUser, userId, role, created.sessionId(), 1);
        return new AuthSessionPair(
                new AuthResult(token, jwtService.getAccessTtlSeconds(), created.sessionId(), Map.of(
                        "id", userId, "owner", "u:" + cleanUser, "name", cleanUser, "role", role)),
                created.refreshToken()
        );
    }

    public void changePassword(long userId, String username, String oldPassword, String newPassword) {
        String currentHash = jdbc.queryForObject(
                "SELECT password_hash FROM users WHERE id = ?", String.class, userId);
        if (currentHash == null || !verifyPasswordBounded(oldPassword, currentHash)) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_CREDENTIALS", "原密码错误");
        }
        String nextHash = encodePasswordBounded(newPassword);
        Integer newVer = tx.execute(status -> {
            jdbc.update("UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
                    nextHash, userId);
            return jdbc.queryForObject(
                    "SELECT token_version FROM users WHERE id = ?", Integer.class, userId);
        });
        sessionService.revokeAllSessions(userId, username, newVer == null ? 2 : newVer);
    }
}
