"""Request/response models for the multi-tenant, multi-application ingestion and linking API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.services.ingestion.registry import DEFAULT_APPLICATION_ID, validate_application_id

SharedFolderProvider = Literal[
    "filesystem",
    "gcs",
]


def _merge_taxonomy_fields(obj: Any) -> dict[str, Any] | None:
    out: dict[str, Any] = dict(getattr(obj, "taxonomy", None) or {})
    for key in ("language", "brand", "series", "model", "technical_skills"):
        val = getattr(obj, key, None)
        if val not in (None, "", []):
            out[key] = val
    return out or None


class ApplicationCreateRequest(BaseModel):
    """Register or update an application (e.g. ``CPQ``, ``CustomerExperience``, or a new application)."""

    application_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    name: str = Field(default="", description="Display name for the Admin Portal")
    description: str = Field(default="", description="Optional description")
    chunking: dict[str, Any] | None = Field(
        default=None,
        description="Optional per-application chunking override (chunk_size, chunk_overlap, prepend_taxonomy_header_for_embedding)",
    )
    retrieval: dict[str, Any] | None = Field(
        default=None,
        description="Optional per-application retrieval override (top_k, min_score, two_stage_soft_fallback, facet_match_boost)",
    )
    facets: list[dict[str, Any]] | None = Field(
        default=None,
        description="Optional per-application taxonomy facet definitions",
    )

    @model_validator(mode="after")
    def _validate_app_id(self) -> "ApplicationCreateRequest":
        self.application_id = validate_application_id(self.application_id)
        return self


class ApplicationConfigUpdateRequest(BaseModel):
    """Update chunking, retrieval, skills, allowed types, or taxonomy facets for an application."""

    name: str | None = None
    tenant_name: str | None = None
    description: str | None = None
    skills: list[str] | None = None
    allowed_types: list[str] | None = None
    chunking: dict[str, Any] | None = None
    retrieval: dict[str, Any] | None = None
    auto_extraction: dict[str, Any] | None = None
    facets: list[dict[str, Any]] | None = None


class TenantConfigUpdateRequest(BaseModel):
    """Create or update tenant configuration (``tenant_name``, ``skills``, ``allowed_types``)."""

    tenant_name: str | None = Field(default=None, description="Display name of the tenant")
    description: str | None = Field(default=None, description="Optional tenant description")
    skills: list[str] | None = Field(
        default=None,
        description="Skills catalog for this tenant (used for facet tagging and auto-detection)",
    )
    allowed_types: list[str] | None = Field(
        default=None,
        description="Allowed file extensions for uploads & ingestion (e.g. ['.pdf', '.docx', '.txt'])",
    )


class TenantConfigResponse(BaseModel):
    tenant_id: str
    tenant_name: str
    description: str = ""
    skills: list[str]
    allowed_types: list[str]
    vector_db_collection: str = ""


class ApplicationInfoResponse(BaseModel):
    tenant_id: str = "default"
    application_id: str
    name: str
    description: str
    created_at: str


class IngestionJobRequest(BaseModel):
    application_id: str = Field(
        default=DEFAULT_APPLICATION_ID,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    source_type: Literal["gcs", "shared_path"]

    # gcs (explicit object list)
    object_names: list[str] = Field(default_factory=list, max_length=100)
    limit: int = Field(default=200, ge=1, le=2000)

    # shared_path
    provider: SharedFolderProvider = Field(
        default="filesystem",
        description="Folder provider: filesystem | gcs",
    )
    shared_paths: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="One or more folder or file paths to scan and ingest in the background",
    )
    zone: Literal["landing", "quarantine", "raw", "curated", "gold"] = Field(
        default="raw",
        description="Data zone tag for folder ingestion",
    )

    # Taxonomy facets (explicit or shortcut fields)
    language: str | None = None
    brand: str | None = None
    series: str | None = None
    model: str | None = None
    technical_skills: list[str] | None = None
    taxonomy: dict[str, Any] | None = Field(
        default=None,
        description="Optional taxonomy facet values (language, brand, series, model, technical_skills, etc.)",
    )

    @model_validator(mode="after")
    def _check_source(self) -> "IngestionJobRequest":
        self.application_id = validate_application_id(self.application_id)
        if self.source_type == "gcs" and not self.object_names:
            raise ValueError("object_names is required for source_type 'gcs'")
        if self.source_type == "shared_path" and not self.shared_paths:
            raise ValueError(f"shared_paths is required for source_type {self.source_type!r}")
        self.taxonomy = _merge_taxonomy_fields(self)
        return self


class SharedPathIngestionRequest(BaseModel):
    """Generic request payload for ``POST /ingestion/shared-paths`` (filesystem or GCS)."""

    application_id: str = Field(
        default=DEFAULT_APPLICATION_ID,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    provider: SharedFolderProvider = Field(
        default="filesystem",
        description="Folder provider: filesystem | gcs",
    )
    shared_paths: list[str] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="One or more shared folder paths or prefixes to scan and ingest in the background",
    )
    zone: Literal["landing", "quarantine", "raw", "curated", "gold"] = Field(default="raw")
    limit: int = Field(default=200, ge=1, le=2000)
    language: str | None = None
    brand: str | None = None
    series: str | None = None
    model: str | None = None
    technical_skills: list[str] | None = None
    taxonomy: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_app(self) -> "SharedPathIngestionRequest":
        self.application_id = validate_application_id(self.application_id)
        self.taxonomy = _merge_taxonomy_fields(self)
        return self


class IngestionJobResponse(BaseModel):
    job_id: str
    tenant_id: str = "default"
    application_id: str
    source_type: str
    status: str
    files_discovered: int
    files_processed: int
    files_succeeded: int
    files_failed: int
    processed_files: list[str]
    documents_total: int
    documents_indexed: int
    documents_skipped: int
    chunks_indexed: int
    errors: list[str]
    created_at: str
    finished_at: str | None = None


class CreateDocumentLinkRequest(BaseModel):
    """Admin Portal request to link a document to another document."""

    target_document_id: str = Field(..., min_length=1, description="Target document ID")
    relation_type: str = Field(
        default="depends_on",
        description="Relationship type: related | depends_on | attachment_of | amends | supersedes | references",
    )
    created_by: str = Field(default="", description="Admin identifier who created the link")


class UpdateDocumentTaxonomyRequest(BaseModel):
    """Admin Portal request to update taxonomy facets on an indexed document without re-embedding."""

    language: str | None = None
    brand: str | None = None
    series: str | None = None
    model: str | None = None
    technical_skills: list[str] | None = None
    taxonomy: dict[str, Any] | None = None

    def resolved_updates(self) -> dict[str, Any]:
        return _merge_taxonomy_fields(self) or {}


class DocumentLinkResponse(BaseModel):
    link_id: str
    tenant_id: str = "default"
    application_id: str
    source_document_id: str
    target_document_id: str
    relation_type: str
    created_by: str
    created_at: str


class DocumentLinksOverviewResponse(BaseModel):
    document_id: str
    tenant_id: str = "default"
    application_id: str
    outgoing: list[DocumentLinkResponse]
    incoming: list[DocumentLinkResponse]
    linked_document_ids: list[str]


class IndexedDocumentResponse(BaseModel):
    document_id: str
    tenant_id: str = "default"
    application_id: str
    source: str
    filename: str
    version_id: str
    chunk_count: int
    indexed_at: str
    linked_document_ids: list[str]
    taxonomy: dict[str, Any] = Field(default_factory=dict)
    image_count: int = 0
    structured: bool = False
    chunking_strategy: str = ""


class IngestionWebhookEventRequest(BaseModel):
    """Push event payload received by ``POST /ingestion/events/webhook``."""

    event_type: Literal["file.created", "file.updated", "record.updated", "folder.detected"] = Field(
        default="file.created",
        description="Type of event triggering background ingestion",
    )
    application_id: str = Field(
        default=DEFAULT_APPLICATION_ID,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    provider: SharedFolderProvider = Field(
        default="filesystem",
        description="Source provider where the file/folder event occurred",
    )
    paths: list[str] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="File or folder paths affected by the event",
    )
    zone: Literal["landing", "quarantine", "raw", "curated", "gold"] = Field(default="raw")

    @model_validator(mode="after")
    def _validate_app(self) -> "IngestionWebhookEventRequest":
        self.application_id = validate_application_id(self.application_id)
        return self


class FolderWatchSubscriptionRequest(BaseModel):
    """Register a shared folder to be watched by the Event Listener."""

    application_id: str = Field(
        default=DEFAULT_APPLICATION_ID,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    provider: SharedFolderProvider = Field(default="filesystem")
    shared_path: str = Field(..., min_length=1, description="Folder path or prefix to watch")
    zone: Literal["landing", "quarantine", "raw", "curated", "gold"] = Field(default="raw")

    @model_validator(mode="after")
    def _validate_app(self) -> "FolderWatchSubscriptionRequest":
        self.application_id = validate_application_id(self.application_id)
        return self


class FolderWatchSubscriptionResponse(BaseModel):
    subscription_id: str
    application_id: str
    provider: str
    shared_path: str
    zone: str
    enabled: bool
    events_triggered: int
    files_detected_total: int
    last_polled_at: str | None = None
    last_job_id: str | None = None
    created_at: str


class IngestionEventResponse(BaseModel):
    event_id: str
    event_type: str
    application_id: str
    provider: str
    paths: list[str]
    zone: str
    received_at: str
    job_id: str
    pubsub_message_id: str | None = None


class PubSubPushEnvelopeRequest(BaseModel):
    """Standard Google Cloud Pub/Sub Push Subscription request envelope."""

    message: dict = Field(..., description="Pub/Sub message object with base64 'data' and 'attributes'")
    subscription: str = Field(default="", description="Full Pub/Sub subscription resource name")


class PubSubPublishResponse(BaseModel):
    message_id: str
    event_id: str
    application_id: str
    provider: str
    paths: list[str]
