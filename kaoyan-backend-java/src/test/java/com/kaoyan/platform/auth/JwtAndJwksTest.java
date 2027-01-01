package com.kaoyan.platform.auth;

import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class JwtAndJwksTest {

    @Test
    void issuesAndVerifiesRs256JwtWithoutLeakingPrivateKey() throws Exception {
        JwksKeyManager km = new JwksKeyManager("", "test-kid-1", new MockEnvironment());
        JwtService svc = new JwtService(km, "kaoyan-backend-java", 900);

        String tok = svc.issueAccessToken("alice", 42L, "VIP", "sid1234567890ab", 3);
        assertNotNull(tok);

        JwtService.VerifiedClaims claims = svc.verify(tok);
        assertNotNull(claims);
        assertEquals("u:alice", claims.subject());
        assertEquals(42L, claims.userId());
        assertEquals("VIP", claims.role());
        assertEquals("vip", claims.tier());
        assertEquals("sid1234567890ab", claims.sessionId());
        assertEquals(3, claims.tokenVersion());

        // Ensure /.well-known/jwks.json never leaks private RSA parameters.
        Map<String, Object> jwks = km.publicJwksJson();
        @SuppressWarnings("unchecked")
        List<Map<String, Object>> keys = (List<Map<String, Object>>) jwks.get("keys");
        assertEquals(1, keys.size());
        Map<String, Object> pub = keys.get(0);
        assertTrue(String.valueOf(pub.get("kid")).startsWith("dev-"), "Dev key should use random kid");
        assertTrue(pub.containsKey("n"));
        assertTrue(pub.containsKey("e"));
        assertFalse(pub.containsKey("d"), "Private exponent d must never be exposed in JWKS");

        // Wrong issuer must be rejected.
        JwtService otherIssuer = new JwtService(km, "evil-issuer", 900);
        assertNull(otherIssuer.verify(tok));

        // Prod profile without private key must fail fast.
        MockEnvironment prodEnv = new MockEnvironment();
        prodEnv.setActiveProfiles("prod");
        assertThrows(IllegalStateException.class, () -> new JwksKeyManager("", "prod-kid", prodEnv));
    }
}
