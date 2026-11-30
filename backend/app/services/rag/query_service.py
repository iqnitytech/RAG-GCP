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
from app.services.rag.prompts import (
    DEFAULT_NO_ANSWER_MESSAGE,
    build_chunk_image_catalog,
    get_rag_prompt_template,
)

logger = logging.getLogger("app.rag.query")

NO_ANSWER_MESSAGE = DEFAULT_NO_ANSWER_MESSAGE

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
    vss_score: float = 0.0
    semantic_boost: float = 0.0
    facet_boost: float = 0.0
    heading: str = ""
    section: str = ""
    subsection: str = ""
    heading_path: list[str] = field(default_factory=list)
    page: int | None = None
    image_uris: list[str] = field(default_factory=list)
    chunking_strategy: str = ""
    chunking_sub_strategy: str = ""
    chunk_type: str = ""
    entity_key: str = ""
    table_columns: list[str] = field(default_factory=list)
    row_count: int = 0
    parent_chunk_id: str = ""
    parent_text: str = ""
    contextual_header: str = ""
    layout_type: str = ""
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
    vector_db_collection: str = ""
    retrieval_strategy: str = "hybrid_vss_cosine_semantic_rerank"


class AnswerGenerator(Protocol):
    def generate(self, query: str, chunks: Sequence[RetrievedChunk]) -> str: ...


class ExtractiveAnswerGenerator:
    """Deterministic grounded answer synthesizer for local dev and unit tests."""

    def generate(self, query: str, chunks: Sequence[RetrievedChunk]) -> str:
        if not chunks:
            return NO_ANSWER_MESSAGE
        parts: list[str] = []
        for c in chunks[:3]:
            clean_txt = re.sub(r"\[Figure:\s*[^\]]+\]", "", c.text).strip()
            snippet = clean_txt.replace("\n", " ")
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
        model: str = "gemini-3.5-flash-lite",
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
        self._client = http_client or httpx.Client(timeout=timeout_seconds)

    def _token(self) -> str:
        if self._credentials_getter is None:
            raise GenerationError("No GCP credentials configured for Vertex Gemini")
        from google.auth.transport.requests import Request  # lazy import

        creds = self._credentials_getter()
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    def generate(
        self,
        query: str,
        chunks: Sequence[RetrievedChunk],
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> str:
        if not chunks:
            return NO_ANSWER_MESSAGE
        template = get_rag_prompt_template(tenant_id)
        # Send top 3 chunks to Gemini so generation stays fast (< 3s) and accurate
        prompt = template.format_prompt(
            query=query,
            chunks=chunks[:3],
            no_answer_message=NO_ANSWER_MESSAGE,
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": template.temperature,
                "maxOutputTokens": template.max_output_tokens,
            },
        }
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            resp = self._client.post(self._url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Vertex Gemini HTTP error (%s); falling back to extractive answer", exc)
            return NO_ANSWER_MESSAGE
        if resp.status_code == 429:
            logger.warning("Vertex Gemini HTTP 429 quota exceeded; falling back to extractive answer")
            return NO_ANSWER_MESSAGE
        if resp.status_code != 200:
            logger.error("Vertex Gemini HTTP %s: %s", resp.status_code, resp.text[:300])
            raise GenerationError(f"Vertex Gemini failed with HTTP {resp.status_code}")
        parts = (
            (resp.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        )
        text = "\n".join(p.get("text", "") for p in parts).strip()
        return text or NO_ANSWER_MESSAGE


_CONVERSATIONAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "describe",
    "detail", "details", "discuss", "do", "does", "explain", "for", "from", "give",
    "help", "how", "i", "in", "info", "information", "is", "it", "list", "me",
    "mean", "means", "more", "need", "of", "on", "or", "overview", "please",
    "provide", "question", "regard", "regarding", "section", "show", "summarize",
    "summary", "tell", "that", "the", "this", "to", "topic", "understand", "use",
    "used", "using", "want", "what", "when", "where", "which", "who", "why",
    "with", "work", "works", "would", "you", "about",
})

_LEADING_BOILERPLATE_RE = re.compile(
    r"^(?:(?:please|can\s+you|could\s+you|would\s+you|i\s+want\s+to\s+know|i\s+need(?:\s+to\s+know)?|"
    r"explain|describe|tell\s+me|show\s+me|give\s+me|provide|summarize|list|what\s+is|what\s+are|"
    r"how\s+to|how\s+do\s+i|how\s+does|where\s+is|where\s+are|details?\s+on|details?\s+about|"
    r"information\s+on|information\s+about|overview\s+of|guide\s+for|steps?\s+for|steps?\s+to|"
    r"procedure\s+for|about|on|for|regarding|the|a|an)\s+)+",
    re.IGNORECASE,
)

