package com.kaoyan.platform.auth;

import com.kaoyan.platform.config.BizException;
import com.kaoyan.platform.quota.RateLimitService;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.validation.Valid;
import jakarta.validation.constraints.Email;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseCookie;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.*;

import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.regex.Pattern;

@RestController
public class AuthController {
    private static final String REFRESH_COOKIE = "ky_platform_rt";
    private static final Pattern SAFE_IP = Pattern.compile("^[0-9a-fA-F.:]{3,45}$");

    private final JwksKeyManager jwksKeyManager;
    private final AuthService authService;
    private final SessionService sessionService;
    private final RateLimitService rateLimitService;
    private final boolean registerEnabled;
    private final String refreshCookiePath;
    private final boolean cookieSecure;
    private final java.util.Set<String> allowedOrigins;

    public AuthController(JwksKeyManager jwksKeyManager, AuthService authService,
                          SessionService sessionService, RateLimitService rateLimitService,
                          @Value("${kaoyan.auth.register-enabled:false}") boolean registerEnabled,
                          @Value("${kaoyan.auth.refresh-cookie-path:/api/v2/auth}") String refreshCookiePath,
                          @Value("${kaoyan.auth.cookie-secure:false}") boolean cookieSecure,
                          @Value("${kaoyan.auth.allowed-origins:}") String allowedOriginsCsv) {
        this.jwksKeyManager = jwksKeyManager;
        this.authService = authService;
        this.sessionService = sessionService;
        this.rateLimitService = rateLimitService;
        this.registerEnabled = registerEnabled;
        this.refreshCookiePath = (refreshCookiePath == null || refreshCookiePath.isBlank()) ? "/api/v2/auth" : refreshCookiePath.trim();
        this.cookieSecure = cookieSecure;
        this.allowedOrigins = java.util.Arrays.stream((allowedOriginsCsv == null ? "" : allowedOriginsCsv).split(","))
                .map(String::trim).filter(s -> !s.isEmpty()).map(String::toLowerCase)
                .collect(java.util.stream.Collectors.toUnmodifiableSet());
    }

    public record LoginRequest(
            @NotBlank @Size(min = 1, max = 32) String username,
            @NotBlank @Size(min = 1, max = 128) String password
    ) {}

    public record RegisterRequest(
            @NotBlank @Size(min = 3, max = 20) String username,
            @NotBlank @Size(min = 8, max = 128) String password,
            @Email @Size(max = 254) String email,
            @Size(max = 64) String inviteCode
    ) {}

    public record ChangePasswordRequest(
            @NotBlank @Size(max = 128) String oldPassword,
            @NotBlank @Size(min = 8, max = 128) String newPassword
    ) {}

    @GetMapping("/.well-known/jwks.json")
    public Map<String, Object> jwks() {
        return jwksKeyManager.publicJwksJson();
    }

    @PostMapping("/api/auth/login")
    public AuthService.AuthResult login(@Valid @RequestBody LoginRequest body,
                                        HttpServletRequest req, HttpServletResponse res) {
        String ip = clientIp(req);
        String userKey = body.username().trim().toLowerCase();
        enforceLimit("auth_login", ip, 60, 2000);
        // NEW-02 fix: keep strict per-username limit against distributed IP brute-force while tolerating campus NAT.
        enforceLimit("auth_login_user", userKey, 10, 60);
        var pair = authService.login(body.username(), body.password(), false, req.getHeader("User-Agent"), ip);
        setRefreshCookie(req, res, pair.refreshToken());
        return pair.result();
    }

    @PostMapping("/api/admin/auth/login")
    public AuthService.AuthResult adminLogin(@Valid @RequestBody LoginRequest body,
                                             HttpServletRequest req, HttpServletResponse res) {
        String ip = clientIp(req);
        String userKey = body.username().trim().toLowerCase();
        enforceLimit("admin_login", ip, 5, 60);
        enforceLimit("admin_login_user", userKey, 5, 30);
        var pair = authService.login(body.username(), body.password(), true, req.getHeader("User-Agent"), ip);
        setRefreshCookie(req, res, pair.refreshToken());
        return pair.result();
    }

