"""Data models for Multi-RAG Routing and Orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.services.rag.query_service import RetrievedChunk


@dataclass(frozen=True)
class RagRouteTarget:
    """A scored candidate RAG target ``(tenant_id, application_id)``."""

    tenant_id: str
    tenant_name: str
    application_id: str
    vector_db_collection: str
    confidence: float
    reason: str
    matched_skills: list[str] = field(default_factory=list)
    indexed_documents: int = 0
    stage: str = "skill_and_domain_scorer"


@dataclass(frozen=True)
class RoutingDecision:
    """Explainable decision describing which RAG(s) were chosen and why."""

    query: str
    core_topic: str
    strategy_used: str
    is_multi_rag: bool
    primary_route: RagRouteTarget
    selected_routes: list[RagRouteTarget]
    candidate_scores: list[RagRouteTarget] = field(default_factory=list)


@dataclass(frozen=True)
class RouteExecutionSummary:
    """Per-RAG execution telemetry for observability and fallback tracing."""

    tenant_id: str
    application_id: str
    vector_db_collection: str
    grounded: bool
    top_score: float
    citation_count: int
    used_as_fallback: bool = False
    error: str = ""


@dataclass(frozen=True)
class OrchestratedCitation:
    """Retrieved chunk enriched with its originating RAG ``tenant_id`` and ``application_id``."""

    tenant_id: str
    application_id: str
    vector_db_collection: str
    chunk: RetrievedChunk


@dataclass(frozen=True)
class OrchestratedRagAnswer:
    """Unified Multi-RAG answer, routing trace, citations, and synchronized step images."""

    tenant_id: str
    application_id: str
    vector_db_collection: str
    retrieval_strategy: str
    query: str
    answer: str
    grounded: bool
    routing: RoutingDecision
    route_executions: list[RouteExecutionSummary]
    citations: list[OrchestratedCitation]
    linked_documents_included: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
