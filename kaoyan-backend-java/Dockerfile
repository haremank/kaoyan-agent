# Build context MUST be the repository root
# so the single-source contracts/redis/sliding_window.lua is bundled.
FROM maven:3.9.9-eclipse-temurin-25 AS build
WORKDIR /src
COPY kaoyan-backend-java/pom.xml ./pom.xml
RUN mvn -B -DskipTests dependency:go-offline
COPY kaoyan-backend-java/src ./src
COPY contracts/redis/sliding_window.lua ./src/main/resources/redis/sliding_window.lua
RUN mvn -B -DskipTests package

FROM eclipse-temurin:25-jre-noble
WORKDIR /app
RUN groupadd -r kaoyan && useradd -r -g kaoyan kaoyan
COPY --from=build /src/target/kaoyan-backend.jar /app/kaoyan-backend.jar
RUN chown -R kaoyan:kaoyan /app
USER kaoyan

ENV SPRING_PROFILES_ACTIVE=prod KAOYAN_ENV=prod MALLOC_ARENA_MAX=2
ENV JAVA_OPTS="-Xms64m -Xmx256m -XX:MaxMetaspaceSize=96m -XX:ReservedCodeCacheSize=48m -XX:MaxDirectMemorySize=32m -Xss256k -XX:+UseSerialGC -XX:MinHeapFreeRatio=15 -XX:MaxHeapFreeRatio=30 -Dio.netty.allocator.numDirectArenas=1 -Dio.netty.allocator.numHeapArenas=1 -Dio.netty.allocator.maxOrder=3 -XX:+ExitOnOutOfMemoryError"
EXPOSE 8090
ENTRYPOINT ["sh", "-c", "exec java $JAVA_OPTS -jar /app/kaoyan-backend.jar"]
