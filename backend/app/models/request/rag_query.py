"""Request and response models for ``POST /rag/query``."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.services.ingestion.registry import DEFAULT_APPLICATION_ID, validate_application_id


class RagQueryRequest(BaseModel):
    application_id: str = Field(
        default=DEFAULT_APPLICATION_ID,
        description="Application ID (e.g. CPQ, CustomerExperience)",
    )
    query: str = Field(..., min_length=1, max_length=4000, description="User question")
    top_k: int | None = Field(default=None, ge=1, le=25, description="Maximum primary chunks to retrieve")
    expand_linked_documents: bool | None = Field(
        default=None,
        description="Automatically include chunks from Admin-Portal linked documents",
    )
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)

    # Taxonomy facet filter shortcuts + generic facets dict
    language: str | None = Field(default=None, description="Filter by language (e.g. en, es, de)")
    brand: str | None = Field(default=None, description="Filter by brand (e.g. acme, siemens)")
    series: str | None = Field(default=None, description="Filter by product series (e.g. x500)")
    model: str | None = Field(default=None, description="Filter by product model (e.g. x520-pro)")
    technical_skills: list[str] | None = Field(
        default=None,
        description="Filter by one or more technical skills (e.g. ['hydraulics', 'plc'])",
    )
    facets: dict[str, Any] | None = Field(
        default=None,
        description="Additional per-application taxonomy facet filters",
    )
    filters: dict[str, Any] | None = Field(
        default=None,
        description="Optional raw payload metadata filters",
    )

    @model_validator(mode="after")
    def _validate_app(self) -> "RagQueryRequest":
        self.application_id = validate_application_id(self.application_id)
        return self

    def resolved_facets(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.facets or {})
        for key in ("language", "brand", "series", "model", "technical_skills"):
            val = getattr(self, key)
            if val not in (None, "", []):
                out[key] = val
        return out


class RagCitationResponse(BaseModel):
    citation_index: int
    document_id: str
    doc_id: str
    source: str
    chunk_index: int
    score: float
    vss_score: float = 0.0
    semantic_boost: float = 0.0
    facet_boost: float = 0.0
    text: str
    is_linked_document: bool = False
    heading: str = ""
    section: str = ""
    subsection: str = ""
    heading_path: list[str] = Field(default_factory=list)
    page: int | None = None
    image_uris: list[str] = Field(default_factory=list)
    chunking_strategy: str = ""
    chunking_sub_strategy: str = ""
    chunk_type: str = ""
    entity_key: str = ""
    table_columns: list[str] = Field(default_factory=list)
    row_count: int = 0
    parent_chunk_id: str = ""
    parent_text: str = ""
    contextual_header: str = ""
    layout_type: str = ""
    taxonomy: dict[str, Any] = Field(default_factory=dict)


class RagQueryResponse(BaseModel):
    tenant_id: str = "default"
    vector_db_collection: str = ""
    retrieval_strategy: str = "hybrid_vss_cosine_semantic_rerank"
    application_id: str
    query: str
    answer: str
    grounded: bool
    citations: list[RagCitationResponse]
    linked_documents_included: list[str]
    images: list[str] = Field(default_factory=list)
