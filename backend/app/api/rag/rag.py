"""Phase 2 RAG Query API router: ``POST /rag/query`` and ``POST /rag/query/stream``."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.core.security import rate_limit, require_api_key
from app.core.tenancy import get_tenant_id
from app.dependencies import get_rag_query_service_dependency
from app.models.request.rag_query import (
    RagCitationResponse,
    RagQueryRequest,
    RagQueryResponse,
)
from app.services.rag.query_service import RagQueryService

router = APIRouter(
    prefix="/rag",
    tags=["RAG Query"],
    dependencies=[Depends(require_api_key), Depends(rate_limit)],
)


@router.post("/query", response_model=RagQueryResponse, summary="Query enterprise RAG with citations")
async def query_rag(
    request: RagQueryRequest,
    tenant_id: str = Depends(get_tenant_id),
    rag_service: RagQueryService = Depends(get_rag_query_service_dependency),
) -> RagQueryResponse:
    """Retrieve tenant & application-scoped chunks, filter by taxonomy facets, expand linked docs, and cite."""
    result = await run_in_threadpool(
        rag_service.query,
        request.query,
        application_id=request.application_id,
        tenant_id=tenant_id,
        top_k=request.top_k,
        expand_linked_documents=request.expand_linked_documents,
        min_score=request.min_score,
        facets=request.resolved_facets(),
        filters=request.filters,
    )
    return RagQueryResponse(
        tenant_id=result.tenant_id,
        vector_db_collection=result.vector_db_collection,
        retrieval_strategy=result.retrieval_strategy,
        application_id=result.application_id,
        query=result.query,
        answer=result.answer,
        grounded=result.grounded,
        citations=[
            RagCitationResponse(
                citation_index=c.citation_index,
                document_id=c.document_id,
                doc_id=c.doc_id,
                source=c.source,
                chunk_index=c.chunk_index,
                score=c.score,
                vss_score=c.vss_score,
                semantic_boost=c.semantic_boost,
                facet_boost=c.facet_boost,
                text=c.text,
                is_linked_document=c.is_linked_document,
                heading=c.heading,
                section=c.section,
                subsection=c.subsection,
                heading_path=c.heading_path,
                page=c.page,
                image_uris=c.image_uris,
                chunking_strategy=c.chunking_strategy,
                chunking_sub_strategy=c.chunking_sub_strategy,
                chunk_type=c.chunk_type,
                entity_key=c.entity_key,
                table_columns=c.table_columns,
                row_count=c.row_count,
                parent_chunk_id=c.parent_chunk_id,
                parent_text=c.parent_text,
                contextual_header=c.contextual_header,
                layout_type=c.layout_type,
                taxonomy=c.taxonomy,
            )
            for c in result.citations
        ],
        linked_documents_included=result.linked_documents_included,
        images=result.images,
    )


@router.post("/query/stream", summary="Stream RAG citations and answer tokens via SSE")
async def stream_query_rag(
    request: RagQueryRequest,
    tenant_id: str = Depends(get_tenant_id),
    rag_service: RagQueryService = Depends(get_rag_query_service_dependency),
) -> StreamingResponse:
    """Stream citations and answer tokens as Server-Sent Events (`text/event-stream`)."""
    events = await run_in_threadpool(
        lambda: list(
            rag_service.stream_query(
                request.query,
                application_id=request.application_id,
                tenant_id=tenant_id,
                top_k=request.top_k,
                expand_linked_documents=request.expand_linked_documents,
                min_score=request.min_score,
                facets=request.resolved_facets(),
                filters=request.filters,
            )
        )
    )

    def _event_generator():
        for item in events:
            yield f"event: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"

    return StreamingResponse(_event_generator(), media_type="text/event-stream")
