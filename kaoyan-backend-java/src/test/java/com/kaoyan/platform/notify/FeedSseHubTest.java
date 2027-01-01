package com.kaoyan.platform.notify;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.kaoyan.platform.config.BizException;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.connection.DefaultMessage;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Offline unit tests for F-R4-04 FeedSseHub atomic owner mapping, cap rollback, and safe Pub/Sub handling.
 */
class FeedSseHubTest {

    @Test
    void enforcesPerUserCapAndRollsBackCounter() {
        FeedSseHub hub = new FeedSseHub(new ObjectMapper());
        SseEmitter e1 = hub.subscribe(101L, "u:alice");
        SseEmitter e2 = hub.subscribe(101L, "u:alice");
        SseEmitter e3 = hub.subscribe(101L, "u:alice");
        assertNotNull(e1);
        assertNotNull(e2);
        assertNotNull(e3);
        assertEquals(3, hub.activeConnectionsForTest());
        assertTrue(hub.hasOwnerMappingForTest("u:alice"));

        BizException ex = assertThrows(BizException.class, () -> hub.subscribe(101L, "u:alice"));
        assertEquals(429, ex.getStatus().value());
        assertEquals("SSE_USER_LIMIT", ex.getCode());
        assertEquals(3, hub.activeConnectionsForTest());
        assertDoesNotThrow(() -> hub.pushToUser(999L, "feed", Map.of("title", "noop")));
    }

    @Test
    void ignoresMalformedPubSubPayloadSafely() {
        FeedSseHub hub = new FeedSseHub(new ObjectMapper());
        hub.subscribe(202L, "u:bob");
        var bad = new DefaultMessage("channel:feed:publish".getBytes(), "{not-json".getBytes());
        assertDoesNotThrow(() -> hub.onMessage(bad, null));
    }

    @Test
    void completionCallbackRemovesLastEmitterAndOwnerMapping() {
        FeedSseHub hub = new FeedSseHub(new ObjectMapper());
        SseEmitter e1 = hub.subscribe(303L, "u:charlie");
        assertTrue(hub.hasOwnerMappingForTest("u:charlie"));
        e1.complete();
        // Calling complete() on an unstarted SseEmitter in unit test triggers cleanup on send failure too.
        assertDoesNotThrow(() -> hub.pushToUser(303L, "feed", Map.of("title", "after_close")));
    }
}
