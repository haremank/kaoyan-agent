package com.kaoyan.platform.config;

import com.kaoyan.platform.notify.FeedSseHub;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.io.Resource;
import org.springframework.core.io.ResourceLoader;
import org.springframework.data.redis.connection.RedisConnectionFactory;
import org.springframework.data.redis.connection.RedisPassword;
import org.springframework.data.redis.connection.RedisStandaloneConfiguration;
import org.springframework.data.redis.connection.lettuce.LettuceClientConfiguration;
import org.springframework.data.redis.connection.lettuce.LettuceConnectionFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.data.redis.listener.ChannelTopic;
import org.springframework.data.redis.listener.RedisMessageListenerContainer;

import java.time.Duration;
import java.util.List;

@Configuration
public class RedisConfig {

    /**
     * Wave 6: 限流专用 Redis 连接（生产指向 6380 allkeys-lfu），与 6379（96MB noeviction 专供 auth/session/revocation）物理隔离。
     * 未显式配置 kaoyan.rate-limit.redis.port (>0) 时回退主连接，兼容本地单 Redis 开发/CI 环境。
     */
    @Bean(name = "rateLimitRedisTemplate")
    public StringRedisTemplate rateLimitRedisTemplate(
            RedisConnectionFactory primaryFactory,
            @Value("${kaoyan.rate-limit.redis.host:127.0.0.1}") String rlHost,
            @Value("${kaoyan.rate-limit.redis.port:0}") int rlPort,
            @Value("${kaoyan.rate-limit.redis.password:}") String rlPassword,
            @Value("${kaoyan.rate-limit.redis.database:0}") int rlDatabase) {
        if (rlPort <= 0) {
            return new StringRedisTemplate(primaryFactory);
        }
        RedisStandaloneConfiguration cfg = new RedisStandaloneConfiguration(rlHost, rlPort);
        cfg.setDatabase(rlDatabase);
        if (rlPassword != null && !rlPassword.isBlank()) {
            cfg.setPassword(RedisPassword.of(rlPassword));
        }
        LettuceClientConfiguration clientCfg = LettuceClientConfiguration.builder()
                .commandTimeout(Duration.ofMillis(300))
                .build();
        LettuceConnectionFactory rlFactory = new LettuceConnectionFactory(cfg, clientCfg);
        rlFactory.afterPropertiesSet();
        return new StringRedisTemplate(rlFactory);
    }

    @Bean(name = "slidingWindowScript")
    @SuppressWarnings("rawtypes")
    public DefaultRedisScript<List> slidingWindowScript(
            ResourceLoader resourceLoader,
            @Value("${kaoyan.redis.lua-script-path:classpath:redis/sliding_window.lua}") String scriptPath) {
        Resource resource = resourceLoader.getResource(scriptPath);
        DefaultRedisScript<List> script = new DefaultRedisScript<>();
        script.setLocation(resource);
        script.setResultType(List.class);
        return script;
    }

    @Bean
    public RedisMessageListenerContainer feedPubSubContainer(
            RedisConnectionFactory connectionFactory,
            FeedSseHub feedSseHub) {
        RedisMessageListenerContainer container = new RedisMessageListenerContainer();
        container.setConnectionFactory(connectionFactory);
        container.addMessageListener(feedSseHub, new ChannelTopic(FeedSseHub.FEED_CHANNEL));
        return container;
    }
}
