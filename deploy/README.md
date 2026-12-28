# knowledge_manager V1 开发环境中间件（Docker Compose）

对应架构总纲 §2 与 ADR 002：**ParadeDB PostgreSQL**（业务真值 + pgvector 向量 + pg_search BM25）、**Redis**（Celery broker / 缓存 / 进度通知）、**Neo4j**（图谱证据投影）。三者由一份 `docker-compose.yaml` 统一管理，容器端口映射到宿主机，本地开发直接连虚拟机 `192.168.10.128`。

## 目录

| 文件 | 用途 |
| --- | --- |
| `docker-compose.yaml` | 三个中间件服务、网络 `km-net`、健康检查、内存上限 |
| `.env.example` | 配置模板（占位符）；复制为 `.env` 使用 |
| `.env` | 真实密码与端口（**不入库**，`.gitignore` 已忽略） |
| `postgres/initdb/01-extensions.sql` | 首次空库初始化：`CREATE EXTENSION vector / pg_search` |
| `verify.sh` | 虚拟机侧校验脚本：三个中间件的认证、读写与扩展版本 |

## 端口与连接

| 服务 | 版本 | 端口 | 说明 |
| --- | --- | --- | --- |
| ParadeDB PostgreSQL | `paradedb/paradedb:17-v0.28.4` | 5432 | 库 `weknora_v1`，用户 `weknora` |
| Redis | `redis:7.4-alpine` | 6379 | `requirepass` 认证，AOF 持久化 |
| Neo4j | `neo4j:5.26.35-community` | 7687 (bolt) / 7474 (browser) | 用户 `neo4j` |

本机开发 `.env` 写法（密码见 `deploy/.env` 或虚拟机 `/opt/knowledge_manager/deploy/.env`）：

```
DATABASE_URL=postgresql+psycopg://weknora:<POSTGRES_PASSWORD>@192.168.10.128:5432/weknora_v1
REDIS_URL=redis://:<REDIS_PASSWORD>@192.168.10.128:6379/0
NEO4J_URI=bolt://192.168.10.128:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=<NEO4J_PASSWORD>
```

## 部署位置（虚拟机 192.168.10.128）

```
/opt/knowledge_manager/deploy/     # compose 与 .env（.env 权限 600）
/opt/knowledge_manager/data/       # 三个服务的持久化数据卷
/opt/knowledge_manager/backup/     # 备份
```

常用命令（在虚拟机 `/opt/knowledge_manager/deploy` 下）：

```bash
docker compose up -d            # 启动
docker compose ps               # 容器与健康状态
docker compose logs -f postgres # 日志
docker compose restart redis    # 单服务重启
docker compose down             # 停止（保留数据卷）
docker compose down -v          # 停止并删除命名卷（bind 挂载数据需手动清）
```

重建空库：`docker compose down && rm -rf data/postgres && docker compose up -d`（`initdb` 脚本会重新执行）。
修改密码后需 `docker compose up -d` 重建对应容器；Postgres/Neo4j 的密码在首次初始化时写入数据目录，改 `.env` 不会自动改库内密码（Neo4j 可用 `ALTER CURRENT USER SET PASSWORD`，Postgres 可用 `ALTER ROLE`）。

## 资源上限依据

虚拟机为 4 vCPU / 3.9 GB 内存 / 40 GB 磁盘 / 无 GPU，因此：

- PostgreSQL `shared_buffers=512MB`、`effective_cache_size=1GB`，容器上限 1.25 GB；
- Neo4j 堆 512–768 MB + pagecache 256 MB，容器上限 1.5 GB（`NEO4J_dbms_usage__report_enabled=false`）；
- Redis `maxmemory 256MB` + `volatile-lru`（只淘汰带 TTL 的缓存键，避免误删无 TTL 的 Celery 队列键），AOF 持久化，容器上限 384 MB。

## ParadeDB 0.28 SQL 注意（已实测）

- 建索引用新 API：`CREATE INDEX ... ON t USING paradedb (id, (content::pdb.jieba));`，中文分词 `pdb.jieba` 实测可用；`USING bm25` 与 `WITH (tokenizer=...)` 已废弃。
- 全文查询用 `content ||| '报销'`（任意词）/ `&&&`（全部词），不再用 `@@@`。
- `pdb.vector_cosine_ops` 不接受 `halfvec`；按架构基线向量索引仍用 pgvector：`USING hnsw (embedding halfvec_cosine_ops)`，已实测建索引与余弦 Top-K。
- 镜像内已装 `pg_search 0.28.4`、`vector 0.8.7`，数据库默认时区 UTC。

## 验证记录（2026-12-28）

- `docker compose ps`：km-postgres / km-redis / km-neo4j 均 `healthy`。
- 宿主机侧 TCP：5432、6379（返回 `-NOAUTH`）、7687、7474（HTTP 200）均可达。
- `verify.sh`：Redis PING/SET/GET 通过（含 `docker compose restart redis` 后仍健康）；Neo4j `RETURN 1` 通过；PostgreSQL `weknora_v1 / weknora / UTC`，扩展 `pg_search 0.28.4 + vector 0.8.7`。
- 烟测：中文 jieba BM25（“报销”命中差旅、 “工资”命中薪酬），pgvector HNSW 余弦 Top-K 正常，测试表已删除。

## 虚拟机侧改动记录

- Docker 守护进程原有代理配置指向未运行的 `127.0.0.1:7890`，导致镜像拉取失败；已移除 `/etc/systemd/system/docker.service.d/http-proxy.conf` 并重启 docker，备份在 `/opt/knowledge_manager/backup/http-proxy.conf.bak`。如需恢复代理，放回该文件后 `systemctl daemon-reload && systemctl restart docker`。

## 未包含在本虚拟机的组件

- **本地 BGE-M3 Embedding**：架构要求 `cuda:0` + FP16，此虚拟机无 NVIDIA 设备；模型文件在开发机 `F:\Data\ai_models\...`。V1 阶段建议在开发机 GPU 上跑（或另备 GPU 主机），本 compose 不包含该服务。
- **应用层（API / Worker / Beat / 前端 / 反代）**：待后端骨架落地后，再以同仓镜像和独立 profile 加入。
