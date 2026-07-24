#!/bin/sh
set -eu

gateway_password=$(cat /run/secrets/hh_redis_gateway_password)
orchestrator_password=$(cat /run/secrets/hh_redis_orchestrator_password)

exec redis-server \
  --save '' \
  --appendonly no \
  --user default off \
  --user gateway on ">$gateway_password" '~hh:display:*' \
    +ping +eval +exists +hget +hgetall +hset \
  --user orchestrator on ">$orchestrator_password" '~hh:display:*' \
    +ping +eval +exists +hset +expire +ttl
