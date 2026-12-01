from app.core.config import Settings, get_settings
from app.services.ingestion.factory import get_ingestion_service
from app.services.ingestion.service import IngestionService
from app.services.orchestration import MultiRagOrchestrator, get_orchestration_service
from app.services.rag.query_service import RagQueryService, get_rag_query_service
from app.services.storage.storage_service import StorageService, get_storage_service


def get_app_settings() -> Settings:
    """Return the cached application settings object."""
    return get_settings()


def get_storage_service_dependency() -> StorageService:
    """FastAPI dependency that resolves a production-safe storage service."""
    return get_storage_service()


def get_ingestion_service_dependency() -> IngestionService:
    """FastAPI dependency that resolves the document ingestion service."""
    return get_ingestion_service()


def get_rag_query_service_dependency() -> RagQueryService:
    """FastAPI dependency that resolves the Phase 2 RAG query service."""
    return get_rag_query_service()


def get_orchestration_service_dependency() -> MultiRagOrchestrator:
    """FastAPI dependency that resolves the Multi-RAG Orchestration & Routing service."""
    return get_orchestration_service()
