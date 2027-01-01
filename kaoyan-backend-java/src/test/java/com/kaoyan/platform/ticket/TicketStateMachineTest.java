package com.kaoyan.platform.ticket;

import com.kaoyan.platform.config.BizException;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class TicketStateMachineTest {

    @Test
    void allowsHappyPathLifecycle() {
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("new", "triaged", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("triaged", "investigating", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("investigating", "reproduced", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("reproduced", "fix_ready", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("fix_ready", "pr_open", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("pr_open", "verified", null));
        assertDoesNotThrow(() -> TicketStateMachine.assertValidTransition("verified", "closed", "verified on staging"));
    }

    @Test
    void rejectsIllegalJumpAndMissingTerminalReason() {
        BizException jump = assertThrows(BizException.class,
                () -> TicketStateMachine.assertValidTransition("new", "fix_ready", null));
        assertEquals("ILLEGAL_TRANSITION", jump.getCode());

        BizException missingReason = assertThrows(BizException.class,
                () -> TicketStateMachine.assertValidTransition("new", "wontfix", "  "));
        assertEquals("REASON_REQUIRED", missingReason.getCode());

        BizException terminal = assertThrows(BizException.class,
                () -> TicketStateMachine.assertValidTransition("closed", "triaged", null));
        assertEquals("TICKET_TERMINAL", terminal.getCode());
    }
}
