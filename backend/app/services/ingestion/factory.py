"""Build the process-wide IngestionService from application settings."""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from app.auth.gcp import get_gcp_credentials
from app.core.config import BACKEND_ROOT, Settings, get_settings
from app.services.ingestion.app_config import ApplicationConfigRegistry
from app.services.ingestion.asset_store import AssetStore, GcsAssetStore, LocalAssetStore
from app.services.ingestion.embedder import Embedder, HashEmbedder, VertexEmbedder
from app.services.ingestion.ocr import OcrProvider, VertexGeminiOcr
from app.services.ingestion.pubsub import (
    GcpPubSubBroker,
    InMemoryPubSubBroker,
    PubSubBroker,
)
from app.services.ingestion.service import IngestionService
from app.services.ingestion.state_store import SqliteIngestionStateStore
from app.services.ingestion.vector_store import (
    GcpFirestoreVectorStore,
    InMemoryVectorStore,
    LocalQdrantVectorStore,
    MultiTenantVectorStoreRouter,
    QdrantVectorStore,
    VectorStore,
)
from app.services.storage.storage_service import get_storage_service


def build_embedder(settings: Settings) -> Embedder:
    if settings.embedding_provider.strip().lower() in {"vertex", "vertex_ai", "gcp"}:
        return VertexEmbedder(
            project_id=settings.gcp_project_id,
            region=settings.gcp_region,
            model=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            credentials_getter=get_gcp_credentials,
        )
    return HashEmbedder(settings.embedding_dimensions)


def build_vector_store(settings: Settings) -> VectorStore:
    """Build a per-tenant isolated VectorStore router so each tenant has its own dedicated Vector DB / collection."""
    kind = settings.vector_store.strip().lower()

    def _create_tenant_store(tenant_id: str, collection_name: str) -> VectorStore:
        if kind in {"gcp", "firestore", "vertex"}:
            return GcpFirestoreVectorStore(
                project_id=settings.gcp_project_id,
                database=settings.firestore_database,
                collection=collection_name,
                credentials_getter=get_gcp_credentials,
            )
        if kind == "qdrant_local":
            return LocalQdrantVectorStore(
                db_path=settings.qdrant_db_path_for_tenant(tenant_id),
                collection=collection_name,
            )
        tenant_qdrant_url = settings.qdrant_url_for_tenant(tenant_id)
        if kind == "qdrant":
            if tenant_qdrant_url and not tenant_qdrant_url.startswith("local://"):
                return QdrantVectorStore(
                    url=tenant_qdrant_url,
                    collection=collection_name,
                    api_key=settings.qdrant_api_key_for_tenant(tenant_id),
                )
            return LocalQdrantVectorStore(
                db_path=settings.qdrant_db_path_for_tenant(tenant_id),
                collection=collection_name,
            )
        return InMemoryVectorStore(collection=collection_name)

    return MultiTenantVectorStoreRouter(
        store_factory=_create_tenant_store,
        collection_resolver=settings.vector_collection_for_tenant,
    )


def build_ocr(settings: Settings) -> OcrProvider | None:
    if settings.ocr_provider.strip().lower() in {"vertex", "vertex_ai", "gcp"}:
        return VertexGeminiOcr(
            project_id=settings.gcp_project_id,
            region=settings.gcp_region,
            model=settings.ocr_model,
            credentials_getter=get_gcp_credentials,
        )
    return None


def build_pubsub(settings: Settings) -> PubSubBroker:
    if settings.pubsub_provider.strip().lower() == "gcp":
        return GcpPubSubBroker(
            project_id=settings.gcp_project_id,
            topic=settings.pubsub_ingestion_topic,
            subscription=settings.pubsub_ingestion_subscription,
            credentials_getter=get_gcp_credentials,
        )
    return InMemoryPubSubBroker(
        topic=settings.pubsub_ingestion_topic,
        subscription=settings.pubsub_ingestion_subscription,
    )


def _resolve_backend_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    p = Path(cleaned)
    if p.is_absolute():
        return str(p)
    return str((BACKEND_ROOT / p).resolve())


def build_asset_store(settings: Settings) -> AssetStore:
    if settings.asset_store.strip().lower() == "gcs":
        return GcsAssetStore(
            get_storage_service(),
            bucket_name=settings.gcs_document_bucket,
            prefix=settings.asset_gcs_prefix,
        )
    return LocalAssetStore(_resolve_backend_path(settings.asset_local_dir))


def create_ingestion_service(settings: Settings | None = None) -> IngestionService:
    resolved = settings or get_settings()
    resolved_state_db = _resolve_backend_path(resolved.ingestion_state_db_path)
    state_store = (
        SqliteIngestionStateStore(resolved_state_db)
        if resolved_state_db
        else None
    )
    app_configs = ApplicationConfigRegistry(
        resolved.application_config_path,
        chunk_size=resolved.chunk_size,
        chunk_overlap=resolved.chunk_overlap,
        state_store=state_store,
    )
    return IngestionService(
        embedder=build_embedder(resolved),
        vector_store=build_vector_store(resolved),
        chunk_size=resolved.chunk_size,
        chunk_overlap=resolved.chunk_overlap,
        ocr=build_ocr(resolved),
        pubsub=build_pubsub(resolved),
        state_store=state_store,
        app_configs=app_configs,
        asset_store=build_asset_store(resolved),
        embed_batch_size=resolved.embed_batch_size,
        max_document_bytes=resolved.max_document_bytes,
        max_chunks_per_document=resolved.max_chunks_per_document,
        caption_embedded_images=resolved.caption_embedded_images,
    )


_ingestion_service_lock = Lock()
_ingestion_service: IngestionService | None = None


def get_ingestion_service() -> IngestionService:
    global _ingestion_service
    with _ingestion_service_lock:
        if _ingestion_service is None:
            _ingestion_service = create_ingestion_service()
        return _ingestion_service
