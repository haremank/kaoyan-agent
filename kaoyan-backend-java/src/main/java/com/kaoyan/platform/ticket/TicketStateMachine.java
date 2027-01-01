package com.kaoyan.platform.ticket;

import com.kaoyan.platform.config.BizException;
import org.springframework.http.HttpStatus;

import java.util.Map;
import java.util.Set;

/**
 * Strict whitelist state machine matching kaoyan-agent/src/kaoyan_agent/ops_tickets.py.
 */
public final class TicketStateMachine {
    public static final Set<String> TERMINAL_STATES = Set.of("closed", "duplicate", "wontfix", "blocked");

    private static final Map<String, Set<String>> ALLOWED = Map.of(
            "new", Set.of("triaged", "duplicate", "wontfix", "blocked"),
            "triaged", Set.of("investigating", "needs_info", "duplicate", "wontfix", "blocked"),
            "needs_info", Set.of("triaged", "investigating", "wontfix", "blocked"),
            "investigating", Set.of("reproduced", "needs_info", "blocked", "wontfix"),
            "reproduced", Set.of("fix_ready", "blocked", "wontfix"),
            "fix_ready", Set.of("pr_open", "blocked", "wontfix"),
            "pr_open", Set.of("verified", "blocked", "wontfix"),
            "verified", Set.of("closed", "blocked")
    );

    private TicketStateMachine() {}

    public static void assertValidTransition(String current, String target, String reason) {
        if (!ALLOWED.containsKey(target) && !TERMINAL_STATES.contains(target)) {
            throw new BizException(HttpStatus.BAD_REQUEST, "UNKNOWN_STATE", "未知工单状态: " + target);
        }
        if (TERMINAL_STATES.contains(current)) {
            throw new BizException(HttpStatus.CONFLICT, "TICKET_TERMINAL", "终态工单不可再流转: " + current);
        }
        if (TERMINAL_STATES.contains(target) && (reason == null || reason.isBlank())) {
            throw new BizException(HttpStatus.BAD_REQUEST, "REASON_REQUIRED", "进入终态必须填写原因");
        }
        Set<String> next = ALLOWED.getOrDefault(current, Set.of());
        if (!next.contains(target)) {
            throw new BizException(HttpStatus.BAD_REQUEST, "ILLEGAL_TRANSITION",
                    "非法状态流转: " + current + " -> " + target);
        }
    }
}
