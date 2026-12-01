"""Multi-RAG Orchestrator: routes, executes in parallel, falls back on low score, and merges citations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import logging
import re
from threading import Lock
from typing import Any, Mapping, Sequence

from app.auth.gcp import get_gcp_credentials
from app.core.config import Settings, get_settings
from app.services.ingestion.factory import get_ingestion_service
from app.services.orchestration.models import (
    OrchestratedCitation,
    OrchestratedRagAnswer,
    RagRouteTarget,
    RouteExecutionSummary,
    RoutingDecision,
)
from app.services.orchestration.router import (
    IntentClassifier,
    MultiRagRouter,
    VertexGeminiIntentClassifier,
)
from app.services.rag.prompts import DEFAULT_NO_ANSWER_MESSAGE, build_chunk_image_catalog
from app.services.rag.query_service import (
    ExtractiveAnswerGenerator,
    RagAnswer,
    RagQueryService,
    get_rag_query_service,
)

logger = logging.getLogger("app.orchestration.service")


class MultiRagOrchestrator:
    """Supervisor orchestrator across multiple tenant Vector DBs and applications."""

    def __init__(
        self,
        *,
        rag_service: RagQueryService,
        router: MultiRagRouter,
        fallback_score_threshold: float = 0.42,
    ) -> None:
        self._rag = rag_service
        self._router = router
        self._fallback_threshold = fallback_score_threshold

    @property
    def router(self) -> MultiRagRouter:
        return self._router

    def route_only(
        self,
        question: str,
        *,
        allowed_tenants: Sequence[str] | None = None,
        allowed_applications: Sequence[str] | None = None,
        preferred_tenant_id: str | None = None,
        preferred_application_id: str | None = None,
        max_routes: int = 2,
        use_llm_router: bool = True,
    ) -> RoutingDecision:
        return self._router.route(
            question,
            allowed_tenants=allowed_tenants,
            allowed_applications=allowed_applications,
            preferred_tenant_id=preferred_tenant_id,
            preferred_application_id=preferred_application_id,
            max_routes=max_routes,
            use_llm_router=use_llm_router,
        )

    def _execute_single_route(
        self,
        question: str,
        target: RagRouteTarget,
        *,
        top_k: int | None,
        expand_linked_documents: bool | None,
        min_score: float | None,
        facets: Mapping[str, Any] | None,
        filters: dict[str, Any] | None,
        used_as_fallback: bool = False,
    ) -> tuple[RagAnswer | None, RouteExecutionSummary]:
        try:
            ans = self._rag.query(
                question,
                application_id=target.application_id,
                tenant_id=target.tenant_id,
                top_k=top_k,
                expand_linked_documents=expand_linked_documents,
                min_score=min_score,
                facets=facets,
                filters=filters,
            )
            top_sc = ans.citations[0].score if ans.citations else 0.0
            summary = RouteExecutionSummary(
                tenant_id=target.tenant_id,
                application_id=target.application_id,
                vector_db_collection=ans.vector_db_collection or target.vector_db_collection,
                grounded=ans.grounded,
                top_score=top_sc,
                citation_count=len(ans.citations),
                used_as_fallback=used_as_fallback,
            )
            return ans, summary
        except Exception as exc:
            logger.warning(
                "Orchestrator route %s/%s failed gracefully: %s",
                target.tenant_id,
                target.application_id,
                exc,
            )
            return None, RouteExecutionSummary(
                tenant_id=target.tenant_id,
                application_id=target.application_id,
                vector_db_collection=target.vector_db_collection,
                grounded=False,
                top_score=0.0,
                citation_count=0,
                used_as_fallback=used_as_fallback,
                error=str(exc),
            )

    def query(
        self,
        question: str,
        *,
        allowed_tenants: Sequence[str] | None = None,
        allowed_applications: Sequence[str] | None = None,
        preferred_tenant_id: str | None = None,
        preferred_application_id: str | None = None,
        max_routes: int = 2,
        enable_fallback: bool = True,
        use_llm_router: bool = True,
        top_k: int | None = None,
        expand_linked_documents: bool | None = None,
        min_score: float | None = None,
        facets: Mapping[str, Any] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> OrchestratedRagAnswer:
        """Route ``question`` to the best RAG(s), execute in parallel, fall back if needed, and synthesize."""
        decision = self._router.route(
            question,
            allowed_tenants=allowed_tenants,
            allowed_applications=allowed_applications,
            preferred_tenant_id=preferred_tenant_id,
            preferred_application_id=preferred_application_id,
            max_routes=max_routes,
            use_llm_router=use_llm_router,
        )

        executions: list[RouteExecutionSummary] = []
        successful_answers: list[tuple[RagRouteTarget, RagAnswer]] = []
        tried_keys: set[tuple[str, str]] = set()

        # Execute selected route(s) (in parallel when 2+ routes are selected)
        routes_to_run = decision.selected_routes
        for r in routes_to_run:
            tried_keys.add((r.tenant_id, r.application_id))

        if len(routes_to_run) == 1:
            ans, summ = self._execute_single_route(
                decision.query,
                routes_to_run[0],
                top_k=top_k,
                expand_linked_documents=expand_linked_documents,
                min_score=min_score,
                facets=facets,
                filters=filters,
            )
            executions.append(summ)
            if ans is not None and ans.grounded and ans.citations:
                successful_answers.append((routes_to_run[0], ans))
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(routes_to_run))) as pool:
                futures = [
                    (
                        target,
                        pool.submit(
                            self._execute_single_route,
                            decision.query,
                            target,
                            top_k=top_k,
                            expand_linked_documents=expand_linked_documents,
                            min_score=min_score,
                            facets=facets,
                            filters=filters,
                        ),
                    )
                    for target in routes_to_run
                ]
                for target, fut in futures:
                    ans, summ = fut.result()
                    executions.append(summ)
                    if ans is not None and ans.grounded and ans.citations:
                        successful_answers.append((target, ans))

        best_top_score = max(
            (ans.citations[0].score for _, ans in successful_answers if ans.citations),
            default=0.0,
        )

        # Stage 4: Score-based fallback across remaining candidates if primary route(s) were ungrounded or weak
        if enable_fallback and (not successful_answers or best_top_score < self._fallback_threshold):
            fallback_candidates = [
                c for c in decision.candidate_scores
                if (c.tenant_id, c.application_id) not in tried_keys
            ]
            # Prioritize candidates known to have indexed documents first
            fallback_candidates.sort(
                key=lambda c: (c.indexed_documents > 0, c.confidence),
                reverse=True,
            )
            for fb_target in fallback_candidates[:2]:
                tried_keys.add((fb_target.tenant_id, fb_target.application_id))
                ans, summ = self._execute_single_route(
                    decision.query,
                    fb_target,
                    top_k=top_k,
                    expand_linked_documents=expand_linked_documents,
                    min_score=min_score,
                    facets=facets,
                    filters=filters,
                    used_as_fallback=True,
                )
                executions.append(summ)
                if ans is not None and ans.grounded and ans.citations:
                    successful_answers.append((fb_target, ans))
                    fb_score = ans.citations[0].score
                    if fb_score >= self._fallback_threshold:
                        break

        # Case A: No RAG returned grounded context
        if not successful_answers:
            primary = decision.primary_route
            return OrchestratedRagAnswer(
                tenant_id=primary.tenant_id,
                application_id=primary.application_id,
                vector_db_collection=primary.vector_db_collection,
                retrieval_strategy="orchestrated_multi_rag_no_match",
                query=decision.query,
                answer=DEFAULT_NO_ANSWER_MESSAGE,
                grounded=False,
                routing=decision,
                route_executions=executions,
                citations=[],
                linked_documents_included=[],
                images=[],
            )

        # Sort winning answers by their top chunk hybrid score descending
        successful_answers.sort(
            key=lambda pair: pair[1].citations[0].score if pair[1].citations else 0.0,
            reverse=True,
        )

        # Case B: Fast-path when a single RAG answered (zero extra LLM synthesis overhead!)
        if len(successful_answers) == 1:
            win_target, win_ans = successful_answers[0]
            orch_citations = [
                OrchestratedCitation(
                    tenant_id=win_ans.tenant_id,
                    application_id=win_ans.application_id,
                    vector_db_collection=win_ans.vector_db_collection,
                    chunk=c,
                )
                for c in win_ans.citations
            ]
            return OrchestratedRagAnswer(
                tenant_id=win_ans.tenant_id,
                application_id=win_ans.application_id,
                vector_db_collection=win_ans.vector_db_collection,
                retrieval_strategy=f"orchestrated_single_rag ({decision.strategy_used})",
                query=decision.query,
                answer=win_ans.answer,
                grounded=True,
                routing=decision,
                route_executions=executions,
                citations=orch_citations,
                linked_documents_included=win_ans.linked_documents_included,
                images=win_ans.images,
            )

        # Case C: 2+ RAGs returned grounded answers -> merge, re-rank, re-number citations, and synthesize!
        effective_limit = top_k or 6
        raw_merged: list[OrchestratedCitation] = []
        linked_docs: list[str] = []
        seen_doc_chunks: set[tuple[str, int]] = set()

        for target, ans in successful_answers:
            for ldoc in ans.linked_documents_included:
                if ldoc not in linked_docs:
                    linked_docs.append(ldoc)
            for c in ans.citations:
                dedup_key = (c.doc_id, c.chunk_index)
                if dedup_key in seen_doc_chunks:
                    continue
                seen_doc_chunks.add(dedup_key)
                raw_merged.append(
                    OrchestratedCitation(
                        tenant_id=ans.tenant_id,
                        application_id=ans.application_id,
                        vector_db_collection=ans.vector_db_collection or target.vector_db_collection,
                        chunk=c,
                    )
                )

        raw_merged.sort(key=lambda oc: oc.chunk.score, reverse=True)
        selected_merged = raw_merged[:effective_limit]

        renumbered_citations: list[OrchestratedCitation] = []
        renumbered_chunks = []
        for idx, oc in enumerate(selected_merged, start=1):
            new_chunk = replace(
                oc.chunk,
                citation_index=idx,
                section=(
                    f"[{oc.tenant_id}/{oc.application_id}] {oc.chunk.section}"
                    if oc.chunk.section
                    else f"[{oc.tenant_id}/{oc.application_id}]"
                ),
            )
            renumbered_chunks.append(new_chunk)
            renumbered_citations.append(
                OrchestratedCitation(
                    tenant_id=oc.tenant_id,
                    application_id=oc.application_id,
                    vector_db_collection=oc.vector_db_collection,
                    chunk=new_chunk,
                )
            )

        lead_tenant = renumbered_citations[0].tenant_id
        lead_app = renumbered_citations[0].application_id
        collections_used = list(dict.fromkeys(oc.vector_db_collection for oc in renumbered_citations))

        try:
            merged_answer = self._rag._generator.generate(
                decision.query,
                renumbered_chunks,
                tenant_id=lead_tenant,
            )  # type: ignore[call-arg]
        except TypeError:
            merged_answer = self._rag._generator.generate(decision.query, renumbered_chunks)

        if merged_answer.strip() == DEFAULT_NO_ANSWER_MESSAGE:
            merged_answer = ExtractiveAnswerGenerator().generate(decision.query, renumbered_chunks)

        # Synchronize /rag-image/<N> across merged citations
        prompt_uris, prompt_lookup = build_chunk_image_catalog(renumbered_chunks[:3])
        if prompt_uris:
            def _repl_fig(m: re.Match[str]) -> str:
                fname = m.group(1).strip()
                num = prompt_lookup.get(fname.lower())
                return f"![Figure {num}: {fname}](/rag-image/{num})" if num is not None else ""

            merged_answer = re.sub(r"\[Figure:\s*([^\]]+)\]", _repl_fig, merged_answer)

        cited_nums = {int(m) for m in re.findall(r"\[(\d+)\]", merged_answer) if m.isdigit()}
        ref_old_nums = [int(m) for m in re.findall(r"/rag-image/(\d+)", merged_answer) if m.isdigit()]
        merged_images: list[str] = []
        for old_n in ref_old_nums:
            if 1 <= old_n <= len(prompt_uris):
                u = prompt_uris[old_n - 1]
                if u not in merged_images:
                    merged_images.append(u)
        for ch in renumbered_chunks:
            if ch.citation_index == 1 or ch.is_linked_document or ch.citation_index in cited_nums:
                for u in ch.image_uris:
                    if u not in merged_images:
                        merged_images.append(u)
        if ref_old_nums and prompt_uris and merged_images:
            uri_to_new = {u: i + 1 for i, u in enumerate(merged_images)}
            merged_answer = re.sub(
                r"/rag-image/(\d+)",
                lambda m: (
                    f"/rag-image/{uri_to_new[prompt_uris[int(m.group(1)) - 1]]}"
                    if 1 <= int(m.group(1)) <= len(prompt_uris)
                    and prompt_uris[int(m.group(1)) - 1] in uri_to_new
                    else m.group(0)
                ),
                merged_answer,
            )

        return OrchestratedRagAnswer(
            tenant_id=lead_tenant,
            application_id=lead_app,
            vector_db_collection=", ".join(collections_used),
            retrieval_strategy=f"orchestrated_multi_rag_fusion ({decision.strategy_used})",
            query=decision.query,
            answer=merged_answer,
            grounded=True,
            routing=decision,
            route_executions=executions,
            citations=renumbered_citations,
            linked_documents_included=linked_docs,
            images=merged_images,
        )


def build_intent_classifier(settings: Settings) -> IntentClassifier | None:
    provider = settings.llm_provider.strip().lower()
    if settings.vertex_ai_enabled and provider in {"vertex", "vertex_ai", "gcp", "gemini"}:
        return VertexGeminiIntentClassifier(
            project_id=settings.gcp_project_id,
            region=settings.gcp_region,
            model=settings.llm_model,
            credentials_getter=get_gcp_credentials,
        )
    return None


def create_orchestration_service(settings: Settings | None = None) -> MultiRagOrchestrator:
    resolved = settings or get_settings()
    ingestion = get_ingestion_service()
    rag = get_rag_query_service()
    router = MultiRagRouter(
        ingestion_service=ingestion,
        llm_classifier=build_intent_classifier(resolved),
    )
    return MultiRagOrchestrator(rag_service=rag, router=router)


_orchestrator_lock = Lock()
_orchestrator_service: MultiRagOrchestrator | None = None


def get_orchestration_service() -> MultiRagOrchestrator:
    global _orchestrator_service
    with _orchestrator_lock:
        if _orchestrator_service is None:
            _orchestrator_service = create_orchestration_service()
        return _orchestrator_service
