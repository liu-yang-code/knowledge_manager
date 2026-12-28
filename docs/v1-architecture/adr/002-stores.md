# ADR 002 · PostgreSQL 真值、Redis 和 Neo4j

**决策。** ParadeDB PostgreSQL 保存业务、权限、任务状态、审计与图谱证据映射，同时提供 pgvector、BM25 与独立 schema 中的 LangGraph 官方检查点。Redis 承担 Celery broker、缓存及通知。Neo4j 保存实体与关系投影。文件用受控本地卷，由文件适配器读写。

**备选。** 专用向量库和独立全文搜索引擎会增加对同一切片与 ACL 的同步链路。把任务或审批结果长期保存在 Redis 会扩大队列恢复的业务影响。用关系表替换 Neo4j 会改变已确认的图谱选型。

**代价。** 数据库同时担负 OLTP 和检索，需要以实际索引、中文语料和负载验证。Neo4j 增加一个需要备份或重建的投影。后端维护业务迁移、官方 saver 初始化与恢复任务，运维维护镜像、卷和备份。缓存和投递按 PostgreSQL 状态重建。
