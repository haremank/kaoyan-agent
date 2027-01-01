package com.kaoyan.platform.ops;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

@RestController
public class PlatformOverviewController {
    private final JdbcTemplate jdbc;

    public PlatformOverviewController(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    @GetMapping("/api/admin/platform/overview")
    @PreAuthorize("hasAnyRole('OPS','SUPER_ADMIN')")
    public Map<String, Object> overview() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("users", count("SELECT COUNT(*) FROM users"));
        out.put("invites_active", count("SELECT COUNT(*) FROM invite_codes WHERE active = 1"));
        out.put("tickets_open", count("SELECT COUNT(*) FROM tickets WHERE status NOT IN ('closed','duplicate','wontfix','blocked')"));
        out.put("watchlists", count("SELECT COUNT(*) FROM user_watchlist"));
        out.put("subscriptions", count("SELECT COUNT(*) FROM subscriptions"));
        out.put("mail_queued", count("SELECT COUNT(*) FROM mail_outbox_jobs WHERE status IN ('QUEUED','RETRY')"));
        out.put("mail_dead", count("SELECT COUNT(*) FROM mail_outbox_jobs WHERE status = 'DEAD'"));
        return out;
    }

    @GetMapping("/api/admin/audit")
    @PreAuthorize("hasAnyRole('OPS','SUPER_ADMIN')")
    public Map<String, Object> audit(@RequestParam(defaultValue = "50") int limit) {
        int lim = Math.max(1, Math.min(limit, 200));
        List<Map<String, Object>> items = jdbc.queryForList(
                "SELECT id, actor, action, target, detail, request_id, created_at " +
                        "FROM admin_audit ORDER BY id DESC LIMIT ?",
                lim);
        return Map.of("items", items);
    }

    private long count(String sql) {
        Long v = jdbc.queryForObject(sql, Long.class);
        return v == null ? 0L : v;
    }
}
