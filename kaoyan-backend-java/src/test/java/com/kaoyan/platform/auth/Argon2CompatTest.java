package com.kaoyan.platform.auth;

import org.junit.jupiter.api.Test;
import org.springframework.security.crypto.password.PasswordEncoder;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Proves 100% password-hash interoperability with Python kaoyan-agent auth.py:
 *   PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
 */
class Argon2CompatTest {
    private static final String PYTHON_GENERATED_HASH =
            "$argon2id$v=19$m=19456,t=2,p=1$ifcu0v5W4XgDA+u4mTiC1A$k3cuxnsE5UfJUDTDiDuTza9i8B9h2xl9bSocdGLzy3E";

    @Test
    void verifiesPythonArgon2idHashAndEncodesCompatibleFormat() {
        PasswordEncoder encoder = new Argon2CompatConfig().passwordEncoder();
        assertTrue(encoder.matches("Phase0TestPass!2026", PYTHON_GENERATED_HASH));
        assertFalse(encoder.matches("WrongPassword", PYTHON_GENERATED_HASH));

        String javaHash = encoder.encode("AnotherPass!2026");
        assertTrue(javaHash.startsWith("$argon2id$v=19$m=19456,t=2,p=1$"),
                "Unexpected hash prefix: " + javaHash);
        assertTrue(encoder.matches("AnotherPass!2026", javaHash));
    }
}
