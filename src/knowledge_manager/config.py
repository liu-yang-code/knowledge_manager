"""Typed runtime configuration loader combining YAML defaults and environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from knowledge_manager.errors import ConfigurationError

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "docs" / "v1.config.example.yaml"


class _FrozenSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class AppLimits(_FrozenSection):
    active_users: int = 200
    knowledge_units: int = 20000
    raw_storage_gb: int = 100
    concurrent_qa: int = 10


class RetentionConfig(_FrozenSection):
    conversations_days: int = 90
    qa_audit_days: int = 90
    operation_audit_days: int = 90
    dashboard_default_days: int = 30


class AppSection(_FrozenSection):
    version: str = "v1"
    timezone: str = "Asia/Shanghai"
    active_user_window_days: int = 30
    limits: AppLimits = Field(default_factory=AppLimits)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)


class PasswordPolicy(_FrozenSection):
    min_length: int = 8
    max_length: int = 32
    require_letter: bool = True
    require_digit: bool = True
    require_special: bool = False


class AuthSection(_FrozenSection):
    password: PasswordPolicy = Field(default_factory=PasswordPolicy)
    access_token_ttl_seconds: int = 86400
    refresh_token_ttl_seconds: int = 604800
    rotate_refresh_token: bool = True
    revoke_on_logout_or_disable: bool = True
    allow_self_registration: bool = False
    api_key_auth_enabled: bool = False
    allowed_origins: tuple[str, ...] = ("http://127.0.0.1:5173", "http://localhost:5173", "http://127.0.0.1:8000", "http://localhost:8000")


class ProviderModelRef(_FrozenSection):
    primary: str | None = None
    provider: str | None = None
    model: str = ""


class UploadSection(_FrozenSection):
    max_file_mb: int = 50
    max_files_per_batch: int = 50
    max_pdf_pages: int = 200
    image_types: tuple[str, ...] = ("jpg", "jpeg", "png")
    parse_retry_count: int = 1
    document_timeout_seconds: int = 7200
    ocr_request_timeout_seconds: int = 120
    chunk_size_chars: int = 512
    chunk_overlap_chars: int = 80
    ocr: ProviderModelRef = Field(default_factory=lambda: ProviderModelRef(primary="aliyun_bailian_qwen_ocr", model="qwen3.5-ocr"))
    vl: ProviderModelRef = Field(default_factory=lambda: ProviderModelRef(primary="aliyun_bailian_qwen_vl", model="qwen3-vl-plus"))


class EmbeddingSection(_FrozenSection):
    provider: str = "local_bge_m3"
    model: str = "BAAI/bge-m3"
    dimensions: int = 1024
    device: str = "cuda:0"
    fp16: bool = True
    service_url: str = "http://127.0.0.1:8001"
    request_timeout_seconds: float = 30.0
    batch_size: int = 32


class RetrievalSection(_FrozenSection):
    vector_top_k: int = 30
    keyword_top_k: int = 30
    vector_threshold: float = 0.2
    keyword_threshold: float = 0.3
    rrf_k: int = 60
    rrf_vector_weight: float = 0.7
    rrf_keyword_weight: float = 0.3
    rerank_top_k: int = 10
    rerank_threshold: float = 0.3
    rerank_max_candidates: int = 60
    rerank_timeout_seconds: int = 30
    rerank_on_failure: Literal["fallback_rrf_order"] = "fallback_rrf_order"
    rerank: ProviderModelRef = Field(default_factory=lambda: ProviderModelRef(provider="dashscope_text_rerank", model="qwen3.7-text-rerank"))


class ChatSection(_FrozenSection):
    providers: tuple[str, ...] = ("qwen", "deepseek")
    default_provider: str = "qwen"
    allow_user_switch: bool = True
    qwen_model: str = "qwen-plus"
    deepseek_model: str = "deepseek-v4-pro"
    local_qwen_enabled: bool = False
    history_max_rounds: int = 5
    history_max_tokens: int = 8000
    max_output_tokens: int = 4096
    temperature: float = 0.7
    connect_timeout_seconds: int = 10
    stream_idle_timeout_seconds: int = 120
    request_timeout_seconds: int = 300
    max_retries_same_model: int = 1
    retry_backoff_seconds: int = 2
    fallback_to_other_provider: bool = False


class AgentSection(_FrozenSection):
    runtime: str = "langgraph"
    model_adapter: str = "langchain"
    checkpointer: str = "postgres"
    max_iterations: int = 10
    max_iterations_hard_cap: int = 100
    max_context_tokens: int = 200000
    keep_recent_tokens: int = 20000
    run_token_budget: int = 200000
    max_output_tokens_per_turn: int = 4096
    tool_timeout_seconds: int = 60
    tool_output_max_chars: int = 24000
    repeat_same_call_hint_rounds: int = 3
    repeat_same_call_stop_rounds: int = 6
    approval_ttl_hours: int = 24
    approvals_required_risk: tuple[str, ...] = ("write", "destructive")


class FaqSection(_FrozenSection):
    window_days: int = 30
    min_cluster_frequency: int = 5
    cluster_similarity: float = 0.85
    cache_enabled: bool = True
    cache_ttl_seconds: int = 86400
    cache_max_entries: int = 10000
    match_top_k: int = 3
    match_similarity: float = 0.90
    matching: str = "normalized_exact_then_bge_m3"


class KnowledgeGapSection(_FrozenSection):
    min_rerank_score: float = 0.3
    cluster_similarity: float = 0.85


class AutomationSection(_FrozenSection):
    min_interval_minutes: int = 5
    timezone: str = "Asia/Shanghai"
    missed_run_policy: str = "skip"
    overlap_policy: str = "skip"
    run_timeout_seconds: int = 1800
    max_timeout_seconds: int = 14400
    approval_wait_hours: int = 24
    max_tasks_per_workspace: int = 100
    max_concurrent_per_process: int = 4
    run_history_limit: int = 200
    failures_before_autopause: int = 3
    notification_channels: tuple[str, ...] = ("in_app",)
    creator_roles: tuple[str, ...] = ("system_admin",)


class AvailabilitySection(_FrozenSection):
    monthly_target: float = 0.995
    timezone: str = "Asia/Shanghai"
    planned_maintenance_excluded: bool = True


class BackupSection(_FrozenSection):
    enabled: bool = True
    daily_at: str = "02:00"
    keep_days: int = 7
    rpo_hours: int = 24
    rto_hours: int = 4


class StatisticsSection(_FrozenSection):
    timezone: str = "Asia/Shanghai"
    high_frequency_questions_top_n: int = 10
    hot_knowledge_top_n: int = 10
    latency_percentiles: tuple[int, ...] = (50, 90, 95, 99)


class EnvSecrets(_FrozenSection):
    database_url: str = "postgresql+psycopg://weknora:weknora@127.0.0.1:5432/weknora_v1"
    langgraph_database_url: str | None = None
    redis_url: str = "redis://127.0.0.1:6379/0"
    neo4j_uri: str = "bolt://127.0.0.1:7687"
    neo4j_username: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("neo4j")
    jwt_secret: SecretStr = SecretStr("local-dev-jwt-secret-change-me-32b")
    file_storage_root: Path = Path("./data/files")
    backup_root: Path = Path("./data/backups")
    qwen_api_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_api_key: SecretStr = SecretStr("")
    deepseek_api_base_url: str = "https://api.deepseek.com/v1"
    deepseek_api_key: SecretStr = SecretStr("")
    rerank_base_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    rerank_api_key: SecretStr = SecretStr("")
    ocr_api_base_url: str = "https://dashscope.aliyuncs.com"
    ocr_api_key: SecretStr = SecretStr("")
    vl_api_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    vl_api_key: SecretStr = SecretStr("")
    local_qwen_enabled: bool = False
    local_qwen_base_url: str = ""
    local_qwen_model: str = ""
    local_qwen_api_key: SecretStr = SecretStr("")
    allowed_model_hosts: tuple[str, ...] = ("dashscope.aliyuncs.com", "api.deepseek.com")


class RuntimeConfig(_FrozenSection):
    app_env: Literal["local", "test", "staging", "prod"] = "local"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    outbound_ocr_enabled: bool = True
    outbound_vl_enabled: bool = True
    outbound_graph_extract_enabled: bool = True
    app: AppSection = Field(default_factory=AppSection)
    auth: AuthSection = Field(default_factory=AuthSection)
    upload: UploadSection = Field(default_factory=UploadSection)
    embedding: EmbeddingSection = Field(default_factory=EmbeddingSection)
    retrieval: RetrievalSection = Field(default_factory=RetrievalSection)
    chat: ChatSection = Field(default_factory=ChatSection)
    agent: AgentSection = Field(default_factory=AgentSection)
    faq: FaqSection = Field(default_factory=FaqSection)
    knowledge_gap: KnowledgeGapSection = Field(default_factory=KnowledgeGapSection)
    automation: AutomationSection = Field(default_factory=AutomationSection)
    availability: AvailabilitySection = Field(default_factory=AvailabilitySection)
    backup: BackupSection = Field(default_factory=BackupSection)
    statistics: StatisticsSection = Field(default_factory=StatisticsSection)
    env: EnvSecrets = Field(default_factory=EnvSecrets)


def load_yaml_defaults(config_path: Path) -> dict[str, Any]:
    """Load non-sensitive YAML default configuration and validate its root mapping."""
    if not config_path.is_file():
        raise ConfigurationError(f"Configuration YAML file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise ConfigurationError(f"Configuration YAML must be a mapping: {config_path}")
    return data


def _read_dotenv_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _env_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _split_csv(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def get_allowed_model_hosts(cfg: RuntimeConfig) -> frozenset[str]:
    """Return normalized lowercase hostnames permitted for external model endpoints."""
    return frozenset(host.strip().lower() for host in cfg.env.allowed_model_hosts if host.strip())


def validate_runtime_invariants(cfg: RuntimeConfig) -> None:
    """Enforce startup configuration invariants across sections and secrets."""
    if cfg.embedding.dimensions != 1024:
        raise ConfigurationError("embedding.dimensions must equal 1024 for V1 halfvec schema")
    if cfg.upload.chunk_overlap_chars >= cfg.upload.chunk_size_chars:
        raise ConfigurationError("upload.chunk_overlap_chars must be smaller than upload.chunk_size_chars")
    if cfg.app_env in {"prod", "staging"}:
        secret_bytes = cfg.env.jwt_secret.get_secret_value().encode("utf-8")
        if len(secret_bytes) < 32:
            raise ConfigurationError("JWT_SECRET must be at least 32 bytes in staging/prod")
    for tz_name in (cfg.app.timezone, cfg.automation.timezone, cfg.statistics.timezone):
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise ConfigurationError(f"Invalid timezone: {tz_name}") from exc
    for field_name, url in (
        ("qwen_api_base_url", cfg.env.qwen_api_base_url),
        ("deepseek_api_base_url", cfg.env.deepseek_api_base_url),
        ("rerank_base_url", cfg.env.rerank_base_url),
        ("ocr_api_base_url", cfg.env.ocr_api_base_url),
        ("vl_api_base_url", cfg.env.vl_api_base_url),
    ):
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ConfigurationError(f"{field_name} must use HTTPS with a valid hostname")
    allowed_hosts = get_allowed_model_hosts(cfg)
    for host in allowed_hosts:
        if "*" in host or "/" in host or ":" in host:
            raise ConfigurationError(f"Invalid host entry in allowed_model_hosts: {host}")


@lru_cache(maxsize=1)
def load_settings(config_path: Path | None = None) -> RuntimeConfig:
    """Load and cache the validated RuntimeConfig singleton."""
    target_yaml = config_path or Path(os.environ.get("KM_CONFIG_PATH", str(_DEFAULT_CONFIG_PATH)))
    yaml_data = load_yaml_defaults(target_yaml)

    env_file_raw = os.environ.get("KM_ENV_FILE")
    env_file_path = Path(env_file_raw) if env_file_raw else (_PROJECT_ROOT / ".env")
    dotenv_map = _read_dotenv_file(env_file_path)

    def getenv(name: str, default: str = "") -> str:
        if name in os.environ:
            return os.environ[name]
        return dotenv_map.get(name, default)

    app_env_raw = getenv("APP_ENV", "local").lower()
    app_env: Literal["local", "test", "staging", "prod"] = (
        app_env_raw if app_env_raw in {"local", "test", "staging", "prod"} else "local"
    )  # type: ignore[assignment]

    auth_raw = dict(yaml_data.get("auth", {}))
    if getenv("ACCESS_TOKEN_TTL_SECONDS"):
        auth_raw["access_token_ttl_seconds"] = int(getenv("ACCESS_TOKEN_TTL_SECONDS"))
    if getenv("REFRESH_TOKEN_TTL_SECONDS"):
        auth_raw["refresh_token_ttl_seconds"] = int(getenv("REFRESH_TOKEN_TTL_SECONDS"))
    if getenv("ALLOWED_ORIGINS"):
        auth_raw["allowed_origins"] = _split_csv(getenv("ALLOWED_ORIGINS"), ())

    embedding_raw = dict(yaml_data.get("embedding", {}))
    if getenv("EMBEDDING_SERVICE_URL"):
        embedding_raw["service_url"] = getenv("EMBEDDING_SERVICE_URL")
    if getenv("BGE_DEVICE"):
        embedding_raw["device"] = getenv("BGE_DEVICE")
    if getenv("BGE_FP16"):
        embedding_raw["fp16"] = _env_bool(getenv("BGE_FP16"), True)
    if getenv("BGE_EMBEDDING_DIM"):
        embedding_raw["dimensions"] = int(getenv("BGE_EMBEDDING_DIM"))

    default_allowed_hosts = ("dashscope.aliyuncs.com", "api.deepseek.com")
    default_jwt = "" if app_env in {"prod", "staging"} else "local-dev-jwt-secret-change-me-32b"
    env_secrets = EnvSecrets(
        database_url=getenv("DATABASE_URL", "postgresql+psycopg://weknora:weknora@127.0.0.1:5432/weknora_v1"),
        langgraph_database_url=getenv("LANGGRAPH_DATABASE_URL") or None,
        redis_url=getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
        neo4j_uri=getenv("NEO4J_URI", "bolt://127.0.0.1:7687"),
        neo4j_username=getenv("NEO4J_USERNAME", "neo4j"),
        neo4j_password=SecretStr(getenv("NEO4J_PASSWORD", "neo4j")),
        jwt_secret=SecretStr(getenv("JWT_SECRET", default_jwt)),
        file_storage_root=Path(getenv("FILE_STORAGE_ROOT", "./data/files")),
        backup_root=Path(getenv("BACKUP_ROOT", "./data/backups")),
        qwen_api_base_url=getenv("QWEN_API_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
        qwen_api_key=SecretStr(getenv("QWEN_API_KEY", "")),
        deepseek_api_base_url=getenv("DEEPSEEK_API_BASE_URL", "https://api.deepseek.com/v1"),
        deepseek_api_key=SecretStr(getenv("DEEPSEEK_API_KEY", "")),
        rerank_base_url=getenv(
            "RERANK_BASE_URL",
            "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        ),
        rerank_api_key=SecretStr(getenv("RERANK_API_KEY", "")),
        ocr_api_base_url=getenv("OCR_API_BASE_URL", "https://dashscope.aliyuncs.com"),
        ocr_api_key=SecretStr(getenv("OCR_API_KEY", "")),
        vl_api_base_url=getenv("VL_API_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
        vl_api_key=SecretStr(getenv("VL_API_KEY", "")),
        local_qwen_enabled=_env_bool(getenv("LOCAL_QWEN_ENABLED"), False),
        local_qwen_base_url=getenv("LOCAL_QWEN_BASE_URL", ""),
        local_qwen_model=getenv("LOCAL_QWEN_MODEL", ""),
        local_qwen_api_key=SecretStr(getenv("LOCAL_QWEN_API_KEY", "")),
        allowed_model_hosts=_split_csv(getenv("ALLOWED_MODEL_HOSTS"), default_allowed_hosts),
    )

    cfg = RuntimeConfig(
        app_env=app_env,
        app_host=getenv("APP_HOST", "127.0.0.1"),
        app_port=int(getenv("APP_PORT", "8000")),
        outbound_ocr_enabled=_env_bool(getenv("OUTBOUND_OCR_ENABLED"), True),
        outbound_vl_enabled=_env_bool(getenv("OUTBOUND_VL_ENABLED"), True),
        outbound_graph_extract_enabled=_env_bool(getenv("OUTBOUND_GRAPH_EXTRACT_ENABLED"), True),
        app=AppSection.model_validate(yaml_data.get("app", {})),
        auth=AuthSection.model_validate(auth_raw),
        upload=UploadSection.model_validate(yaml_data.get("upload", {})),
        embedding=EmbeddingSection.model_validate(embedding_raw),
        retrieval=RetrievalSection.model_validate(yaml_data.get("retrieval", {})),
        chat=ChatSection.model_validate(yaml_data.get("chat", {})),
        agent=AgentSection.model_validate(yaml_data.get("agent", {})),
        faq=FaqSection.model_validate(yaml_data.get("faq", {})),
        knowledge_gap=KnowledgeGapSection.model_validate(yaml_data.get("knowledge_gap", {})),
        automation=AutomationSection.model_validate(yaml_data.get("automation", {})),
        availability=AvailabilitySection.model_validate(yaml_data.get("availability", {})),
        backup=BackupSection.model_validate(yaml_data.get("backup", {})),
        statistics=StatisticsSection.model_validate(yaml_data.get("statistics", {})),
        env=env_secrets,
    )
    validate_runtime_invariants(cfg)
    return cfg
