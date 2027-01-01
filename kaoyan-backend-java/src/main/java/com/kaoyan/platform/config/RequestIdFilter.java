package com.kaoyan.platform.config;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.slf4j.MDC;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;
import java.util.UUID;
import java.util.regex.Pattern;

/**
 * F-17 fix: strictly validates incoming X-Request-Id against ^[A-Za-z0-9._-]{1,64}$
 * to prevent CRLF/log injection, and guarantees response header matches MDC.
 */
@Component
@Order(Ordered.HIGHEST_PRECEDENCE)
public class RequestIdFilter extends OncePerRequestFilter {
    private static final String HEADER = "X-Request-Id";
    private static final String TRACEPARENT = "traceparent";
    private static final Pattern SAFE_RID = Pattern.compile("^[A-Za-z0-9._-]{1,64}$");
    private static final Pattern SAFE_TP = Pattern.compile("^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$");

    @Override
    protected void doFilterInternal(HttpServletRequest req, HttpServletResponse res, FilterChain chain)
            throws ServletException, IOException {
        String rid = req.getHeader(HEADER);
        if (rid == null || !SAFE_RID.matcher(rid).matches()) {
            rid = "req_" + UUID.randomUUID().toString().replace("-", "").substring(0, 12);
        }
        String tp = req.getHeader(TRACEPARENT);
        String traceId = null;
        if (tp != null) {
            String low = tp.trim().toLowerCase();
            var m = SAFE_TP.matcher(low);
            if (m.matches() && !"ff".equals(m.group(1)) && !"00000000000000000000000000000000".equals(m.group(2))
                    && !"0000000000000000".equals(m.group(3))) {
                traceId = m.group(2);
                res.setHeader(TRACEPARENT, low);
            }
        }
        if (traceId == null) {
            traceId = UUID.randomUUID().toString().replace("-", "");
            String spanId = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
            res.setHeader(TRACEPARENT, "00-" + traceId + "-" + spanId + "-01");
        }
        MDC.put("request_id", rid);
        MDC.put("trace_id", traceId);
        res.setHeader(HEADER, rid);
        try {
            chain.doFilter(req, res);
        } finally {
            MDC.remove("trace_id");
            MDC.remove("request_id");
        }
    }
}
