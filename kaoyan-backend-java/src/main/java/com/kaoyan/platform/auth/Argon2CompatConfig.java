package com.kaoyan.platform.auth;

import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.security.crypto.argon2.Argon2PasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;

/**
 * Matches Python kaoyan-agent/src/kaoyan_agent/auth.py:
 *   PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
 *   saltLength=16, hashLength=32 -> $argon2id$v=19$m=19456,t=2,p=1$...
 */
@Configuration
public class Argon2CompatConfig {

    @Bean
    public PasswordEncoder passwordEncoder() {
        return new Argon2PasswordEncoder(16, 32, 1, 19456, 2);
    }
}
