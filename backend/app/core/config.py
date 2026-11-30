import os
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_ROOT = Path(__file__).resolve().parents[2]

PRODUCTION_ENVS = {"prod", "production"}
INTEGRATION_ENVS = {"int", "integration", "test_integration"}


def resolve_env_file() -> Path:
    """
    Pick the dotenv file for the current runtime.

    * APP_ENV=prod|production            -> .env.production (non-secret config only)
    * APP_ENV=int|integration|...        -> .env.integration (integration test config)
    * anything else (default)            -> .env.local

    APP_ENV is read from the real process environment so a deployment or test
    runner can select its file without any file needing to exist. Real
    environment variables (e.g. Cloud Run secrets) always override values from
    the file.
    """
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    if app_env in PRODUCTION_ENVS:
        name = ".env.production"
    elif app_env in INTEGRATION_ENVS:
        name = ".env.integration"
    else:
        name = ".env.local"
    return BACKEND_ROOT / name


class Settings(BaseSettings):

    # Application
    app_name: str = Field(
        default="Enterprise RAG API",
        validation_alias=AliasChoices("APP_NAME", "app_name"),
    )
    app_env: str = Field(
        default="development",
        validation_alias=AliasChoices("APP_ENV", "app_env"),
    )
    debug: bool = Field(
        default=False,
        validation_alias=AliasChoices("DEBUG", "debug"),
    )
    cors_allowed_origins: str = Field(
        default="",
        validation_alias=AliasChoices("CORS_ALLOWED_ORIGINS", "cors_allowed_origins"),
    )

    # GCP
    gcp_project_id: str = Field(
        default="",
        validation_alias=AliasChoices("GCP_PROJECT_ID", "gcp_project_id"),
    )
    gcp_region: str = Field(
        default="asia-south1",
        validation_alias=AliasChoices("GCP_REGION", "gcp_region"),
    )
    gcp_auth_mode: str = Field(
        default="wif",
        validation_alias=AliasChoices("GCP_AUTH_MODE", "gcp_auth_mode"),
    )
    # Local development only: path to a service-account JSON key.
    gcp_credential_file: str = Field(
        default="",
        validation_alias=AliasChoices("GCP_CREDENTIAL_FILE", "gcp_credential_file"),
    )
    gcp_wif_provider: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GCP_WIF_PROVIDER",
            "gcp_wif_provider",
        ),
    )
    gcp_wif_service_account: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GCP_WIF_SERVICE_ACCOUNT",
            "gcp_wif_service_account",
        ),
    )
    gcp_wif_credential_file: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GCP_WIF_CREDENTIAL_FILE",
            "gcp_wif_credential_file",
        ),
    )
    gcp_impersonate_service_account: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GCP_IMPERSONATE_SERVICE_ACCOUNT",
            "gcp_impersonate_service_account",
        ),
    )
    gcp_default_scopes: str = Field(
        default="https://www.googleapis.com/auth/cloud-platform",
        validation_alias=AliasChoices(
            "GCP_DEFAULT_SCOPES",
            "gcp_default_scopes",
        ),
    )

    # Storage
    gcs_document_bucket: str = Field(
        default="",
        validation_alias=AliasChoices("GCS_DOCUMENT_BUCKET", "GCP_DOCUMENT_BUCKET", "gcs_document_bucket"),
    )

    # AI
    vertex_ai_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("VERTEX_AI_ENABLED", "vertex_ai_enabled"),
    )
    llm_provider: str = Field(
        default="vertex_ai",
        validation_alias=AliasChoices("LLM_PROVIDER", "llm_provider"),
    )
    llm_model: str = Field(
        default="gemini-3.5-flash-lite",
        validation_alias=AliasChoices("LLM_MODEL", "llm_model"),
    )

    # Vector database
    qdrant_url: str = Field(
        default="",
        validation_alias=AliasChoices("QDRANT_URL", "qdrant_url"),
    )
    # Secret: in production it is injected by the runtime (Secret Manager).
    qdrant_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("QDRANT_API_KEY", "qdrant_api_key"),
    )

    # Ingestion / embeddings / vector store
    embedding_provider: str = Field(
        default="hash",  # "hash" (local dev/test) or "vertex"
        validation_alias=AliasChoices("EMBEDDING_PROVIDER", "embedding_provider"),
    )
    embedding_model: str = Field(
        default="text-embedding-005",
        validation_alias=AliasChoices("EMBEDDING_MODEL", "embedding_model"),
    )
    embedding_dimensions: int = Field(
        default=768,
        ge=8,
        validation_alias=AliasChoices("EMBEDDING_DIMENSIONS", "embedding_dimensions"),
    )
    vector_store: str = Field(
        default="memory",  # "memory" or "qdrant"
        validation_alias=AliasChoices("VECTOR_STORE", "vector_store"),
    )
    qdrant_collection: str = Field(
        default="rag_chunks",
        validation_alias=AliasChoices("QDRANT_COLLECTION", "qdrant_collection"),
    )
    ocr_provider: str = Field(
        default="none",  # "none" or "vertex" (Gemini multimodal for images and scanned PDFs)
        validation_alias=AliasChoices("OCR_PROVIDER", "ocr_provider"),
    )
    ocr_model: str = Field(
        default="gemini-3.5-flash-lite",
        validation_alias=AliasChoices("OCR_MODEL", "ocr_model"),
    )
    chunk_size: int = Field(
        default=1000,
        ge=100,
        validation_alias=AliasChoices("CHUNK_SIZE", "chunk_size"),
    )
    chunk_overlap: int = Field(
        default=200,
        ge=0,
        validation_alias=AliasChoices("CHUNK_OVERLAP", "chunk_overlap"),
    )
    shared_folders_root: str = Field(
        default="./.shared_folders",
        validation_alias=AliasChoices("SHARED_FOLDERS_ROOT", "shared_folders_root"),
    )
    pubsub_provider: str = Field(
        default="memory",  # "memory" (local dev/tests) or "gcp" (Google Cloud Pub/Sub)
        validation_alias=AliasChoices("PUBSUB_PROVIDER", "pubsub_provider"),
    )
    pubsub_ingestion_topic: str = Field(
        default="rag-ingestion-events",
        validation_alias=AliasChoices("PUBSUB_INGESTION_TOPIC", "pubsub_ingestion_topic"),
    )
    pubsub_ingestion_subscription: str = Field(
        default="rag-ingestion-sub",
        validation_alias=AliasChoices(
            "PUBSUB_INGESTION_SUBSCRIPTION", "pubsub_ingestion_subscription"
        ),
    )
    ingestion_state_db_path: str = Field(
        default="./.data_lake/ingestion_state.sqlite3",
        validation_alias=AliasChoices("INGESTION_STATE_DB_PATH", "ingestion_state_db_path"),
    )

    # Per-tenant isolated Vector DB collections & optional per-tenant Qdrant DB URLs / API keys
    technical_vector_collection: str = Field(
        default="rag_chunks_technical",
        validation_alias=AliasChoices(
            "TECHNICAL_VECTOR_COLLECTION",
            "TECHNICAL_QDRANT_COLLECTION",
            "technical_vector_collection",
        ),
    )
    sales_vector_collection: str = Field(
        default="rag_chunks_sales",
        validation_alias=AliasChoices(
            "SALES_VECTOR_COLLECTION",
            "SALES_QDRANT_COLLECTION",
            "sales_vector_collection",
        ),
    )
    product_vector_collection: str = Field(
        default="rag_chunks_product",
        validation_alias=AliasChoices(
            "PRODUCT_VECTOR_COLLECTION",
            "PRODUCT_QDRANT_COLLECTION",
            "product_vector_collection",
        ),
    )
    default_vector_collection: str = Field(
        default="rag_chunks_default",
        validation_alias=AliasChoices(
            "DEFAULT_VECTOR_COLLECTION",
            "DEFAULT_QDRANT_COLLECTION",
            "default_vector_collection",
        ),
    )
    tenant_vector_collections: str = Field(
        default="technical=rag_chunks_technical,sales=rag_chunks_sales,product=rag_chunks_product,default=rag_chunks_default",
        validation_alias=AliasChoices("TENANT_VECTOR_COLLECTIONS", "tenant_vector_collections"),
    )

    # Dedicated Qdrant DB URL & API Key per tenant (falls back to global QDRANT_URL / QDRANT_API_KEY)
    technical_qdrant_url: str = Field(
        default="",
        validation_alias=AliasChoices("TECHNICAL_QDRANT_URL", "technical_qdrant_url"),
    )
    technical_qdrant_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("TECHNICAL_QDRANT_API_KEY", "technical_qdrant_api_key"),
    )
    sales_qdrant_url: str = Field(
        default="",
        validation_alias=AliasChoices("SALES_QDRANT_URL", "sales_qdrant_url"),
    )
    sales_qdrant_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("SALES_QDRANT_API_KEY", "sales_qdrant_api_key"),
    )
    product_qdrant_url: str = Field(
        default="",
        validation_alias=AliasChoices("PRODUCT_QDRANT_URL", "product_qdrant_url"),
    )
    product_qdrant_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("PRODUCT_QDRANT_API_KEY", "product_qdrant_api_key"),
    )

    # Local on-disk Qdrant-compatible database paths per tenant (when QDRANT_LOCAL_PATH is set or Qdrant HTTP server is offline)
    qdrant_local_path: str = Field(
        default="./.qdrant_db",
        validation_alias=AliasChoices("QDRANT_LOCAL_PATH", "qdrant_local_path"),
    )
    technical_qdrant_db_path: str = Field(
        default="./.qdrant_db/technical.sqlite3",
        validation_alias=AliasChoices("TECHNICAL_QDRANT_DB_PATH", "technical_qdrant_db_path"),
    )
    sales_qdrant_db_path: str = Field(
        default="./.qdrant_db/sales.sqlite3",
        validation_alias=AliasChoices("SALES_QDRANT_DB_PATH", "sales_qdrant_db_path"),
    )
    product_qdrant_db_path: str = Field(
        default="./.qdrant_db/product.sqlite3",
        validation_alias=AliasChoices("PRODUCT_QDRANT_DB_PATH", "product_qdrant_db_path"),
    )
    default_qdrant_db_path: str = Field(
        default="./.qdrant_db/default.sqlite3",
        validation_alias=AliasChoices("DEFAULT_QDRANT_DB_PATH", "default_qdrant_db_path"),
    )

    # Multi-tenancy
    default_tenant_id: str = Field(
        default="default",
        validation_alias=AliasChoices("DEFAULT_TENANT_ID", "default_tenant_id"),
    )
    require_tenant_header: bool = Field(
        default=False,
        validation_alias=AliasChoices("REQUIRE_TENANT_HEADER", "require_tenant_header"),
    )
    enforce_tenant_path_prefix: bool = Field(
        default=False,  # when true, GCS/EDH shared paths must start with "<tenant_id>/"
        validation_alias=AliasChoices("ENFORCE_TENANT_PATH_PREFIX", "enforce_tenant_path_prefix"),
    )

    # GCP-native vector store (Firestore vector search) and image asset storage
    firestore_database: str = Field(
        default="(default)",
        validation_alias=AliasChoices("FIRESTORE_DATABASE", "firestore_database"),
    )
    firestore_collection: str = Field(
        default="rag_chunks",
        validation_alias=AliasChoices("FIRESTORE_COLLECTION", "firestore_collection"),
    )
    asset_store: str = Field(
        default="local",  # "local" (dev) or "gcs" (Google Cloud Storage)
        validation_alias=AliasChoices("ASSET_STORE", "asset_store"),
    )
    asset_local_dir: str = Field(
        default="./.assets",
        validation_alias=AliasChoices("ASSET_LOCAL_DIR", "asset_local_dir"),
    )
    asset_gcs_prefix: str = Field(
        default="assets",
        validation_alias=AliasChoices("ASSET_GCS_PREFIX", "asset_gcs_prefix"),
    )

    # Large-document safeguards
    max_document_bytes: int = Field(
        default=100 * 1024 * 1024,
        ge=1024,
        validation_alias=AliasChoices("MAX_DOCUMENT_BYTES", "max_document_bytes"),
    )
    max_chunks_per_document: int = Field(
        default=20000,
        ge=1,
        validation_alias=AliasChoices("MAX_CHUNKS_PER_DOCUMENT", "max_chunks_per_document"),
    )
    embed_batch_size: int = Field(
        default=64,
        ge=1,
        le=250,
        validation_alias=AliasChoices("EMBED_BATCH_SIZE", "embed_batch_size"),
    )
    caption_embedded_images: bool = Field(
        default=False,  # OCR/caption images found inside documents (needs OCR_PROVIDER=vertex)
        validation_alias=AliasChoices("CAPTION_EMBEDDED_IMAGES", "caption_embedded_images"),
    )
    application_config_path: str = Field(
        default=str(BACKEND_ROOT / "app" / "core" / "application_taxonomy_config.json"),
        validation_alias=AliasChoices("APPLICATION_CONFIG_PATH", "application_config_path"),
    )

    # Secret: shared API key for the X-API-Key header. Mandatory in production.
    api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("API_KEY", "api_key"),
    )
    # Per-process requests/minute per caller; 0 disables rate limiting.
    rate_limit_per_minute: int = Field(
        default=300,
        ge=0,
        validation_alias=AliasChoices("RATE_LIMIT_PER_MINUTE", "rate_limit_per_minute"),
    )

    model_config = SettingsConfigDict(
        env_file=resolve_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in PRODUCTION_ENVS

    def resolved_cors_allowed_origins(self) -> list[str]:
        origins = [
            origin.strip().rstrip("/")
            for origin in self.cors_allowed_origins.split(",")
            if origin.strip()
        ]
        if not origins and not self.is_production:
            return ["http://localhost:5173", "http://127.0.0.1:5173"]
        return origins

    def resolved_tenant_vector_collections(self) -> dict[str, str]:
        """Return the ``tenant_id -> vector_db_collection`` mapping configured in the env file."""
        mapping: dict[str, str] = {
            "technical": self.technical_vector_collection.strip() or "rag_chunks_technical",
            "sales": self.sales_vector_collection.strip() or "rag_chunks_sales",
            "product": self.product_vector_collection.strip() or "rag_chunks_product",
            "default": self.default_vector_collection.strip() or "rag_chunks_default",
        }
        for pair in (self.tenant_vector_collections or "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.strip() and v.strip():
                    mapping[k.strip().lower()] = v.strip()
        return mapping

    def vector_collection_for_tenant(self, tenant_id: str) -> str:
        """Return the dedicated vector database collection name for ``tenant_id``."""
        clean = (tenant_id or "default").strip().lower()
        mapping = self.resolved_tenant_vector_collections()
        if clean in mapping:
            return mapping[clean]
        safe = "".join(c if (c.isalnum() or c == "_") else "_" for c in clean)
        return f"rag_chunks_{safe}"

    def qdrant_url_for_tenant(self, tenant_id: str) -> str:
        """Return the Qdrant DB URL for ``tenant_id`` (per-tenant override or global ``QDRANT_URL``)."""
        clean = (tenant_id or "default").strip().lower()
        per_tenant = {
            "technical": self.technical_qdrant_url.strip(),
            "sales": self.sales_qdrant_url.strip(),
            "product": self.product_qdrant_url.strip(),
        }
        return per_tenant.get(clean) or self.qdrant_url.strip()

    def qdrant_api_key_for_tenant(self, tenant_id: str) -> str:
        """Return the Qdrant API key for ``tenant_id`` (per-tenant override or global ``QDRANT_API_KEY``)."""
        clean = (tenant_id or "default").strip().lower()
        per_tenant = {
            "technical": self.technical_qdrant_api_key.get_secret_value().strip(),
            "sales": self.sales_qdrant_api_key.get_secret_value().strip(),
            "product": self.product_qdrant_api_key.get_secret_value().strip(),
        }
        return per_tenant.get(clean) or self.qdrant_api_key.get_secret_value().strip()

    def qdrant_db_path_for_tenant(self, tenant_id: str) -> Path:
        """Return the on-disk local Qdrant database file path for ``tenant_id``."""
        clean = (tenant_id or "default").strip().lower()
        per_tenant = {
            "technical": self.technical_qdrant_db_path.strip(),
            "sales": self.sales_qdrant_db_path.strip(),
            "product": self.product_qdrant_db_path.strip(),
            "default": self.default_qdrant_db_path.strip(),
        }
        raw = per_tenant.get(clean)
        if not raw:
            base = Path(self.qdrant_local_path.strip() or "./.qdrant_db")
            safe = "".join(c if (c.isalnum() or c == "_") else "_" for c in clean)
            raw = str(base / f"{safe}.sqlite3")
        p = Path(raw)
        return p if p.is_absolute() else (BACKEND_ROOT / p).resolve()

    @model_validator(mode="after")
    def _validate_production(self) -> "Settings":
        """Fail fast on unsafe or incomplete production configuration."""
        if not self.is_production:
            return self
        problems = []
        if self.debug:
            problems.append("DEBUG must be false")
        if self.gcp_auth_mode.strip().lower() != "wif":
            problems.append("GCP_AUTH_MODE must be 'wif'")
        if not self.gcp_project_id:
            problems.append("GCP_PROJECT_ID is required")
        if not self.gcs_document_bucket:
            problems.append("GCS_DOCUMENT_BUCKET is required")
        if not self.qdrant_url:
            problems.append("QDRANT_URL is required")
        if not self.qdrant_api_key.get_secret_value():
            problems.append(
                "QDRANT_API_KEY must be injected by the runtime "
                "(Secret Manager -> env var), not stored in a file"
            )
        if not self.api_key.get_secret_value():
            problems.append("API_KEY must be injected by the runtime (Secret Manager)")
        if problems:
            raise ValueError("Invalid production configuration: " + "; ".join(problems))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def get_integration_settings() -> Settings:
    """Load settings from ``backend/tests/integration/.env.integration`` (with fallbacks)."""
    candidates = (
        BACKEND_ROOT / ".env.local",
        BACKEND_ROOT / ".env.integration",
        BACKEND_ROOT / "tests" / "integration" / ".env.integration",
    )
    env_files = tuple(p for p in candidates if p.exists())
    return Settings(_env_file=env_files or None)

