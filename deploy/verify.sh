#!/bin/bash
# 在虚拟机 /opt/knowledge_manager/deploy 下校验三个中间件的认证与读写
set -u
cd /opt/knowledge_manager/deploy
set -a ; . ./.env ; set +a

echo "== redis =="
docker exec km-redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning ping
docker exec km-redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning set km:smoke ok >/dev/null
docker exec km-redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning get km:smoke
docker exec km-redis redis-cli -a "$REDIS_PASSWORD" --no-auth-warning del km:smoke >/dev/null

echo "== neo4j =="
docker exec km-neo4j cypher-shell -a bolt://localhost:7687 -u neo4j -p "$NEO4J_PASSWORD" "RETURN 1 AS ok;" 2>&1 | tail -3

echo "== postgres =="
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" km-postgres psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select current_database(), current_user, current_setting('TimeZone');"
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" km-postgres psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select string_agg(extname || ':' || extversion, ', ' order by extname) from pg_extension;"
