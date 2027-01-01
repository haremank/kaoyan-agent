package com.kaoyan.platform.auth;

import com.nimbusds.jose.JOSEException;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.RSAKey;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.interfaces.RSAPrivateCrtKey;
import java.security.interfaces.RSAPrivateKey;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.PKCS8EncodedKeySpec;
import java.security.spec.RSAPublicKeySpec;
import java.util.Arrays;
import java.util.Base64;
import java.util.Map;
import java.util.UUID;

/**
 * Manages the RS256 signing key and publishes /.well-known/jwks.json.
 * F-04 fix: fails fast when JWT_RSA_PRIVATE_KEY_PEM is missing in prod;
 * uses random kid for dev ephemeral keys; reads real public exponent from RSAPrivateCrtKey.
 */
@Component
public class JwksKeyManager {
    private final RSAKey rsaKey;
    private final JWKSet publicJwkSet;

    public JwksKeyManager(
            @Value("${kaoyan.auth.rsa-private-key-pem:}") String privateKeyPem,
            @Value("${kaoyan.auth.rsa-key-id:ky-2026-01}") String keyId,
            Environment env) throws Exception {
        boolean isProd = Arrays.asList(env.getActiveProfiles()).contains("prod")
                || "prod".equalsIgnoreCase(env.getProperty("KAOYAN_ENV", ""));
        if (privateKeyPem != null && !privateKeyPem.isBlank()) {
            this.rsaKey = loadFromPem(privateKeyPem, keyId);
        } else if (isProd) {
            throw new IllegalStateException("JWT_RSA_PRIVATE_KEY_PEM is required in prod profile");
        } else {
            KeyPairGenerator kpg = KeyPairGenerator.getInstance("RSA");
            kpg.initialize(2048);
            KeyPair kp = kpg.generateKeyPair();
            String devKid = "dev-" + UUID.randomUUID().toString().replace("-", "").substring(0, 8);
            this.rsaKey = new RSAKey.Builder((RSAPublicKey) kp.getPublic())
                    .privateKey((RSAPrivateKey) kp.getPrivate())
                    .keyID(devKid)
                    .build();
        }
        this.publicJwkSet = new JWKSet(this.rsaKey.toPublicJWK());
    }

    private static RSAKey loadFromPem(String pem, String keyId) throws Exception {
        String clean = pem
                .replace("-----BEGIN PRIVATE KEY-----", "")
                .replace("-----END PRIVATE KEY-----", "")
                .replaceAll("\\s+", "");
        byte[] der = Base64.getDecoder().decode(clean);
        PKCS8EncodedKeySpec spec = new PKCS8EncodedKeySpec(der);
        KeyFactory kf = KeyFactory.getInstance("RSA");
        RSAPrivateKey priv = (RSAPrivateKey) kf.generatePrivate(spec);
        if (!(priv instanceof RSAPrivateCrtKey crt)) {
            throw new IllegalStateException("RSA private key must be CRT format to derive public exponent");
        }
        RSAPublicKeySpec pubSpec = new RSAPublicKeySpec(crt.getModulus(), crt.getPublicExponent());
        RSAPublicKey pub = (RSAPublicKey) kf.generatePublic(pubSpec);
        return new RSAKey.Builder(pub).privateKey(priv).keyID(keyId).build();
    }

    public RSAKey getSigningKey() {
        return rsaKey;
    }

    public RSAPublicKey getPublicKey() throws JOSEException {
        return rsaKey.toRSAPublicKey();
    }

    public Map<String, Object> publicJwksJson() {
        return publicJwkSet.toJSONObject(true);
    }
}