    @PostMapping("/api/auth/refresh")
    public AuthService.AuthResult refresh(
            @CookieValue(value = REFRESH_COOKIE, required = false) String refreshToken,
            HttpServletRequest req, HttpServletResponse res) {
        assertSameOriginForCookie(req);
        String ip = clientIp(req);
        enforceLimit("auth_refresh", ip, 180, 5000);
        try {
            var pair = authService.refresh(refreshToken);
            setRefreshCookie(req, res, pair.refreshToken());
            return pair.result();
        } catch (BizException ex) {
            if (ex.getStatus() == HttpStatus.UNAUTHORIZED) {
                clearRefreshCookie(req, res);
            }
            throw ex;
        }
    }

    @PostMapping("/api/auth/register")
    public AuthService.AuthResult register(
            @Valid @RequestBody RegisterRequest body,
            @RequestHeader(value = "Idempotency-Key", required = false) @Size(max = 128) String idemKey,
            HttpServletRequest req, HttpServletResponse res) {
        if (!registerEnabled) {
            throw new BizException(HttpStatus.FORBIDDEN, "REGISTER_DISABLED", "注册入口暂未开放");
        }
        String ip = clientIp(req);
        enforceLimit("auth_register", ip, 30, 200);
        var pair = authService.register(
                body.username(), body.password(), body.email(), body.inviteCode(),
                idemKey, req.getHeader("User-Agent"), ip);
        setRefreshCookie(req, res, pair.refreshToken());
        return pair.result();
    }

    @GetMapping("/api/auth/me")
    public Map<String, Object> me(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        return Map.of(
                "owner", claims.subject(),
                "user_id", claims.userId(),
                "role", claims.role(),
                "tier", claims.tier(),
                "sid", claims.sessionId()
        );
    }

    @PostMapping("/api/auth/password")
    public Map<String, Object> changePassword(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @Valid @RequestBody ChangePasswordRequest body,
            HttpServletRequest req, HttpServletResponse res) {
        enforceLimit("auth_pwd_user", String.valueOf(claims.userId()), 3, 10);
        enforceLimit("auth_pwd_ip", clientIp(req), 5, 30);
        String uname = claims.subject().startsWith("u:") ? claims.subject().substring(2) : claims.subject();
        authService.changePassword(claims.userId(), uname, body.oldPassword(), body.newPassword());
        clearRefreshCookie(req, res);
        return Map.of("ok", true);
    }

    @GetMapping("/api/sessions")
    public Map<String, Object> listSessions(@AuthenticationPrincipal JwtService.VerifiedClaims claims) {
        List<Map<String, Object>> items = sessionService.listSessions(claims.userId(), claims.sessionId());
        return Map.of("items", items);
    }

    @DeleteMapping("/api/sessions/{sid}")
    public Map<String, Object> kickSession(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @PathVariable String sid,
            HttpServletRequest req, HttpServletResponse res) {
        sessionService.revokeSessionOwned(claims.userId(), sid);
        if (sid.equals(claims.sessionId())) {
            clearRefreshCookie(req, res);
        }
        return Map.of("ok", true, "revoked_sid", sid);
    }

    @PostMapping("/api/auth/logout")
    public Map<String, Object> logout(
            @AuthenticationPrincipal JwtService.VerifiedClaims claims,
            @CookieValue(value = REFRESH_COOKIE, required = false) String refreshToken,
            HttpServletRequest req, HttpServletResponse res) {
        if (claims == null && refreshToken != null && !refreshToken.isBlank()) {
            assertSameOriginForCookie(req);
        }
        // F-R4-09: rate-limit permitAll() logout against unauthenticated Redis GET floods.
        enforceLimit("auth_logout", clientIp(req), 120, 2000);
        if (claims != null) {
            try {
                sessionService.revokeSessionOwned(claims.userId(), claims.sessionId());
            } catch (BizException ignored) {
                // already revoked
            }
        } else if (refreshToken != null && !refreshToken.isBlank()) {
            sessionService.revokeByRefreshToken(refreshToken);
        }
        clearRefreshCookie(req, res);
        return Map.of("ok", true);
    }

