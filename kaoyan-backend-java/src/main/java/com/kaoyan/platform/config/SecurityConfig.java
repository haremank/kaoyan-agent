package com.kaoyan.platform.config;

import com.kaoyan.platform.auth.JwtAuthFilter;
import jakarta.servlet.DispatcherType;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpStatus;
import org.springframework.security.config.annotation.method.configuration.EnableMethodSecurity;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.annotation.web.configurers.AbstractHttpConfigurer;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.core.userdetails.UserDetailsService;
import org.springframework.security.core.userdetails.UsernameNotFoundException;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.authentication.HttpStatusEntryPoint;
import org.springframework.security.web.authentication.UsernamePasswordAuthenticationFilter;

@Configuration
@EnableMethodSecurity
public class SecurityConfig {

    @Bean
    public UserDetailsService userDetailsService() {
        return username -> {
            throw new UsernameNotFoundException("Stateless JWT auth only");
        };
    }

    @Bean
    public SecurityFilterChain securityFilterChain(HttpSecurity http, JwtAuthFilter jwtAuthFilter) throws Exception {
        return http
                .csrf(AbstractHttpConfigurer::disable)
                .sessionManagement(s -> s.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
                .exceptionHandling(e -> e
                        .authenticationEntryPoint(new HttpStatusEntryPoint(HttpStatus.UNAUTHORIZED))
                        .accessDeniedHandler((req, res, ex) -> {
                            res.setStatus(HttpStatus.FORBIDDEN.value());
                            res.setContentType("application/json;charset=UTF-8");
                            res.getWriter().write("{\"code\":\"FORBIDDEN\",\"message\":\"权限不足\"}");
                        })
                )
                .authorizeHttpRequests(auth -> auth
                        .dispatcherTypeMatchers(DispatcherType.ASYNC, DispatcherType.ERROR).permitAll()
                        .requestMatchers(
                                "/error",
                                "/.well-known/jwks.json",
                                "/actuator/health",
                                "/actuator/info",
                                "/api/auth/login",
                                "/api/auth/refresh",
                                "/api/auth/logout",
                                "/api/auth/register",
                                "/api/admin/auth/login"
                        ).permitAll()
                        // F-03 fix: metrics & prometheus strictly restricted to OPS/SUPER_ADMIN on API port,
                        // while allowing local loopback scraper on dedicated management port 8091.
                        .requestMatchers("/actuator/metrics/**", "/actuator/prometheus").access((authentication, ctx) -> {
                            var req = ctx.getRequest();
                            String remote = req.getRemoteAddr();
                            boolean loopbackMgmt = req.getLocalPort() == 8091
                                    && ("127.0.0.1".equals(remote) || "::1".equals(remote) || "0:0:0:0:0:0:0:1".equals(remote));
                            if (loopbackMgmt) {
                                return new org.springframework.security.authorization.AuthorizationDecision(true);
                            }
                            var authObj = authentication.get();
                            boolean isOps = authObj != null && authObj.isAuthenticated() && authObj.getAuthorities().stream()
                                    .anyMatch(a -> "ROLE_OPS".equals(a.getAuthority()) || "ROLE_SUPER_ADMIN".equals(a.getAuthority()));
                            return new org.springframework.security.authorization.AuthorizationDecision(isOps);
                        })
                        .requestMatchers("/api/admin/**").hasAnyRole("OPS", "SUPER_ADMIN")
                        .anyRequest().authenticated()
                )
                .addFilterBefore(jwtAuthFilter, UsernamePasswordAuthenticationFilter.class)
                .build();
    }
}
