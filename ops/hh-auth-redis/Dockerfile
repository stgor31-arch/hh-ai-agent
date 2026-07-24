ARG REDIS_BASE_IMAGE
FROM ${REDIS_BASE_IMAGE}

COPY ops/hh-auth-redis/entrypoint.sh /opt/hh/redis-entrypoint.sh
RUN chmod 0555 /opt/hh/redis-entrypoint.sh

USER redis
ENTRYPOINT ["/opt/hh/redis-entrypoint.sh"]
