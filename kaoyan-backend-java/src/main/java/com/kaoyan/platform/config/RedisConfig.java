package com.kaoyan.platform.config;

import com.kaoyan.platform.notify.FeedSseHub;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.io.Resource;
import org.springframework.core.io.ResourceLoader;
import org.springframework.data.redis.connection.RedisConnectionFactory;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.data.redis.listener.ChannelTopic;
import org.springframework.data.redis.listener.RedisMessageListenerContainer;

import java.util.List;

@Configuration
public class RedisConfig {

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