_TRAILING_BOILERPLATE_RE = re.compile(
    r"(?:\s+(?:in\s+detail|in\s+details|with\s+steps|with\s+images|with\s+examples|procedure|"
    r"process|steps|feature|function|functionality|work|works|working|please|thanks|thank\s+you|\?+))+$",
    re.IGNORECASE,
)


def extract_core_topic(query: str) -> str:
    """Strip conversational prefixes and suffixes from a user question to recover the core topic/section name.

    For example:
      - ``'explain about rate control'`` -> ``'rate control'``
      - ``'Can you please tell me how to perform Autopilot System Calibration in detail?'`` -> ``'Autopilot System Calibration'``
    """
    cleaned = re.sub(r"\s+", " ", query.strip()).strip(" ?!.")
    core = _LEADING_BOILERPLATE_RE.sub("", cleaned).strip()
    core = _TRAILING_BOILERPLATE_RE.sub("", core).strip(" ?!.")
    if len(core) >= 3:
        return core
    tokens = [
        t for t in re.findall(r"[\w\-/]+", cleaned)
        if t.lower() not in _CONVERSATIONAL_STOPWORDS
    ]
    return " ".join(tokens) if tokens else cleaned


def _is_toc_chunk(text: str, section: str = "") -> bool:
    """Detect Table-of-Contents (TOC), Glossary, or chapter cover-page list chunks so actual procedure pages outrank them."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    first_lower = lines[0].lower()
    if first_lower in {"contents", "table of contents", "glossary", "index"}:
        return True
    trailing_page_num_lines = sum(
        1 for ln in lines if re.search(r"[A-Za-z]\s+\d{1,4}\s*$", ln)
    )
    if len(lines) >= 4 and trailing_page_num_lines / len(lines) >= 0.6:
        return True
    # Chapter cover page that starts with a list of 6+ short title lines (<= 45 chars, no periods)
    short_title_lines = sum(
        1 for ln in lines[:12]
        if 3 <= len(ln) <= 45 and not ln.endswith((".", ":", ";")) and not ln.startswith(("l ", "• ", "- "))
    )
    if len(lines) >= 8 and short_title_lines >= 7:
        return True
    return False


def _lexical_overlap_boost(query: str, text: str, section: str = "") -> float:
    core_topic = extract_core_topic(query)
    q_terms = {
        t for t in re.findall(r"\w+", core_topic.lower())
        if len(t) > 2 and t not in _CONVERSATIONAL_STOPWORDS
    }
    if not q_terms:
        q_terms = {t for t in re.findall(r"\w+", query.lower()) if len(t) > 2}
    if not q_terms:
        return 0.0
    combined = f"{section} {text}".lower()
    doc_terms = set(re.findall(r"\w+", combined))
    boost = 0.18 * (len(q_terms & doc_terms) / len(q_terms))
    # Exact phrase or standalone section-heading line match inside the chunk (using core_topic)
    q_clean = re.sub(r"\s+", " ", core_topic.strip().lower())
    sec_clean = re.sub(r"\s+", " ", section.strip().lower())
    if len(q_clean) >= 4:
        has_heading_line = False
        has_sub_heading_line = False
        has_bullet_mention = False
        if sec_clean == q_clean or sec_clean.endswith(f"> {q_clean}"):
            has_heading_line = True
        for ln in text.splitlines():
            ln_clean = re.sub(r"\s+", " ", ln.strip().lower()).rstrip(".")
            if ln_clean == q_clean:
                has_heading_line = True
                break
            if re.sub(r"^(?:[-*•l]|\d+[.)])\s+", "", ln_clean) == q_clean:
                has_bullet_mention = True
            elif (
                len(ln_clean) <= len(q_clean) + 25
                and ln_clean.endswith(q_clean)
                and not ln_clean.endswith((":", ";"))
            ):
                has_sub_heading_line = True
        if has_heading_line:
            boost += 0.36
        elif has_sub_heading_line:
            boost += 0.22
        elif q_clean in combined and not has_bullet_mention:
            boost += 0.08
        elif has_bullet_mention:
            boost -= 0.05
    if _is_toc_chunk(text, section):
        boost -= 0.30
    return boost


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

        core_query = extract_core_topic(clean_query)
        q_vec = self._ingestion._embedder.embed_query(core_query)
        raw_hits = self._ingestion._store.search(
            q_vec,
            limit=max(effective_top_k * 5, 25),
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

        reranked: list[tuple[float, float, float, float, VectorPoint, bool]] = []
        for vec_score, pt in raw_hits:
            text_val = str(pt.payload.get("text", ""))
            sec_val = str(pt.payload.get("section", ""))
            sem_boost = _lexical_overlap_boost(clean_query, text_val, sec_val)
            fac_boost = _facet_boost(app_cfg, facets, pt.payload)
            hybrid_score = vec_score + sem_boost + fac_boost
            if hybrid_score < effective_min_score:
                continue
            reranked.append((hybrid_score, float(vec_score), sem_boost, fac_boost, pt, False))

        reranked.sort(key=lambda item: item[0], reverse=True)
        selected = reranked[:effective_top_k]

        # Page-Header Bleed Correction & Sibling Prefetch: if a top-ranked PDF chunk is a top-of-page
        # running header (e.g. "... | PAGE 056/500") whose section heading bled over from the bottom
        # of the previous page (N - 1), resolve it to the matching section chunk on page (N - 1) so
        # the actual diagnostic steps, test points, and figure from page (N - 1) are returned.
        prefetched_siblings: dict[tuple[str, int], list[VectorPoint]] = {}
        if (
            selected
            and hasattr(self._ingestion._store, "get_page_siblings")
        ):
            top_score, top_vss, top_sem, top_fac, top_pt, top_linked = selected[0]
            top_txt = str(top_pt.payload.get("text", "")).strip()
            top_sec = str(top_pt.payload.get("section", "")).strip()
            top_page = top_pt.payload.get("page")
            top_doc_ver = str(top_pt.payload.get("doc_id", ""))
            if (
                isinstance(top_page, int)
                and top_page > 1
                and top_doc_ver
                and top_sec
                and re.search(r"\bPAGE\s+0*" + str(top_page) + r"\s*/\s*\d+\b", top_txt, re.IGNORECASE)
                and top_sec.lower() not in top_txt.lower()
            ):
                try:
                    prev_page = top_page - 1
                    prev_siblings = self._ingestion._store.get_page_siblings(
                        doc_id=top_doc_ver,
                        page=prev_page,
                        tenant_id=clean_tenant,
                        application_id=clean_app,
                        limit=25,
                    )
                    prefetched_siblings[(top_doc_ver, prev_page)] = prev_siblings
                    matching_prev = [
                        sib for sib in prev_siblings
                        if str(sib.payload.get("section", "")).strip() == top_sec
                    ]
                    if matching_prev:
                        best_prev = matching_prev[-1]
                        selected[0] = (top_score, top_vss, top_sem, top_fac, best_prev, top_linked)
                except Exception:
                    pass

        seen_point_ids: set[str] = {pt.id for _, _, _, _, pt, _ in selected}
        primary_doc_ids: set[str] = set()
        linked_target_ids: set[str] = set()
        for _, _, _, _, pt, _ in selected:
            doc_id = str(pt.payload.get("document_id", ""))
            if doc_id:
                primary_doc_ids.add(doc_id)
                for linked_id in pt.payload.get("linked_document_ids") or []:
                    linked_target_ids.add(str(linked_id))
                for linked_id in self._ingestion.registry.linked_ids(doc_id):
                    linked_target_ids.add(str(linked_id))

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
                    selected.append((0.5, 0.5, 0.0, 0.0, pt, True))

        if hasattr(self._ingestion._store, "collection_for_tenant"):
            tenant_vec_collection = self._ingestion._store.collection_for_tenant(clean_tenant)
        else:
            tenant_vec_collection = getattr(
                self._ingestion._store, "collection", f"rag_chunks_{clean_tenant}"
            )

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
                vector_db_collection=tenant_vec_collection,
            )

        facet_keys = {f.key for f in app_cfg.facets}
        citations: list[RetrievedChunk] = []
        all_images: list[str] = []
        page_context_cache: dict[tuple[str, int], str] = {}

        for idx, (score, vss_sc, sem_b, fac_b, pt, is_linked) in enumerate(selected, start=1):
            payload = pt.payload
            img_uris = [str(u) for u in (payload.get("image_uris") or [])]
            for u in img_uris:
                if u not in all_images:
                    all_images.append(u)
            chunk_tax = {k: payload[k] for k in facet_keys if k in payload}
            raw_text = str(payload.get("text", ""))
            raw_parent = str(payload.get("parent_text", ""))
            page_no = payload.get("page")
            doc_ver_id = str(payload.get("doc_id", ""))

            # Page-Sibling Context Reassembly: if the top-ranked structured PDF/doc chunk has no
            # parent_text, reassemble all sibling chunks on the same page (and the immediate next
            # page when a numbered procedure continues across a page break) so the LLM receives the
            # complete step-by-step instructions, tables, test points, and figure schematic.
            if (
                idx == 1
                and not raw_parent
                and isinstance(page_no, int)
                and doc_ver_id
                and hasattr(self._ingestion._store, "get_page_siblings")
            ):
                cache_key = (doc_ver_id, page_no)
                if cache_key not in page_context_cache:
                    try:
                        siblings = prefetched_siblings.get(cache_key)
                        if siblings is None:
                            siblings = self._ingestion._store.get_page_siblings(
                                doc_id=doc_ver_id,
                                page=page_no,
                                tenant_id=clean_tenant,
                                application_id=clean_app,
                                limit=25,
                            )
                        sib_lines: list[str] = []
                        primary_chunk_idx = int(payload.get("chunk_index", 0) or 0)
                        primary_sec = str(payload.get("section", "")).strip()
                        has_subsec = " > " in primary_sec
                        for sib in siblings:
                            s_idx = int(sib.payload.get("chunk_index", 0) or 0)
                            s_sec = str(sib.payload.get("section", "")).strip()
                            s_txt = str(sib.payload.get("text", "")).strip()
                            # When the matched chunk is a specific sub-section (e.g. "7 Fields > Change the Infill Pattern"),
                            # skip earlier chunks above it on the same page (both text and images) and stop if a new
                            # sibling sub-section begins below it on the same page.
                            if has_subsec and s_idx < primary_chunk_idx and s_sec != primary_sec:
                                continue
                            if (
                                has_subsec
                                and s_idx > primary_chunk_idx
                                and " > " in s_sec
                                and s_sec != primary_sec
                            ):
                                break
                            include_sib_imgs = (
                                s_idx >= primary_chunk_idx
                                or s_sec == primary_sec
                                or s_sec.upper().startswith(("FIG", "TABLE", "SECTION"))
                            )
                            if include_sib_imgs:
                                for s_img in sib.payload.get("image_uris") or []:
                                    if str(s_img) not in img_uris:
                                        img_uris.append(str(s_img))
                                    if str(s_img) not in all_images:
                                        all_images.append(str(s_img))
                            if not s_txt:
                                continue
                            if s_sec and s_sec != s_txt:
                                sib_lines.append(f"[{s_sec}]\n{s_txt}")
                            else:
                                sib_lines.append(s_txt)
                        page_combined = "\n".join(sib_lines)
                        # If this page starts a numbered step-by-step procedure (e.g. "1. ...", "2. ...")
                        # or an incomplete bullet/subtab section (e.g. "Under Rate Control, enter details for the following subtabs:")
                        # that continues onto page_no + 1 (and page_no + 2), append the continuation chunks and their images
                        # until a new sibling subsection begins.
                        has_step_1 = bool(
                            re.search(r"(?:^|\n)\s*1[.)]\s+\S", page_combined)
                        )
                        has_step_3_or_more = bool(
                            re.search(r"(?:^|\n)\s*[3-9][.)]\s+\S", page_combined)
                        )
                        tail_lines = [ln.strip() for ln in page_combined.splitlines() if ln.strip()][-5:]
                        ends_mid_list_or_colon = any(
                            ln.endswith(":") or re.match(r"^(?:[-*•l]|\d+[.)])\s+\S", ln)
                            for ln in tail_lines
                        )
                        needs_next_page = (
                            (has_step_1 and not has_step_3_or_more)
                            or ends_mid_list_or_colon
                        ) and len(page_combined) < 2800
                        if needs_next_page:
                            primary_root_sec = primary_sec.split(" > ")[0].strip()
                            stop_continuation = False
                            for offset_p in (1, 2):
                                if stop_continuation or len("\n".join(sib_lines)) >= 3600:
                                    break
                                next_siblings = self._ingestion._store.get_page_siblings(
                                    doc_id=doc_ver_id,
                                    page=page_no + offset_p,
                                    tenant_id=clean_tenant,
                                    application_id=clean_app,
                                    limit=15,
                                )
                                if not next_siblings:
                                    break
                                running_combined_lower = "\n".join(sib_lines).lower()
                                for nsib in next_siblings:
                                    ns_sec = str(nsib.payload.get("section", "")).strip()
                                    ns_txt = str(nsib.payload.get("text", "")).strip()
                                    ns_leaf = ns_sec.split(" > ")[-1].strip().lower() if ns_sec else ""
                                    # Allow child subtabs explicitly listed in the section (e.g. "Settings subtab", "Modules subtab")
                                    is_listed_subtab = bool(
                                        ns_leaf
                                        and (
                                            ns_leaf.endswith("subtab")
                                            or f"l {ns_leaf}" in running_combined_lower
                                            or f"- {ns_leaf}" in running_combined_lower
                                            or f"• {ns_leaf}" in running_combined_lower
                                        )
                                    )
                                    is_continuation_sec = (
                                        not ns_sec
                                        or ns_sec == primary_sec
                                        or ns_sec == primary_root_sec
                                        or is_listed_subtab
                                        or re.match(r"^\d+[.)]\s+", ns_sec) is not None
                                    )
                                    if not is_continuation_sec:
                                        stop_continuation = True
                                        break
                                    for ns_img in nsib.payload.get("image_uris") or []:
                                        if str(ns_img) not in img_uris:
                                            img_uris.append(str(ns_img))
                                        if str(ns_img) not in all_images:
                                            all_images.append(str(ns_img))
                                    if not ns_txt:
                                        continue
                                    if ns_sec and ns_sec != ns_txt:
                                        sib_lines.append(f"[{ns_sec}]\n{ns_txt}")
                                    else:
                                        sib_lines.append(ns_txt)
                                    running_combined_lower = "\n".join(sib_lines).lower()
                        page_context_cache[cache_key] = "\n".join(sib_lines)[:3800]
                    except Exception:
                        page_context_cache[cache_key] = ""
                raw_parent = page_context_cache[cache_key]

            # If the page contains a vector-drawn circuit/hydraulic schematic (e.g. FIG-0068 / FIG-0243)
            # and no raster image URI was stored yet, synthesize and store the SVG schematic on the fly.
            if not img_uris and (raw_parent or raw_text):
                from app.services.ingestion.schematic_svg import ensure_schematic_uri_in_store

                svg_uri = ensure_schematic_uri_in_store(
                    raw_parent or raw_text,
                    asset_store=self._ingestion.asset_store,
                    tenant_id=clean_tenant,
                    application_id=clean_app,
                    document_id=str(payload.get("document_id", "")),
                    page=page_no if isinstance(page_no, int) else None,
                )
                if svg_uri:
                    img_uris.append(svg_uri)
                    if svg_uri not in all_images:
                        all_images.append(svg_uri)

            citations.append(
                RetrievedChunk(
                    citation_index=idx,
                    document_id=str(payload.get("document_id", "")),
                    doc_id=doc_ver_id,
                    source=str(payload.get("source", "")),
                    chunk_index=int(payload.get("chunk_index", 0)),
                    score=round(float(score), 4),
                    vss_score=round(float(vss_sc), 4),
                    semantic_boost=round(float(sem_b), 4),
                    facet_boost=round(float(fac_b), 4),
                    text=raw_text,
                    is_linked_document=is_linked,
                    heading=str(payload.get("heading", "")),
                    section=str(payload.get("section", "")),
                    subsection=str(payload.get("subsection", "")),
                    heading_path=[str(x) for x in (payload.get("heading_path") or [])],
                    page=page_no,
                    image_uris=img_uris,
                    chunking_strategy=str(payload.get("chunking_strategy", "")),
                    chunking_sub_strategy=str(payload.get("chunking_sub_strategy", "")),
                    chunk_type=str(payload.get("chunk_type", "")),
                    entity_key=str(payload.get("entity_key", "")),
                    table_columns=[str(x) for x in (payload.get("table_columns") or [])],
                    row_count=int(payload.get("row_count") or 0),
                    parent_chunk_id=str(payload.get("parent_chunk_id", ""))
                    or (f"page-{page_no}" if (raw_parent and isinstance(page_no, int)) else ""),
                    parent_text=raw_parent,
                    contextual_header=str(payload.get("contextual_header", "")),
                    layout_type=str(payload.get("layout_type", "")),
                    taxonomy=chunk_tax,
                    metadata={
                        k: v
                        for k, v in payload.items()
                        if k not in {"text", "doc_id", "document_id"}
                    },
                )
            )

        try:
            answer_text = self._generator.generate(clean_query, citations, tenant_id=clean_tenant)  # type: ignore[call-arg]
        except TypeError:
            answer_text = self._generator.generate(clean_query, citations)
        # If the LLM returned NO_ANSWER_MESSAGE even though high-confidence matching chunks were retrieved
        # (e.g. when the user pasted a section heading title rather than a full question sentence),
        # fall back to ExtractiveAnswerGenerator so the retrieved context is always presented with citations.
        if answer_text.strip() == NO_ANSWER_MESSAGE and citations:
            best_chunk = citations[0]
            if best_chunk.semantic_boost > 0 or best_chunk.score >= 0.75:
                if best_chunk.parent_text:
                    snippet = best_chunk.parent_text.strip()
                    if len(snippet) > 900:
                        snippet = snippet[:897].rstrip() + "..."
                    answer_text = f"({best_chunk.section}, Page {best_chunk.page or '-'}) {snippet} [1]"
                else:
                    answer_text = ExtractiveAnswerGenerator().generate(clean_query, citations)
        grounded = answer_text.strip() != NO_ANSWER_MESSAGE

        # Synchronize 1-based /rag-image/<N> tags in answer_text with the returned images array
        # so every inline step image and figure link resolves 1-to-1 to response.images[N - 1].
        prompt_uris, prompt_lookup = build_chunk_image_catalog(citations[:3])
        if grounded and prompt_uris:
            def _repl_leftover_fig(m: re.Match[str]) -> str:
                fname = m.group(1).strip()
                num = prompt_lookup.get(fname.lower())
                return f"![Figure {num}: {fname}](/rag-image/{num})" if num is not None else ""

            answer_text = re.sub(r"\[Figure:\s*([^\]]+)\]", _repl_leftover_fig, answer_text)

        cited_indices = {
            int(m) for m in re.findall(r"\[(\d+)\]", answer_text) if m.isdigit()
        }
        referenced_old_nums = [
            int(m) for m in re.findall(r"/rag-image/(\d+)", answer_text) if m.isdigit()
        ]
        scoped_images: list[str] = []
        for old_n in referenced_old_nums:
            if 1 <= old_n <= len(prompt_uris):
                uri = prompt_uris[old_n - 1]
                if uri not in scoped_images:
                    scoped_images.append(uri)
        for cit in citations:
            if cit.citation_index == 1 or cit.is_linked_document or cit.citation_index in cited_indices:
                for u in cit.image_uris:
                    if u not in scoped_images:
                        scoped_images.append(u)
        final_images = scoped_images or all_images
        if referenced_old_nums and prompt_uris and final_images:
            uri_to_new_num = {u: idx + 1 for idx, u in enumerate(final_images)}

            def _renumber_rag_img(m: re.Match[str]) -> str:
                old_n = int(m.group(1))
                if 1 <= old_n <= len(prompt_uris):
                    new_n = uri_to_new_num.get(prompt_uris[old_n - 1])
                    if new_n is not None:
                        return f"/rag-image/{new_n}"
                return m.group(0)

            answer_text = re.sub(r"/rag-image/(\d+)", _renumber_rag_img, answer_text)

        return RagAnswer(
            tenant_id=clean_tenant,
            application_id=clean_app,
            query=clean_query,
            answer=answer_text,
            grounded=grounded,
            citations=citations,
            linked_documents_included=expanded_doc_ids,
            images=final_images,
            vector_db_collection=tenant_vec_collection,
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
    if resolved.llm_provider.strip().lower() in {"vertex", "vertex_ai", "gcp"}:
        generator = VertexGeminiAnswerGenerator(
            project_id=resolved.gcp_project_id,
            region=resolved.gcp_region,
            model=resolved.llm_model,
            credentials_getter=get_gcp_credentials,
        )
    else:
        generator = ExtractiveAnswerGenerator()
    return RagQueryService(ingestion_service=ingestion, generator=generator)


@lru_cache(maxsize=1)
def get_rag_query_service() -> RagQueryService:
    return create_rag_query_service()
