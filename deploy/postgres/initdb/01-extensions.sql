-- knowledge_manager V1 首次初始化（仅数据目录为空时执行）
-- ParadeDB 镜像已内置 pgvector 与 pg_search。
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_search;
