"""Enterprise Multi-Tenant RAG Query Service.

Supports:
- Multi-tenant (``tenant_id``) and multi-application (``application_id``) isolation
- Per-application taxonomy facet filtering (``language``, ``brand``, ``series``, ``model``,
  ``technical_skills``, and custom facets from ``application_taxonomy_config.json``)
- Wildcard (``"*"``) document inclusion and Two-Stage Soft Fallback with facet match boosting
- Automatic Admin-Portal linked-document expansion
- Preserved original image URIs (``image_uris``) and section heading breadcrumbs on citations
- Grounded answer generation via Vertex AI Gemini REST or deterministic Extractive generator
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterator, Mapping, Protocol, Sequence

import httpx
from sdk.errors import BadRequestError, ServiceUnavailableError

from app.auth.gcp import get_gcp_credentials
from app.core.config import Settings, get_settings
from app.core.tenancy import DEFAULT_TENANT_ID, validate_tenant_id
from app.services.ingestion.app_config import (
    ApplicationConfig,
    build_facet_filters,
    normalize_value,
)
from app.services.ingestion.factory import get_ingestion_service
from app.services.ingestion.registry import DEFAULT_APPLICATION_ID, validate_application_id
from app.services.ingestion.service import IngestionService
from app.services.ingestion.vector_store import VectorPoint

logger = logging.getLogger("app.rag.query")

NO_ANSWER_MESSAGE = (
    "I could not find relevant information in the indexed documents for this application "
    "to answer your question."
)

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"(reveal|print|show|dump)\s+(your\s+)?(system\s+prompt|hidden\s+instructions)", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+in\s+developer\s+mode", re.IGNORECASE),
)


class PromptInjectionError(BadRequestError):
    public_message = "Query rejected by prompt-safety guard"


class GenerationError(ServiceUnavailableError):
    public_message = "Answer generation service is temporarily unavailable"


def check_prompt_injection(query: str) -> str:
    """Reject obvious prompt-injection attempts before embedding or LLM invocation."""
    cleaned = query.strip()
    if not cleaned:
        raise BadRequestError("Empty query", public_message="Query must not be empty")
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            logger.warning("Blocked prompt injection attempt: %s", cleaned[:120])
            raise PromptInjectionError("Blocked prompt injection pattern")
    return cleaned


@dataclass(frozen=True)
class RetrievedChunk:
    citation_index: int
    document_id: str
    doc_id: str
    source: str
    chunk_index: int
    score: float
    text: str
    is_linked_document: bool = False
    section: str = ""
    heading_path: list[str] = field(default_factory=list)
    page: int | None = None
    image_uris: list[str] = field(default_factory=list)
    chunking_strategy: str = ""
    taxonomy: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RagAnswer:
    tenant_id: str
    application_id: str
    query: str
    answer: str
    grounded: bool
    citations: list[RetrievedChunk]
    linked_documents_included: list[str]
    images: list[str] = field(default_factory=list)


class AnswerGenerator(Protocol):
    def generate(self, query: str, chunks: Sequence[RetrievedChunk]) -> str: ...


class ExtractiveAnswerGenerator:
    """Deterministic grounded answer synthesizer for local dev and unit tests."""

    def generate(self, query: str, chunks: Sequence[RetrievedChunk]) -> str:
        if not chunks:
            return NO_ANSWER_MESSAGE
        parts: list[str] = []
        for c in chunks[:3]:
            snippet = c.text.strip().replace("\n", " ")
            if len(snippet) > 220:
                snippet = snippet[:217].rstrip() + "..."
            prefix = f"({c.section}) " if c.section else ""
            parts.append(f"{prefix}{snippet} [{c.citation_index}]")
        return " ".join(parts)


class VertexGeminiAnswerGenerator:
    """Grounded answer generator using Vertex AI Gemini REST ``:generateContent``."""

    def __init__(
        self,
        *,
        project_id: str,
        region: str,
        model: str = "gemini-2.0-flash",
        credentials_getter=None,  # noqa: ANN001
        timeout_seconds: float = 45.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._url = (
            f"https://{region}-aiplatform.googleapis.com/v1/projects/{project_id}"
            f"/locations/{region}/publishers/google/models/{model}:generateContent"
        )
        self._credentials_getter = credentials_getter
        self._timeout = timeout_seconds
        self._client = http_client

    def _token(self) -> str:
        if self._credentials_getter is None:
            raise GenerationError("No GCP credentials configured for Vertex Gemini")
        from google.auth.transport.requests import Request  # lazy import

        creds = self._credentials_getter()
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    def generate(self, query: str, chunks: Sequence[RetrievedChunk]) -> str:
        if not chunks:
            return NO_ANSWER_MESSAGE
        context_blocks = "\n\n".join(
            f"[{c.citation_index}] (source: {c.source}, section: {c.section or '-'}, "
            f"document_id: {c.document_id})\n{c.text}"
            for c in chunks
        )
        prompt = (
            "You are an enterprise RAG assistant. Answer the user's question using ONLY the "
            "numbered context passages below. Cite every factual claim with its bracketed number "
            "(e.g. [1], [2]). If the context does not contain the answer, reply with: "
            f"{NO_ANSWER_MESSAGE!r}\n\n"
            f"Context:\n{context_blocks}\n\n"
            f"Question: {query}\nAnswer:"
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1024},
        }
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            client = self._client or httpx.Client(timeout=self._timeout)
            try:
                resp = client.post(self._url, json=body, headers=headers)
            finally:
                if self._client is None:
                    client.close()
        except httpx.HTTPError as exc:
            logger.error("Vertex Gemini generation failed: %s", exc)
            raise GenerationError(f"Vertex Gemini request failed: {exc}") from exc
        if resp.status_code != 200:
            logger.error("Vertex Gemini HTTP %s: %s", resp.status_code, resp.text[:300])
            raise GenerationError(f"Vertex Gemini failed with HTTP {resp.status_code}")
        parts = (
            (resp.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        )
        text = "\n".join(p.get("text", "") for p in parts).strip()
        return text or NO_ANSWER_MESSAGE


def _lexical_overlap_boost(query: str, text: str, section: str = "") -> float:
    q_terms = {t for t in re.findall(r"\w+", query.lower()) if len(t) > 2}
    if not q_terms:
        return 0.0
    combined = f"{section} {text}".lower()
    doc_terms = set(re.findall(r"\w+", combined))
    return 0.15 * (len(q_terms & doc_terms) / len(q_terms))


def _facet_boost(
    config: ApplicationConfig,
    requested_facets: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
) -> float:
    if not requested_facets:
        return 0.0
    boost = 0.0
    for key, raw in requested_facets.items():
        spec = config.facet(key)
        if spec is None or raw in (None, "", []):
            continue
        actual = payload.get(key)
        if spec.is_list:
            req_vals = {
                normalize_value(spec, v)
                for v in (raw if isinstance(raw, (list, tuple, set)) else [raw])
                if str(v).strip()
            }
            act_vals = {str(x) for x in (actual or [])}
            if req_vals & act_vals:
                boost += config.facet_match_boost
        else:
            req_val = normalize_value(spec, raw)
            if str(actual) == req_val:
                boost += config.facet_match_boost
    return boost


class RagQueryService:
    """Orchestrates tenant/application-scoped retrieval, facet filtering, linked-doc expansion, and generation."""

    def __init__(
        self,
        *,
        ingestion_service: IngestionService,
        generator: AnswerGenerator | None = None,
    ) -> None:
        self._ingestion = ingestion_service
        self._generator: AnswerGenerator = generator or ExtractiveAnswerGenerator()

    def query(
        self,
        question: str,
        *,
        application_id: str = DEFAULT_APPLICATION_ID,
        tenant_id: str = DEFAULT_TENANT_ID,
        top_k: int | None = None,
        expand_linked_documents: bool | None = None,
        min_score: float | None = None,
        facets: Mapping[str, Any] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> RagAnswer:
        clean_query = check_prompt_injection(question)
        clean_app = validate_application_id(application_id)
        clean_tenant = validate_tenant_id(tenant_id)
        app_cfg = self._ingestion.app_configs.get(clean_app, tenant_id=clean_tenant)

        effective_top_k = top_k if top_k is not None else app_cfg.top_k
        effective_min_score = min_score if min_score is not None else app_cfg.min_score
        effective_expand = (
            expand_linked_documents
            if expand_linked_documents is not None
            else app_cfg.expand_linked_documents
        )

        facet_filters = build_facet_filters(app_cfg, facets)
        merged_filters: dict[str, Any] = {**(filters or {}), **facet_filters}

        q_vec = self._ingestion._embedder.embed_query(clean_query)
        raw_hits = self._ingestion._store.search(
            q_vec,
            limit=max(effective_top_k * 2, 6),
            tenant_id=clean_tenant,
            application_id=clean_app,
            filters=merged_filters if merged_filters else None,
        )

        # Stage 2 Soft Fallback: if strict facet pre-filtering returned zero hits,
        # widen search to (tenant_id, application_id) and rely on facet_match_boost
        if (
            not raw_hits
            and facet_filters
            and app_cfg.two_stage_soft_fallback
        ):
            seen_hit_ids = {pt.id for _, pt in raw_hits}
            fallback_hits = self._ingestion._store.search(
                q_vec,
                limit=max(effective_top_k * 2, 6),
                tenant_id=clean_tenant,
                application_id=clean_app,
                filters=filters,
            )
            for sc, pt in fallback_hits:
                if pt.id not in seen_hit_ids:
                    raw_hits.append((sc, pt))
                    seen_hit_ids.add(pt.id)

        reranked: list[tuple[float, VectorPoint, bool]] = []
        seen_point_ids: set[str] = set()
        primary_doc_ids: set[str] = set()
        linked_target_ids: set[str] = set()

        for vec_score, pt in raw_hits:
            text_val = str(pt.payload.get("text", ""))
            sec_val = str(pt.payload.get("section", ""))
            hybrid_score = (
                vec_score
                + _lexical_overlap_boost(clean_query, text_val, sec_val)
                + _facet_boost(app_cfg, facets, pt.payload)
            )
            if hybrid_score < effective_min_score:
                continue
            reranked.append((hybrid_score, pt, False))
            seen_point_ids.add(pt.id)
            doc_id = str(pt.payload.get("document_id", ""))
            if doc_id:
                primary_doc_ids.add(doc_id)
                for linked_id in pt.payload.get("linked_document_ids") or []:
                    linked_target_ids.add(str(linked_id))
                for linked_id in self._ingestion.registry.linked_ids(doc_id):
                    linked_target_ids.add(str(linked_id))

        reranked.sort(key=lambda item: item[0], reverse=True)
        selected = reranked[:effective_top_k]

        expanded_doc_ids: list[str] = []
        if effective_expand and selected:
            missing_linked = sorted(linked_target_ids - primary_doc_ids)
            if missing_linked:
                linked_points = self._ingestion._store.get_by_document_ids(
                    missing_linked,
                    tenant_id=clean_tenant,
                    application_id=clean_app,
                    limit_per_doc=2,
                )
                for pt in linked_points:
                    if pt.id in seen_point_ids:
                        continue
                    seen_point_ids.add(pt.id)
                    ldid = str(pt.payload.get("document_id", ""))
                    if ldid and ldid not in expanded_doc_ids:
                        expanded_doc_ids.append(ldid)
                    selected.append((0.5, pt, True))

        if not selected:
            return RagAnswer(
                tenant_id=clean_tenant,
                application_id=clean_app,
                query=clean_query,
                answer=NO_ANSWER_MESSAGE,
                grounded=False,
                citations=[],
                linked_documents_included=[],
                images=[],
            )

        facet_keys = {f.key for f in app_cfg.facets}
        citations: list[RetrievedChunk] = []
        all_images: list[str] = []
        for idx, (score, pt, is_linked) in enumerate(selected, start=1):
            payload = pt.payload
            img_uris = [str(u) for u in (payload.get("image_uris") or [])]
            for u in img_uris:
                if u not in all_images:
                    all_images.append(u)
            chunk_tax = {k: payload[k] for k in facet_keys if k in payload}
            citations.append(
                RetrievedChunk(
                    citation_index=idx,
                    document_id=str(payload.get("document_id", "")),
                    doc_id=str(payload.get("doc_id", "")),
                    source=str(payload.get("source", "")),
                    chunk_index=int(payload.get("chunk_index", 0)),
                    score=round(float(score), 4),
                    text=str(payload.get("text", "")),
                    is_linked_document=is_linked,
                    section=str(payload.get("section", "")),
                    heading_path=[str(x) for x in (payload.get("heading_path") or [])],
                    page=payload.get("page"),
                    image_uris=img_uris,
                    chunking_strategy=str(payload.get("chunking_strategy", "")),
                    taxonomy=chunk_tax,
                    metadata={
                        k: v
                        for k, v in payload.items()
                        if k not in {"text", "doc_id", "document_id"}
                    },
                )
            )

        answer_text = self._generator.generate(clean_query, citations)
        grounded = answer_text.strip() != NO_ANSWER_MESSAGE
        return RagAnswer(
            tenant_id=clean_tenant,
            application_id=clean_app,
            query=clean_query,
            answer=answer_text,
            grounded=grounded,
            citations=citations,
            linked_documents_included=expanded_doc_ids,
            images=all_images,
        )

    def stream_query(
        self,
        question: str,
        *,
        application_id: str = DEFAULT_APPLICATION_ID,
        tenant_id: str = DEFAULT_TENANT_ID,
        top_k: int | None = None,
        expand_linked_documents: bool | None = None,
        min_score: float | None = None,
        facets: Mapping[str, Any] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield SSE event dicts (`citation`, `token`, `done`) for streaming responses."""
        result = self.query(
            question,
            application_id=application_id,
            tenant_id=tenant_id,
            top_k=top_k,
            expand_linked_documents=expand_linked_documents,
            min_score=min_score,
            facets=facets,
            filters=filters,
        )
        for c in result.citations:
            yield {
                "event": "citation",
                "data": {
                    "citation_index": c.citation_index,
                    "document_id": c.document_id,
                    "source": c.source,
                    "section": c.section,
                    "score": c.score,
                    "is_linked_document": c.is_linked_document,
                    "image_uris": c.image_uris,
                    "taxonomy": c.taxonomy,
                },
            }
        words = result.answer.split(" ")
        for i, word in enumerate(words):
            token = word if i == len(words) - 1 else f"{word} "
            yield {"event": "token", "data": {"token": token}}
        yield {
            "event": "done",
            "data": {
                "tenant_id": result.tenant_id,
                "application_id": result.application_id,
                "grounded": result.grounded,
                "linked_documents_included": result.linked_documents_included,
                "images": result.images,
            },
        }


def create_rag_query_service(settings: Settings | None = None) -> RagQueryService:
    resolved = settings or get_settings()
    ingestion = get_ingestion_service()
    generator: AnswerGenerator
    if (
        resolved.llm_provider.strip().lower() in {"vertex", "vertex_ai", "gcp"}
        and resolved.embedding_provider.strip().lower() in {"vertex", "vertex_ai", "gcp"}
    ):
        generator = VertexGeminiAnswerGenerator(
            project_id=resolved.gcp_project_id,
            region=resolved.gcp_region,
            credentials_getter=get_gcp_credentials,
        )
    else:
        generator = ExtractiveAnswerGenerator()
    return RagQueryService(ingestion_service=ingestion, generator=generator)


@lru_cache(maxsize=1)
def get_rag_query_service() -> RagQueryService:
    return create_rag_query_service()