    private void assertSameOriginForCookie(HttpServletRequest req) {
        String sfs = req.getHeader("Sec-Fetch-Site");
        if ("cross-site".equalsIgnoreCase(sfs)) {
            throw new BizException(HttpStatus.FORBIDDEN, "CSRF_ORIGIN_DENIED", "跨站请求已被拒绝");
        }
        String origin = req.getHeader("Origin");
        if (origin != null && !origin.isBlank()) {
            String norm = origin.trim().toLowerCase();
            if (allowedOrigins.contains(norm)) {
                return;
            }
            String proto = req.getHeader("X-Forwarded-Proto");
            String effProto = (proto != null && !proto.isBlank()) ? proto.trim().toLowerCase() : req.getScheme().toLowerCase();
            String host = req.getHeader("Host");
            if (host != null && norm.equals(effProto + "://" + host.trim().toLowerCase())) {
                return;
            }
            throw new BizException(HttpStatus.FORBIDDEN, "CSRF_ORIGIN_DENIED", "请求来源不合法");
        }
    }

    private void setRefreshCookie(HttpServletRequest req, HttpServletResponse res, String token) {
        boolean secure = cookieSecure || "https".equalsIgnoreCase(req.getHeader("X-Forwarded-Proto")) || req.isSecure();
        ResponseCookie cookie = ResponseCookie.from(REFRESH_COOKIE, token)
                .httpOnly(true)
                .secure(secure)
                .sameSite("Lax")
                .path(refreshCookiePath)
                .maxAge(Duration.ofSeconds(sessionService.getRefreshTtlSeconds()))
                .build();
        res.addHeader(HttpHeaders.SET_COOKIE, cookie.toString());
    }

    private void clearRefreshCookie(HttpServletRequest req, HttpServletResponse res) {
        boolean secure = cookieSecure || "https".equalsIgnoreCase(req.getHeader("X-Forwarded-Proto")) || req.isSecure();
        ResponseCookie cookie = ResponseCookie.from(REFRESH_COOKIE, "")
                .httpOnly(true)
                .secure(secure)
                .sameSite("Lax")
                .path(refreshCookiePath)
                .maxAge(0)
                .build();
        res.addHeader(HttpHeaders.SET_COOKIE, cookie.toString());
    }

    private void enforceLimit(String scope, String id, int minLimit, int dayLimit) {
        var dec = rateLimitService.checkAndConsume(scope, id, minLimit, dayLimit, false);
        if (!dec.allowed()) {
            throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "RATE_LIMITED",
                    "请求过于频繁，请 " + Math.max(1, dec.retryAfterSeconds()) + " 秒后再试");
        }
    }

    /**
     * NEW-02 fix: NEVER trust leftmost spoofable X-Forwarded-For; only trust
     * X-Verified-Client-IP from loopback proxy and validate strict IPv4/IPv6 syntax.
     */
    static String clientIp(HttpServletRequest req) {
        String remote = req.getRemoteAddr();
        if ("127.0.0.1".equals(remote) || "0:0:0:0:0:0:0:1".equals(remote) || "::1".equals(remote)) {
            String verified = req.getHeader("X-Verified-Client-IP");
            if (verified != null) {
                String trimmed = verified.trim();
                if (SAFE_IP.matcher(trimmed).matches()) {
                    return trimmed;
                }
            }
        }
        return remote == null ? "unknown" : remote;
    }
}
