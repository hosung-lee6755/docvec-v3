from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # App
    app_name: str = "DocVec Platform"
    environment: str = "development"
    log_level: str = "info"
    debug: bool = False

    # Security
    secret_key: str = "change-me-in-production"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7
    algorithm: str = "HS256"

    # Database
    database_url: str = "postgresql+asyncpg://docvec:docvec_secret@localhost:5432/docvec"

    # Redis
    redis_url: str = "redis://localhost:6379"

    # Qdrant
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_collection_name: str = "documents"

    # MinIO
    minio_endpoint: str = "localhost:9000"
    minio_public_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minio_secret"
    minio_secure: bool = False
    # presigned URL(브라우저가 직접 접근)을 https로 만들지 여부 — 내부 접속(minio_secure)과 별개.
    # Caddy(https) 뒤에서 MinIO를 같은 출처로 중계할 때 true.
    minio_public_secure: bool = False
    # true 이면 presigned URL 을 호스트 없이 경로+쿼리로 내려준다 — 브라우저가 지금 접속한 출처로 요청하므로
    # 사내 IP/공인 IP/포트와 무관하게 동작한다. Caddy 가 서명 Host(minio_public_endpoint)로 되돌려 보낸다.
    minio_relative_urls: bool = False
    minio_bucket_originals: str = "originals"
    minio_bucket_artifacts: str = "artifacts"

    # Celery
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # 로컬 LLM 추론 서버(Ollama, docker-compose의 llm 서비스). 워커 프로세스 안에서 LLM을 올리면
    # 임베딩·재순위와 합쳐 GPU 약 10GB를 써서 추출과 겹치면 12GB를 넘었다(2026-11-13).
    llm_server_url: str = "http://llm:11434"
    # 요청이 없으면 이 시간 뒤 모델을 GPU에서 내린다. 다음 첫 요청은 적재 시간(수 초)만큼 늦다.
    llm_server_keep_alive: str = "10m"
    # Ollama 기본 문맥은 RAG 발췌문과 요약 입력(최대 12,000자)을 잘라 버릴 만큼 짧다.
    llm_server_num_ctx: int = 16384
    # 큰 문서는 추론 한 번이 300초를 넘겨 실패했다(2026-12). 모델을 올리는 시간까지 감안해 900초로 둔다
    llm_server_timeout_seconds: float = 900.0

    # Pipeline defaults
    default_chunk_max_tokens: int = 512
    default_chunk_min_tokens: int = 50
    default_chunk_overlap_tokens: int = 64
    default_embedding_model: str = "bge-m3"
    default_embedding_dimension: int = 1024

    # Upload limits
    max_upload_size_bytes: int = 200 * 1024 * 1024  # 200MB

    # OpenAI (optional)
    openai_api_key: str = ""

    # Encryption key for per-user API keys (Fernet, via PBKDF2). Falls back to secret_key when
    # unset — set a dedicated value in production so rotating secret_key doesn't
    # also invalidate every stored API key. REQUIRED in production (not a fallback).
    encryption_key: str = ""
    # 키를 바꿀 때만 쓴다. 예전 ENCRYPTION_KEY 값들(쉼표로 구분)로 기존 암호문을 계속 읽고, 새로 쓰는 값은
    # 항상 ENCRYPTION_KEY로 암호화한다. scripts/rotate_encryption_key.py로 모두 다시 암호화한 뒤 비운다.
    encryption_keys_previous: str = ""

    # Invite code required at /auth/register to grant role="admin" instead of
    # the default "viewer". Empty (default) disables admin self-registration
    # entirely — there is no other UI to promote a user to admin.
    admin_signup_code: str = ""

    # 로그인 화면의 회원가입. 꺼 두면(기본) 계정은 관리자가 사용자 화면에서 발급하고, 첫 관리자만
    # ADMIN_SIGNUP_CODE로 가입할 수 있다. AD 로그인을 켜면 이 값과 상관없이 회원가입을 받지 않는다.
    self_signup_enabled: bool = False

    # v3 마일스톤 3: 사내 Active Directory(LDAP) 로그인. 비밀번호는 환경변수로만 받는다.
    # LDAP_URL은 ldaps://host:636 이거나 LDAP_START_TLS=true와 함께 ldap://host:389 를 쓴다.
    ldap_enabled: bool = False
    ldap_url: str = ""
    ldap_start_tls: bool = False
    ldap_tls_verify: bool = True
    ldap_ca_cert_file: str = ""
    ldap_bind_dn: str = ""
    ldap_bind_password: str = ""
    ldap_base_dn: str = ""
    ldap_group_base_dn: str = ""
    # 이 그룹의 구성원은 admin 역할을 받는다(빈 값이면 AD로 관리자를 정하지 않는다).
    ldap_admin_group_dn: str = ""
    ldap_sync_interval_minutes: int = 15
    # 로컬 폴더 커넥터가 읽을 수 있는 최상위 폴더(컨테이너 안 경로). 이 밖의 경로는 등록할 수 없다.
    connector_local_root: str = "/data/sources"
    # 주기 동기화 때 아직 로그인하지 않은 AD 사용자 계정을 미리 만든다(컬렉션 공유와 파일 권한 매핑에 필요)
    ldap_preprovision_users: bool = True
    # 미리 만들지 않을 AD 계정(쉼표로 구분한 sAMAccountName 또는 이메일). 기본 제공 계정, 시스템 계정,
    # bind 계정은 이 값과 관계없이 미리 만들지 않는다. 로그인하면 그때는 계정이 생긴다.
    ldap_preprovision_exclude: str = ""
    # 평문 LDAP 허용. 개발용이며 운영(production)에서는 켤 수 없다.
    ldap_allow_insecure: bool = False

    # v3 마일스톤 4 — 외부 에이전트 연동(MCP). 직원이 발급한 개인 접근 토큰으로만 접속한다.
    mcp_enabled: bool = False
    # 이 등급까지의 문서만 클라우드 모델(OpenAI, Anthropic)로 보낸다(전체 점검 2-11). Public, Internal,
    # Confidential 가운데 하나다. 잘못된 값이면 어떤 문서도 내보내지 않는다(services/external_model_policy.py)
    external_model_max_security_level: str = "Internal"
    # 답변 추적 기록(answer_traces)을 며칠 보관할지. 0이면 지우지 않는다(전체 점검 2-8).
    # 감사 요건에 맞춰 정한다. 매일 한 번 tasks.purge_answer_traces가 지난 기록을 지운다
    answer_trace_retention_days: int = 0
    # 모니터링 수집기가 /admin/metrics를 읽을 때 쓰는 고정 토큰. 비우면 관리자 계정으로만 읽는다(전체 점검 2-8)
    metrics_token: str | None = None
    # 코드에 든 모델 목록에 더할 답변 모델(JSON 목록). 형식은 app/services/llm.py의 설명을 본다(전체 점검 2-3)
    llm_extra_models: str = ""
    # openai_compatible 추론 서버가 키를 요구할 때만 넣는다
    llm_compatible_api_key: str | None = None
    # 그림을 설명할 로컬 모델의 Ollama 태그(예: qwen2.5vl:3b). 비우면 쓰지 않고 OCR로 글자만 읽는다
    # (전체 점검 2-1). 켜면 그림마다 추론 서버를 부르므로 문서 추출과 GPU를 나눠 쓴다. 12GB GPU에서는
    # 추출 워커와 겹칠 때 메모리가 모자랄 수 있으니 GPU_MEMORY_FRACTION과 함께 정한다
    local_vision_model: str = ""
    # OIDC 통합 로그인(전체 점검 2-6). 흐름과 주의할 점은 app/services/oidc.py의 설명을 본다.
    # oidc_redirect_url은 로그인 서버에 등록한 값과 글자 하나까지 같아야 한다
    # (예: https://docvec.example.com/api/v1/auth/oidc/callback)
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_url: str = ""
    oidc_scopes: str = "openid email profile"
    # 이 클레임에 이 값이 있으면 관리자로 둔다(예: groups, docvec-admins). 비우면 모두 일반 사용자다
    oidc_admin_claim: str = ""
    oidc_admin_value: str = ""
    oidc_button_label: str = "통합 로그인(SSO)"
    # 로그인을 마친 뒤 돌아갈 화면 경로. 일회용 코드를 # 뒤에 붙여 보낸다
    oidc_post_login_path: str = "/login"
    # GPU를 쓰는 워커 프로세스 하나가 잡을 수 있는 GPU 메모리의 비율(0~1). 비우면 제한하지 않는다
    # (전체 점검 2-10). 워커마다 환경 변수 GPU_MEMORY_FRACTION으로 따로 준다. 상한을 넘으면 그 작업만
    # 메모리 부족으로 실패하고, 같은 GPU를 쓰는 답변 생성은 계속 돈다
    gpu_memory_fraction: float | None = None
    mcp_answer_model: str = "qwen2.5-3b"
    # 채팅 근거 검색의 권한 판정 위치(2026-12-02, 특허_회피와_기술_최신성_검토 4.1.1 B안).
    # prefilter: 벡터 DB 검색 요청에 등급·ACL·소유자 조건을 넣는다(기본, 지금까지의 방식).
    # postfilter: 벡터 DB에는 사용자가 고른 범위와 문서 상태만 넣어 넉넉히 가져오고, 권한은 Postgres로만 판정한다.
    acl_filter_mode: str = Field("prefilter", pattern="^(prefilter|postfilter)$")
    # 관리자가 승인한 민감정보 원문 열람이 유지되는 시간(2026-12-03, 조회자 열람 요청)
    pii_reveal_grant_hours: int = Field(24, ge=1, le=168)
    # postfilter에서 한 번에 가져올 후보 수는 필요한 수의 이 배수다. 권한 밖 후보가 많아 모자라면
    # 배수를 두 배씩 늘려 최대 acl_postfilter_max_rounds번까지 다시 가져온다
    acl_postfilter_fetch_factor: int = Field(5, ge=1, le=50)
    acl_postfilter_max_rounds: int = Field(3, ge=1, le=6)
    mcp_answer_timeout_seconds: int = 180
    # 심층 검색은 분해, 하위 질문별 검색, 종합을 거쳐 더 오래 걸린다(v3 마일스톤 5)
    mcp_deep_answer_timeout_seconds: int = 300
    # v3 마일스톤 6: 이보다 낮은 OCR 신뢰도의 쪽에서 나온 검색 결과와 인용에 경고를 붙인다(품질 블록 기본값과 같다)
    ocr_low_confidence: float = Field(0.5, ge=0.0, le=1.0)
    # 검색 화면이 워커에 맡긴 재순위를 기다리는 최대 시간(초). 넘기면 재순위 없이 결과를 낸다(services/search_rerank.py)
    search_rerank_timeout_seconds: float = Field(8.0, ge=0.5, le=60.0)
    # v3 마일스톤 7: 골든 평가 지표(적중률, 재현율, MRR)가 기준 실행보다 이만큼 넘게 떨어지면 회귀다
    golden_regression_tolerance: float = Field(0.05, ge=0.0, le=1.0)
    # 검색 설정·사전·문서 버전이 바뀐 뒤 자동 재평가까지 기다리는 시간(연달아 바뀌면 한 번만 돈다)
    golden_auto_eval_delay_seconds: int = Field(60, ge=0, le=3600)
    mcp_token_default_days: int = 90
    mcp_token_max_days: int = 365
    mcp_tokens_per_user: int = 10
    # 토큰(서비스 토큰은 토큰마다, 개인 토큰은 사용자마다) 하루 도구 호출 상한. 분당 제한을 계속 채워도 끝없이
    # 읽어 가는 일을 막는다. 0이면 상한을 두지 않는다.
    mcp_calls_per_day: int = 20000

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, v: str) -> str:
        allowed = {"development", "staging", "production", "test"}
        if v not in allowed:
            raise ValueError(f"environment must be one of {allowed}")
        return v

    # Comma-separated list of allowed frontend origins in production (e.g.
    # "https://app.example.com,https://example.com"). Falls back to a
    # deliberately-invalid placeholder so a missing env var fails CORS loudly
    # instead of silently trusting an unrelated domain.
    cors_allowed_origins: str = ""

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def qdrant_url(self) -> str:
        return f"http://{self.qdrant_host}:{self.qdrant_port}"

    _INSECURE_SECRET_KEYS = {"change-me-in-production", ""}

    @model_validator(mode="after")
    def _enforce_production_secret_key(self) -> "Settings":
        if self.is_production:
            # SECRET_KEY: must be strong and random
            if self.secret_key in self._INSECURE_SECRET_KEYS:
                raise ValueError(
                    "SECRET_KEY must be set to a strong random value in production "
                    '(e.g. `python -c "import secrets; print(secrets.token_hex(32))"`).'
                )
            # SECRET_KEY: must be at least 32 chars (256 bits)
            if len(self.secret_key) < 32:
                raise ValueError(
                    "SECRET_KEY must be at least 32 characters (256 bits) in production."
                )
            if self.ldap_enabled:
                # 빈 바인드 DN·비밀번호는 익명 바인드가 되고, 빈 base DN은 엉뚱한 범위를 동기화한다
                missing = [
                    name for name in ("ldap_url", "ldap_bind_dn", "ldap_bind_password", "ldap_base_dn")
                    if not getattr(self, name)
                ]
                if missing:
                    raise ValueError(f"LDAP_ENABLED requires {', '.join(m.upper() for m in missing)}.")
            if self.ldap_enabled and self.ldap_allow_insecure:
                raise ValueError("LDAP_ALLOW_INSECURE cannot be enabled in production.")
            # 인증서 검증을 끄면 중간자가 AD 비밀번호를 그대로 받아 간다
            if self.ldap_enabled and not self.ldap_tls_verify:
                raise ValueError(
                    "LDAP_TLS_VERIFY cannot be disabled in production; set LDAP_CA_CERT_FILE to trust a private CA."
                )
            # ENCRYPTION_KEY: BYOK Fernet key is required (do not fall back to SECRET_KEY)
            if not self.encryption_key:
                raise ValueError(
                    "ENCRYPTION_KEY must be set in production (do not rely on SECRET_KEY fallback). "
                    'Generate with: `python -c "import secrets; print(secrets.token_hex(32))"` '
                    "and pass as Fernet key."
                )
        return self


settings = Settings()
