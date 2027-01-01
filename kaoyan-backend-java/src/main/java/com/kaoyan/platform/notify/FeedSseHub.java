package com.kaoyan.platform.notify;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.kaoyan.platform.config.BizException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.data.redis.connection.Message;
import org.springframework.data.redis.connection.MessageListener;
import org.springframework.http.HttpStatus;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Lightweight one-way SSE hub for real-time feed & ticket progress notifications.
 * Uses Redis Pub/Sub (channel:feed:publish) for <5ms multi-replica broadcast fan-out,
 * while stream:feed:publish stays as the durable outbox audit log.
 * NEW-05 fix: CAS reserves global slot BEFORE compute(); rolls back cleanly if per-user cap rejects.
 */
@Component
public class FeedSseHub implements MessageListener {
    private static final Logger log = LoggerFactory.getLogger(FeedSseHub.class);
    private static final int MAX_PER_USER = 3;
    private static final int MAX_GLOBAL = 500;
    public static final String FEED_CHANNEL = "channel:feed:publish";

    /**
     * F-R4-04: per-emitter synchronization prevents concurrent em.send() races
     * between Redis Pub/Sub dispatch thread and @Scheduled heartbeat thread.
     */
    static final class EmitterSlot {
        final SseEmitter emitter;

        EmitterSlot(SseEmitter emitter) {
            this.emitter = emitter;
        }

        synchronized void send(SseEmitter.SseEventBuilder event) throws IOException {
            emitter.send(event);
        }
    }

    private final Map<Long, List<EmitterSlot>> emitters = new ConcurrentHashMap<>();
    private final Map<String, Long> ownerToUserId = new ConcurrentHashMap<>();
    private final Map<Long, String> userIdToOwner = new ConcurrentHashMap<>();
    private final AtomicInteger totalConnections = new AtomicInteger(0);
    private final ObjectMapper objectMapper;

    public FeedSseHub(ObjectMapper objectMapper) {
        this.objectMapper = objectMapper;
    }

    public SseEmitter subscribe(long userId) {
        return subscribe(userId, null);
    }

    public SseEmitter subscribe(long userId, String owner) {
        while (true) {
            int cur = totalConnections.get();
            if (cur >= MAX_GLOBAL) {
                throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "SSE_GLOBAL_LIMIT", "实时通道繁忙，请稍后再试");
            }
            if (totalConnections.compareAndSet(cur, cur + 1)) {
                break;
            }
        }
        EmitterSlot slot = new EmitterSlot(new SseEmitter(1_800_000L));
        final boolean[] admitted = {false};
        emitters.compute(userId, (uid, list) -> {
            List<EmitterSlot> cur = list == null ? new CopyOnWriteArrayList<>() : list;
            if (cur.size() >= MAX_PER_USER) {
                return cur;
            }
            cur.add(slot);
            if (owner != null && !owner.isBlank()) {
                String norm = owner.trim().toLowerCase();
                userIdToOwner.put(uid, norm);
                ownerToUserId.put(norm, uid);
            }
            admitted[0] = true;
            return cur;
        });
        if (!admitted[0]) {
            totalConnections.decrementAndGet();
            throw new BizException(HttpStatus.TOO_MANY_REQUESTS, "SSE_USER_LIMIT", "同时打开的通知连接过多");
        }
        Runnable cleanup = () -> remove(userId, slot);
        slot.emitter.onCompletion(cleanup);
        slot.emitter.onTimeout(cleanup);
        slot.emitter.onError(ex -> cleanup.run());
        try {
            slot.send(SseEmitter.event().name("connected").data("ok"));
        } catch (IOException e) {
            cleanup.run();
        }
        return slot.emitter;
    }

    public void pushToUser(long userId, String eventName, Object payload) {
        List<EmitterSlot> list = emitters.get(userId);
        if (list == null || list.isEmpty()) return;
        for (EmitterSlot slot : list) {
            try {
                slot.send(SseEmitter.event().name(eventName).data(payload));
            } catch (Exception e) {
                log.debug("SSE push failed uid={}, removing emitter", userId);
                remove(userId, slot);
            }
        }
    }

    @Override
    public void onMessage(Message message, byte[] pattern) {
        if (emitters.isEmpty()) return;
        try {
            String raw = new String(message.getBody(), StandardCharsets.UTF_8);
            Map<String, Object> val = objectMapper.readValue(raw, new TypeReference<>() {});
            Object ownerObj = val.get("owner");
            if (ownerObj == null) return;
            String normOwner = String.valueOf(ownerObj).trim().toLowerCase();
            Long uid = ownerToUserId.get(normOwner);
            if (uid != null) {
                pushToUser(uid, "feed", Map.of(
                        "kind", String.valueOf(val.getOrDefault("kind", "notice")),
                        "title", String.valueOf(val.getOrDefault("title", "")),
                        "body", String.valueOf(val.getOrDefault("body", "")),
                        "ts", String.valueOf(val.getOrDefault("ts", ""))
                ));
            }
        } catch (Exception e) {
            log.debug("Feed Pub/Sub message ignored: {}", e.getMessage());
        }
    }

    @Scheduled(fixedDelay = 25_000L, initialDelay = 25_000L)
    public void sendHeartbeats() {
        for (Map.Entry<Long, List<EmitterSlot>> entry : emitters.entrySet()) {
            long uid = entry.getKey();
            for (EmitterSlot slot : entry.getValue()) {
                try {
                    slot.send(SseEmitter.event().comment("ping"));
                } catch (Exception e) {
                    remove(uid, slot);
                }
            }
        }
    }

    int activeConnectionsForTest() {
        return totalConnections.get();
    }

    boolean hasOwnerMappingForTest(String owner) {
        return ownerToUserId.containsKey(owner.trim().toLowerCase());
    }

    private void remove(long userId, EmitterSlot slot) {
        emitters.computeIfPresent(userId, (uid, list) -> {
            if (list.remove(slot)) {
                totalConnections.decrementAndGet();
            }
            if (list.isEmpty()) {
                String owner = userIdToOwner.remove(uid);
                if (owner != null) {
                    ownerToUserId.remove(owner, uid);
                }
                return null;
            }
            return list;
        });
    }
}
