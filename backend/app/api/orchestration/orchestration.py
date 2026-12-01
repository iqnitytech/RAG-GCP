"""Multi-RAG Orchestration API router: ``POST /orchestration/route`` and ``POST /orchestration/query``."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header
from fastapi.concurrency import run_in_threadpool

from app.core.security import rate_limit, require_api_key
from app.dependencies import get_orchestration_service_dependency
from app.models.request.orchestration import (
    OrchestratedCitationResponse,
    OrchestrationQueryRequest,
    OrchestrationQueryResponse,
    OrchestrationRouteRequest,
    RagRouteTargetResponse,
    RouteExecutionSummaryResponse,
    RoutingDecisionResponse,
)
from app.services.orchestration import MultiRagOrchestrator, RagRouteTarget, RoutingDecision

router = APIRouter(
    prefix="/orchestration",
    tags=["Multi-RAG Orchestration"],
    dependencies=[Depends(require_api_key), Depends(rate_limit)],
)


def _to_target_resp(t: RagRouteTarget) -> RagRouteTargetResponse:
    return RagRouteTargetResponse(
        tenant_id=t.tenant_id,
        tenant_name=t.tenant_name,
        application_id=t.application_id,
        vector_db_collection=t.vector_db_collection,
        confidence=t.confidence,
        reason=t.reason,
        matched_skills=t.matched_skills,
        indexed_documents=t.indexed_documents,
        stage=t.stage,
    )


def _to_decision_resp(d: RoutingDecision) -> RoutingDecisionResponse:
    return RoutingDecisionResponse(
        query=d.query,
        core_topic=d.core_topic,
        strategy_used=d.strategy_used,
        is_multi_rag=d.is_multi_rag,
        primary_route=_to_target_resp(d.primary_route),
        selected_routes=[_to_target_resp(r) for r in d.selected_routes],
        candidate_scores=[_to_target_resp(c) for c in d.candidate_scores],
    )


@router.post(
    "/route",
    response_model=RoutingDecisionResponse,
    summary="Inspect which RAG(s) and Vector DB(s) the orchestrator selects for a question",
)
async def route_multi_rag(
    request: OrchestrationRouteRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    orchestrator: MultiRagOrchestrator = Depends(get_orchestration_service_dependency),
) -> RoutingDecisionResponse:
    decision = await run_in_threadpool(
        orchestrator.route_only,
        request.query,
        allowed_tenants=request.allowed_tenants,
        allowed_applications=request.allowed_applications,
        preferred_tenant_id=x_tenant_id,
        preferred_application_id=request.preferred_application_id,
        max_routes=request.max_routes,
        use_llm_router=request.use_llm_router,
    )
    return _to_decision_resp(decision)


@router.post(
    "/query",
    response_model=OrchestrationQueryResponse,
    summary="Auto-route across multiple RAG domains/applications, execute in parallel, and synthesize",
)
async def query_multi_rag(
    request: OrchestrationQueryRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    orchestrator: MultiRagOrchestrator = Depends(get_orchestration_service_dependency),
) -> OrchestrationQueryResponse:
    result = await run_in_threadpool(
        orchestrator.query,
        request.query,
        allowed_tenants=request.allowed_tenants,
        allowed_applications=request.allowed_applications,
        preferred_tenant_id=x_tenant_id,
        preferred_application_id=request.preferred_application_id,
        max_routes=request.max_routes,
        enable_fallback=request.enable_fallback,
        use_llm_router=request.use_llm_router,
        top_k=request.top_k,
        expand_linked_documents=request.expand_linked_documents,
        min_score=request.min_score,
        facets=request.resolved_facets(),
        filters=request.filters,
    )
    return OrchestrationQueryResponse(
        tenant_id=result.tenant_id,
        vector_db_collection=result.vector_db_collection,
        retrieval_strategy=result.retrieval_strategy,
        application_id=result.application_id,
        query=result.query,
        answer=result.answer,
        grounded=result.grounded,
        routing=_to_decision_resp(result.routing),
        route_executions=[
            RouteExecutionSummaryResponse(
                tenant_id=ex.tenant_id,
                application_id=ex.application_id,
                vector_db_collection=ex.vector_db_collection,
                grounded=ex.grounded,
                top_score=ex.top_score,
                citation_count=ex.citation_count,
                used_as_fallback=ex.used_as_fallback,
                error=ex.error,
            )
            for ex in result.route_executions
        ],
        citations=[
            OrchestratedCitationResponse(
                citation_index=oc.chunk.citation_index,
                document_id=oc.chunk.document_id,
                doc_id=oc.chunk.doc_id,
                source=oc.chunk.source,
                chunk_index=oc.chunk.chunk_index,
                score=oc.chunk.score,
                vss_score=oc.chunk.vss_score,
                semantic_boost=oc.chunk.semantic_boost,
                facet_boost=oc.chunk.facet_boost,
                text=oc.chunk.text,
                is_linked_document=oc.chunk.is_linked_document,
                heading=oc.chunk.heading,
                section=oc.chunk.section,
                subsection=oc.chunk.subsection,
                heading_path=oc.chunk.heading_path,
                page=oc.chunk.page,
                image_uris=oc.chunk.image_uris,
                chunking_strategy=oc.chunk.chunking_strategy,
                chunking_sub_strategy=oc.chunk.chunking_sub_strategy,
                chunk_type=oc.chunk.chunk_type,
                entity_key=oc.chunk.entity_key,
                table_columns=oc.chunk.table_columns,
                row_count=oc.chunk.row_count,
                parent_chunk_id=oc.chunk.parent_chunk_id,
                parent_text=oc.chunk.parent_text,
                contextual_header=oc.chunk.contextual_header,
                layout_type=oc.chunk.layout_type,
                taxonomy=oc.chunk.taxonomy,
                origin_tenant_id=oc.tenant_id,
                origin_application_id=oc.application_id,
                origin_vector_db_collection=oc.vector_db_collection,
            )
            for oc in result.citations
        ],
        linked_documents_included=result.linked_documents_included,
        images=result.images,
    )
