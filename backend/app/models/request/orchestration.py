"""Request and response schemas for ``/orchestration/route`` and ``/orchestration/query``."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.models.request.rag_query import RagCitationResponse


class OrchestrationRouteRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000, description="User question to classify and route")
    allowed_tenants: list[str] | None = Field(
        default=None,
        description="Optional RBAC/entitlement allowlist of tenant IDs (e.g. ['technical', 'product'])",
    )
    allowed_applications: list[str] | None = Field(
        default=None,
        description="Optional allowlist of application IDs (e.g. ['CPQ', 'CustomerExperience'])",
    )
    preferred_application_id: str | None = Field(
        default=None,
        description="Optional soft hint for caller's current application context",
    )
    max_routes: int = Field(default=2, ge=1, le=5, description="Maximum RAG targets to fan out to")
    use_llm_router: bool = Field(
        default=True,
        description="Consult Gemini intent classifier when deterministic skill score is ambiguous",
    )


class OrchestrationQueryRequest(OrchestrationRouteRequest):
    enable_fallback: bool = Field(
        default=True,
        description="Automatically try next-best RAG targets if primary route is ungrounded or low-confidence",
    )
    top_k: int | None = Field(default=None, ge=1, le=25)
    expand_linked_documents: bool | None = Field(default=None)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    language: str | None = None
    brand: str | None = None
    series: str | None = None
    model: str | None = None
    technical_skills: list[str] | None = None
    facets: dict[str, Any] | None = None
    filters: dict[str, Any] | None = None

    def resolved_facets(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.facets or {})
        for key in ("language", "brand", "series", "model", "technical_skills"):
            val = getattr(self, key)
            if val not in (None, "", []):
                out[key] = val
        return out


class RagRouteTargetResponse(BaseModel):
    tenant_id: str
    tenant_name: str
    application_id: str
    vector_db_collection: str
    confidence: float
    reason: str
    matched_skills: list[str] = Field(default_factory=list)
    indexed_documents: int = 0
    stage: str = "skill_and_domain_scorer"


class RoutingDecisionResponse(BaseModel):
    query: str
    core_topic: str
    strategy_used: str
    is_multi_rag: bool
    primary_route: RagRouteTargetResponse
    selected_routes: list[RagRouteTargetResponse]
    candidate_scores: list[RagRouteTargetResponse] = Field(default_factory=list)


class RouteExecutionSummaryResponse(BaseModel):
    tenant_id: str
    application_id: str
    vector_db_collection: str
    grounded: bool
    top_score: float
    citation_count: int
    used_as_fallback: bool = False
    error: str = ""


class OrchestratedCitationResponse(RagCitationResponse):
    origin_tenant_id: str = ""
    origin_application_id: str = ""
    origin_vector_db_collection: str = ""


class OrchestrationQueryResponse(BaseModel):
    tenant_id: str
    vector_db_collection: str
    retrieval_strategy: str
    application_id: str
    query: str
    answer: str
    grounded: bool
    routing: RoutingDecisionResponse
    route_executions: list[RouteExecutionSummaryResponse]
    citations: list[OrchestratedCitationResponse]
    linked_documents_included: list[str] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list)
