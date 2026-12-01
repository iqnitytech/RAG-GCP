"""4-Stage Multi-RAG Query Router (Entitlement -> Skill/Domain Scorer -> LLM Supervisor -> Corpus Signal).

Determines which tenant Vector DB(s) (``technical``, ``sales``, ``product``, etc.) and
``application_id`` (``CPQ``, ``CustomerExperience``, etc.) should handle a user question.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol, Sequence

import httpx

from app.services.ingestion.service import IngestionService
from app.services.orchestration.models import RagRouteTarget, RoutingDecision
from app.services.rag.query_service import check_prompt_injection, extract_core_topic

logger = logging.getLogger("app.orchestration.router")

# Domain-specific vocabulary & regex patterns augmenting application_taxonomy_config.json skills
_DOMAIN_LEXICONS: dict[str, tuple[str, ...]] = {
    "technical": (
        "spn", "fmi", "dtc", "fault", "error", "diagnostic", "calibrate", "calibration",
        "troubleshoot", "troubleshooting", "hydraulic", "valve", "pump", "piston", "ccls",
        "torque", "bar", "psi", "pressure", "sensor", "solenoid", "ecu", "can-bus", "canbus",
        "pto", "clutch", "harness", "pin", "voltage", "pwm", "firmware", "plc", "install",
        "installation", "wiring", "schematic", "topology", "autopilot", "guidance", "swath",
        "infill", "headland", "implement", "isobus", "deadzone", "rate control", "subtab",
        "field manager", "gnss", "rtx", "procedure", "steps", "repair", "maintenance",
    ),
    "sales": (
        "price", "pricing", "quote", "quoting", "discount", "margin", "tier", "approval",
        "deal", "msa", "contract", "clause", "commercial", "payment", "invoice", "billing",
        "renewal", "negotiation", "rfp", "roi", "competitor", "battlecard", "licensing",
        "commission", "rebate", "msrp", "list price", "net price", "sla credit",
    ),
    "product": (
        "sku", "bom", "bill of materials", "datasheet", "roadmap", "lifecycle", "eol",
        "release notes", "feature matrix", "bundle", "packaging", "certification",
        "compliance", "ul", "ce", "rohs", "iso", "part number", "catalog", "compare",
        "comparison", "dimensions", "weight", "datasheet", "compatibility",
    ),
}

_APP_LEXICONS: dict[str, tuple[str, ...]] = {
    "CPQ": (
        "cpq", "quote", "quoting", "price", "pricing", "discount", "margin", "sku", "bom",
        "bundle", "precision-iq", "gfx-750", "trimble", "autopilot", "infill", "headland",
        "rate control", "field-iq", "nextswath", "onswath", "isobus",
    ),
    "CustomerExperience": (
        "support", "ticket", "sla", "escalation", "onboarding", "customer", "service manual",
        "valtra", "massey", "agco", "spn", "fmi", "tp-", "ccls", "pto", "scr", "x500", "x520",
    ),
}

_TECHNICAL_CODE_RE = re.compile(
    r"\b(?:SPN\s*\d+|FMI\s*\d+|TP-\d+[A-Z]?|FIG-\d+|SECTION\s+\d+|CAL-\d+)\b",
    re.IGNORECASE,
)


class IntentClassifier(Protocol):
    """Optional Stage-3 LLM supervisor for ambiguous or multi-intent queries."""

    def classify(
        self,
        query: str,
        candidates: Sequence[dict[str, Any]],
    ) -> list[tuple[str, str, float, str]]:
        """Return ``[(tenant_id, application_id, confidence, reason), ...]``."""
        ...


class VertexGeminiIntentClassifier:
    """Lightweight Gemini Flash-Lite JSON router for ambiguous natural-language queries."""

    def __init__(
        self,
        *,
        project_id: str,
        region: str,
        model: str = "gemini-3.5-flash-lite",
        credentials_getter=None,  # noqa: ANN001
        timeout_seconds: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._url = (
            f"https://{region}-aiplatform.googleapis.com/v1/projects/{project_id}"
            f"/locations/{region}/publishers/google/models/{model}:generateContent"
        )
        self._credentials_getter = credentials_getter
        self._client = http_client or httpx.Client(timeout=timeout_seconds)

    def _token(self) -> str:
        if self._credentials_getter is None:
            return ""
        from google.auth.transport.requests import Request  # lazy import

        creds = self._credentials_getter()
        if not creds.valid:
            creds.refresh(Request())
        return creds.token or ""

    def classify(
        self,
        query: str,
        candidates: Sequence[dict[str, Any]],
    ) -> list[tuple[str, str, float, str]]:
        token = self._token()
        if not token or not candidates:
            return []
        catalog_lines = [
            f"- tenant_id={c['tenant_id']!r}, application_id={c['application_id']!r}: "
            f"{c['description']} (skills: {', '.join(c['skills'][:10])}; "
            f"indexed_docs={c['indexed_documents']})"
            for c in candidates
        ]
        prompt = (
            "You are an enterprise Multi-RAG query router. Select the 1 (or at most 2 if the "
            "question clearly spans multiple domains) best (tenant_id, application_id) targets "
            "for the user question from the catalog below. Reply ONLY with valid JSON of the form:\n"
            '{"routes": [{"tenant_id": "...", "application_id": "...", "confidence": 0.9, "reason": "..."}]}\n\n'
            "Catalog:\n" + "\n".join(catalog_lines) + f"\n\nQuestion: {query}\nJSON:"
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
        }
        try:
            resp = self._client.post(
                self._url,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code != 200:
                return []
            parts = (
                (resp.json().get("candidates") or [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            raw = "\n".join(p.get("text", "") for p in parts).strip()
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
            parsed = json.loads(cleaned)
            out: list[tuple[str, str, float, str]] = []
            for item in parsed.get("routes") or []:
                tid = str(item.get("tenant_id", "")).strip().lower()
                aid = str(item.get("application_id", "")).strip()
                conf = float(item.get("confidence", 0.75))
                rsn = str(item.get("reason", "LLM intent classification")).strip()
                if tid and aid:
                    out.append((tid, aid, max(0.0, min(1.0, conf)), rsn))
            return out
        except Exception:
            logger.debug("LLM intent router skipped/fell back to deterministic scorer", exc_info=True)
            return []


class MultiRagRouter:
    """Scores and selects the optimal RAG target(s) ``(tenant_id, application_id)`` for any query."""

    def __init__(
        self,
        *,
        ingestion_service: IngestionService,
        llm_classifier: IntentClassifier | None = None,
        ambiguity_threshold: float = 0.52,
    ) -> None:
        self._ingestion = ingestion_service
        self._llm_classifier = llm_classifier
        self._ambiguity_threshold = ambiguity_threshold

    def _discover_candidates(
        self,
        *,
        allowed_tenants: Sequence[str] | None = None,
        allowed_applications: Sequence[str] | None = None,
    ) -> list[tuple[str, str]]:
        tenant_cfgs = self._ingestion.app_configs.list_tenants()
        tenant_ids = [t.tenant_id for t in tenant_cfgs if t.tenant_id != "default"]
        if not tenant_ids:
            tenant_ids = ["technical", "sales", "product"]

        if allowed_tenants:
            allowed_set = {t.strip().lower() for t in allowed_tenants if t.strip()}
            tenant_ids = [t for t in tenant_ids if t in allowed_set] or list(allowed_set)

        app_filter = (
            {a.strip() for a in allowed_applications if a.strip()}
            if allowed_applications
            else None
        )

        pairs: list[tuple[str, str]] = []
        for tid in tenant_ids:
            apps = [a.application_id for a in self._ingestion.registry.list_applications(tenant_id=tid)]
            # Also include any applications that have registered documents under this tenant
            for doc in self._ingestion.registry.list_documents(tenant_id=tid):
                if doc.application_id not in apps:
                    apps.append(doc.application_id)
            if not apps:
                apps = ["CustomerExperience", "CPQ"]
            for aid in apps:
                if app_filter is not None and aid not in app_filter:
                    continue
                if (tid, aid) not in pairs:
                    pairs.append((tid, aid))
        return pairs

    def _score_candidate(
        self,
        query: str,
        core_topic: str,
        tenant_id: str,
        application_id: str,
        *,
        preferred_tenant_id: str | None = None,
        preferred_application_id: str | None = None,
    ) -> RagRouteTarget:
        t_cfg = self._ingestion.app_configs.get_tenant_config(tenant_id)
        a_cfg = self._ingestion.app_configs.get(application_id, tenant_id=tenant_id)
        docs = self._ingestion.registry.list_documents(application_id, tenant_id=tenant_id)

        q_lower = query.lower()
        core_lower = core_topic.lower()
        q_tokens = set(re.findall(r"[a-z0-9]+", q_lower))

        score = 0.15
        reasons: list[str] = []
        matched_skills: list[str] = []

        # 1. Match against configured Tenant & Application skills in application_taxonomy_config.json
        all_skills = list(dict.fromkeys([*t_cfg.skills, *a_cfg.skills]))
        for skill in all_skills:
            skill_words = [w for w in skill.lower().split("-") if len(w) >= 3]
            if skill.lower() in q_lower or (skill_words and any(w in q_tokens for w in skill_words)):
                matched_skills.append(skill)
        if matched_skills:
            score += min(0.38, 0.16 + 0.08 * len(matched_skills))
            reasons.append(f"matched skills ({', '.join(matched_skills[:4])})")

        # 2. Match against domain vocabulary & technical code patterns (SPN/FMI/TP/FIG/SECTION)
        domain_hits = [
            kw for kw in _DOMAIN_LEXICONS.get(tenant_id, ())
            if (kw in q_lower if " " in kw or "-" in kw else kw in q_tokens)
        ]
        if domain_hits:
            score += min(0.36, 0.14 + 0.06 * len(domain_hits))
            reasons.append(f"domain keywords ({', '.join(domain_hits[:4])})")

        if tenant_id == "technical" and _TECHNICAL_CODE_RE.search(query):
            score += 0.30
            reasons.append("diagnostic/section code pattern")

        # 3. Application-level vocabulary match (CPQ vs CustomerExperience)
        app_hits = [
            kw for kw in _APP_LEXICONS.get(application_id, ())
            if (kw in q_lower if " " in kw or "-" in kw else kw in q_tokens)
        ]
        if app_hits:
            score += min(0.24, 0.10 + 0.05 * len(app_hits))
            reasons.append(f"app keywords ({', '.join(app_hits[:3])})")

        # 4. Indexed document presence & filename/taxonomy overlap signal
        if docs:
            score += 0.10
            doc_token_hits: list[str] = []
            for d in docs:
                fname_tokens = set(re.findall(r"[a-z0-9]+", f"{d.filename} {d.source}".lower()))
                tax_tokens = set(
                    re.findall(r"[a-z0-9]+", " ".join(str(v) for v in d.taxonomy.values()).lower())
                )
                overlap = (q_tokens - {"pdf", "doc", "docx", "txt", "the", "and", "for"}) & (
                    fname_tokens | tax_tokens
                )
                if overlap:
                    doc_token_hits.extend(sorted(overlap))
            if doc_token_hits:
                unique_doc_hits = list(dict.fromkeys(doc_token_hits))
                score += min(0.25, 0.12 + 0.05 * len(unique_doc_hits))
                reasons.append(f"indexed corpus match ({', '.join(unique_doc_hits[:3])})")
        else:
            score -= 0.08

        # 5. Gentle tie-breaker toward caller's active UI context when scores are close
        if preferred_tenant_id and tenant_id == preferred_tenant_id.strip().lower():
            score += 0.03
        if preferred_application_id and application_id == preferred_application_id.strip():
            score += 0.02

        if hasattr(self._ingestion._store, "collection_for_tenant"):
            vec_coll = self._ingestion._store.collection_for_tenant(tenant_id)
        else:
            vec_coll = t_cfg.vector_db_collection

        clamped = round(max(0.01, min(0.99, score)), 4)
        reason_str = "; ".join(reasons) if reasons else f"default {t_cfg.tenant_name}/{application_id} candidate"
        return RagRouteTarget(
            tenant_id=tenant_id,
            tenant_name=t_cfg.tenant_name,
            application_id=application_id,
            vector_db_collection=vec_coll,
            confidence=clamped,
            reason=reason_str,
            matched_skills=matched_skills,
            indexed_documents=len(docs),
            stage="skill_and_domain_scorer",
        )

    def route(
        self,
        query: str,
        *,
        allowed_tenants: Sequence[str] | None = None,
        allowed_applications: Sequence[str] | None = None,
        preferred_tenant_id: str | None = None,
        preferred_application_id: str | None = None,
        max_routes: int = 2,
        use_llm_router: bool = True,
    ) -> RoutingDecision:
        """Determine which RAG target(s) should be called for ``query``."""
        clean_query = check_prompt_injection(query)
        core_topic = extract_core_topic(clean_query)
        pairs = self._discover_candidates(
            allowed_tenants=allowed_tenants,
            allowed_applications=allowed_applications,
        )

        scored = [
            self._score_candidate(
                clean_query,
                core_topic,
                tid,
                aid,
                preferred_tenant_id=preferred_tenant_id,
                preferred_application_id=preferred_application_id,
            )
            for tid, aid in pairs
        ]
        scored.sort(key=lambda r: (r.confidence, r.indexed_documents), reverse=True)

        strategy_used = "skill_and_domain_scorer"
        top = scored[0]

        # Stage 3: If deterministic confidence is ambiguous, consult lightweight LLM intent router
        if (
            use_llm_router
            and self._llm_classifier is not None
            and len(scored) > 1
            and top.confidence < self._ambiguity_threshold
        ):
            catalog = [
                {
                    "tenant_id": c.tenant_id,
                    "application_id": c.application_id,
                    "description": self._ingestion.app_configs.get_tenant_config(c.tenant_id).description,
                    "skills": list(self._ingestion.app_configs.get_tenant_config(c.tenant_id).skills),
                    "indexed_documents": c.indexed_documents,
                }
                for c in scored[:6]
            ]
            llm_picks = self._llm_classifier.classify(clean_query, catalog)
            if llm_picks:
                strategy_used = "hybrid_skill_and_llm_supervisor"
                boost_map = {(tid, aid): (conf, rsn) for tid, aid, conf, rsn in llm_picks}
                rescored: list[RagRouteTarget] = []
                for c in scored:
                    key = (c.tenant_id, c.application_id)
                    if key in boost_map:
                        llm_conf, llm_rsn = boost_map[key]
                        blended = round(min(0.99, 0.45 * c.confidence + 0.55 * llm_conf), 4)
                        rescored.append(
                            RagRouteTarget(
                                tenant_id=c.tenant_id,
                                tenant_name=c.tenant_name,
                                application_id=c.application_id,
                                vector_db_collection=c.vector_db_collection,
                                confidence=blended,
                                reason=f"{c.reason}; LLM router: {llm_rsn}",
                                matched_skills=c.matched_skills,
                                indexed_documents=c.indexed_documents,
                                stage="llm_supervisor",
                            )
                        )
                    else:
                        rescored.append(c)
                rescored.sort(key=lambda r: (r.confidence, r.indexed_documents), reverse=True)
                scored = rescored
                top = scored[0]

        # Determine whether the query is single-RAG or multi-RAG (compound cross-domain question)
        selected: list[RagRouteTarget] = [top]
        for candidate in scored[1:]:
            if len(selected) >= max(1, max_routes):
                break
            # Fan out to a second RAG when:
            # (a) A second distinct tenant also has strong domain/skill signal (>= 0.48 and within 0.18 of top), OR
            # (b) Same winning tenant has multiple apps with indexed docs and close scores (within 0.12 of top)
            distinct_tenant_strong = (
                candidate.tenant_id != top.tenant_id
                and candidate.confidence >= 0.48
                and (top.confidence - candidate.confidence) <= 0.18
            )
            same_tenant_close_app = (
                candidate.tenant_id == top.tenant_id
                and candidate.indexed_documents > 0
                and (top.confidence - candidate.confidence) <= 0.12
            )
            if distinct_tenant_strong or same_tenant_close_app:
                selected.append(candidate)

        return RoutingDecision(
            query=clean_query,
            core_topic=core_topic,
            strategy_used=strategy_used,
            is_multi_rag=len(selected) > 1,
            primary_route=selected[0],
            selected_routes=selected,
            candidate_scores=scored,
        )
