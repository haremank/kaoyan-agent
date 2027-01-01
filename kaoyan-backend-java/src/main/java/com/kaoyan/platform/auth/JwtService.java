package com.kaoyan.platform.auth;

import com.nimbusds.jose.JOSEObjectType;
import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.crypto.RSASSASigner;
import com.nimbusds.jose.crypto.RSASSAVerifier;
import com.nimbusds.jwt.JWTClaimsSet;
import com.nimbusds.jwt.SignedJWT;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

import java.time.Instant;
import java.util.Date;
import java.util.Set;
import java.util.UUID;

@Service
public class JwtService {
    private static final Set<String> VALID_ROLES = Set.of("USER", "VIP", "OPS", "SUPER_ADMIN");

    private final JwksKeyManager keyManager;
    private final String issuer;
    private final String audience;
    private final long accessTtlSeconds;

    public record VerifiedClaims(
            String subject,
            long userId,
            String role,
            String tier,
            String sessionId,
            int tokenVersion,
            String jti,
            Instant expiresAt
    ) {}

    public JwtService(
            JwksKeyManager keyManager,
            @Value("${kaoyan.auth.issuer:kaoyan-backend-java}") String issuer,
            @Value("${kaoyan.auth.access-ttl-seconds:900}") long accessTtlSeconds) {
        this(keyManager, issuer, "kaoyan-api", accessTtlSeconds);
    }

    @org.springframework.beans.factory.annotation.Autowired
    public JwtService(
            JwksKeyManager keyManager,
            @Value("${kaoyan.auth.issuer:kaoyan-backend-java}") String issuer,
            @Value("${kaoyan.auth.audience:kaoyan-api}") String audience,
            @Value("${kaoyan.auth.access-ttl-seconds:900}") long accessTtlSeconds) {
        this.keyManager = keyManager;
        this.issuer = issuer;
        this.audience = (audience == null || audience.isBlank()) ? "kaoyan-api" : audience.trim();
        this.accessTtlSeconds = accessTtlSeconds;
    }

    public long getAccessTtlSeconds() {
        return accessTtlSeconds;
    }

    public String issueAccessToken(String username, long userId, String role, String sessionId, int tokenVersion) {
        try {
            Instant now = Instant.now();
            Instant exp = now.plusSeconds(accessTtlSeconds);
            String tier = switch (role) {
                case "VIP" -> "vip";
                case "OPS", "SUPER_ADMIN" -> "admin";
                default -> "user";
            };
            JWTClaimsSet claims = new JWTClaimsSet.Builder()
                    .issuer(issuer)
                    .audience(audience)
                    .subject("u:" + username)
                    .issueTime(Date.from(now))
                    .expirationTime(Date.from(exp))
                    .jwtID(UUID.randomUUID().toString())
                    .claim("token_use", "access")
                    .claim("uid", userId)
                    .claim("role", role)
                    .claim("tier", tier)
                    .claim("sid", sessionId)
                    .claim("ver", tokenVersion)
                    .build();
            JWSHeader header = new JWSHeader.Builder(JWSAlgorithm.RS256)
                    .keyID(keyManager.getSigningKey().getKeyID())
                    .type(JOSEObjectType.JWT)
                    .build();
            SignedJWT jwt = new SignedJWT(header, claims);
            jwt.sign(new RSASSASigner(keyManager.getSigningKey()));
            return jwt.serialize();
        } catch (Exception e) {
            throw new IllegalStateException("Failed to sign access JWT", e);
        }
    }

    public VerifiedClaims verify(String token) {
        try {
            SignedJWT jwt = SignedJWT.parse(token);
            if (!JWSAlgorithm.RS256.equals(jwt.getHeader().getAlgorithm())) {
                return null;
            }
            if (!jwt.verify(new RSASSAVerifier(keyManager.getPublicKey()))) {
                return null;
            }
            JWTClaimsSet c = jwt.getJWTClaimsSet();
            if (!issuer.equals(c.getIssuer())) {
                return null;
            }
            if (c.getAudience() == null || !c.getAudience().contains(audience)) {
                return null;
            }
            if (!"access".equals(String.valueOf(c.getClaim("token_use")))) {
                return null;
            }
            Date exp = c.getExpirationTime();
            if (exp == null || exp.toInstant().isBefore(Instant.now())) {
                return null;
            }
            // F-05 fix: strictly validate required claims instead of defaulting to 0L / "null".
            String sub = c.getSubject();
            String jti = c.getJWTID();
            Object uidRaw = c.getClaim("uid");
            Object roleRaw = c.getClaim("role");
            Object tierRaw = c.getClaim("tier");
            Object sidRaw = c.getClaim("sid");
            Object verRaw = c.getClaim("ver");
            if (sub == null || sub.isBlank() || jti == null || jti.isBlank()) return null;
            if (!(uidRaw instanceof Number uidNum) || uidNum.longValue() <= 0L) return null;
            if (!(roleRaw instanceof String role) || !VALID_ROLES.contains(role)) return null;
            if (!(tierRaw instanceof String tier) || tier.isBlank()) return null;
            if (!(sidRaw instanceof String sid) || sid.isBlank()) return null;
            if (!(verRaw instanceof Number verNum) || verNum.intValue() < 1) return null;

            return new VerifiedClaims(
                    sub, uidNum.longValue(), role, tier, sid, verNum.intValue(), jti, exp.toInstant()
            );
        } catch (Exception e) {
            return null;
        }
    }
}
