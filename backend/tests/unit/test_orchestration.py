"""Unit tests for the Multi-RAG Orchestration & Routing package (``app/services/orchestration``)."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import get_settings
from app.core.security import reset_rate_limiter
from app.dependencies import (
    get_ingestion_service_dependency,
    get_orchestration_service_dependency,
    get_rag_query_service_dependency,
)
from app.main import app
from app.services.ingestion.app_config import ApplicationConfigRegistry
from app.services.ingestion.asset_store import LocalAssetStore
from app.services.ingestion.embedder import HashEmbedder
from app.services.ingestion.service import IngestionService
from app.services.ingestion.vector_store import InMemoryVectorStore, MultiTenantVectorStoreRouter
from app.services.orchestration import (
    MultiRagOrchestrator,
    MultiRagRouter,
    VertexGeminiIntentClassifier,
)
from app.services.rag.query_service import RagQueryService


@pytest.fixture
def orch_api(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "api_key", SecretStr(""))
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)
    reset_rate_limiter()

    store = MultiTenantVectorStoreRouter(
        store_factory=lambda _tid, coll: InMemoryVectorStore(collection=coll),
        collection_resolver=settings.vector_collection_for_tenant,
    )
    app_configs = ApplicationConfigRegistry(settings.application_config_path)
    asset_store = LocalAssetStore(tmp_path / "assets")
    ingestion = IngestionService(
        embedder=HashEmbedder(128),
        vector_store=store,
        chunk_size=400,
        chunk_overlap=50,
        app_configs=app_configs,
        asset_store=asset_store,
    )
    rag = RagQueryService(ingestion_service=ingestion)
    router = MultiRagRouter(ingestion_service=ingestion)
    orchestrator = MultiRagOrchestrator(rag_service=rag, router=router)

    # Seed distinct documents across Technical, Sales, and Product RAGs
    ingestion.ingest_text(
        "# Hydraulic Valve Calibration\n"
        "For SPN 1385 / FMI 14, measure supply rail pressure at TP-055A (420 bar) and calibrate solenoid PV-8.",
        source="gcs://technical/cx/valtra_hydraulics.md",
        filename="valtra_hydraulics.md",
        application_id="CustomerExperience",
        tenant_id="technical",
    )
    ingestion.ingest_text(
        "# Change the Infill Pattern\n"
        "1. Open Field Manager in Precision-IQ GFX-750 and select Guidance Patterns -> Infill.",
        source="gcs://technical/cpq/precision_iq_gfx_750.md",
        filename="precision_iq_gfx_750.md",
        application_id="CPQ",
        tenant_id="technical",
    )
    ingestion.ingest_text(
        "# CPQ Commercial Pricing & Discount Approval Tiers\n"
        "Tier 1 Sales Rep max discount is 10%. Deal Desk approval is required above 15% margin threshold.",
        source="gcs://sales/cpq/discount_matrix.md",
        filename="discount_matrix.md",
        application_id="CPQ",
        tenant_id="sales",
    )
    ingestion.ingest_text(
        "# X500 Series Product SKU & BOM Catalog\n"
        "Model X520-Pro SKU is AG-X520-PRO with RoHS/ISO compliance certification and Q4 release roadmap.",
        source="gcs://product/cpq/x520_bom_datasheet.md",
        filename="x520_bom_datasheet.md",
        application_id="CPQ",
        tenant_id="product",
    )

    app.dependency_overrides[get_ingestion_service_dependency] = lambda: ingestion
    app.dependency_overrides[get_rag_query_service_dependency] = lambda: rag
    app.dependency_overrides[get_orchestration_service_dependency] = lambda: orchestrator
    yield TestClient(app), ingestion, rag
    app.dependency_overrides.clear()


def test_single_rag_domain_routing_across_technical_sales_and_product(orch_api):
    client, _, _ = orch_api

    # 1. Diagnostic SPN/FMI question -> routes to Technical / CustomerExperience
    r_tech = client.post(
        "/orchestration/query",
        json={"query": "How do I troubleshoot SPN 1385 / FMI 14 hydraulic pressure?"},
    )
    assert r_tech.status_code == 200
    body_tech = r_tech.json()
    assert body_tech["grounded"] is True
    assert body_tech["tenant_id"] == "technical"
    assert body_tech["application_id"] == "CustomerExperience"
    assert body_tech["vector_db_collection"] == "rag_chunks_technical"
    assert "420 bar" in body_tech["answer"]

    # 2. Commercial discount & margin question -> routes to Sales / CPQ
    r_sales = client.post(
        "/orchestration/query",
        json={"query": "What is the CPQ discount approval tier and Deal Desk margin threshold?"},
    )
    assert r_sales.status_code == 200
    body_sales = r_sales.json()
    assert body_sales["grounded"] is True
    assert body_sales["tenant_id"] == "sales"
    assert body_sales["application_id"] == "CPQ"
    assert body_sales["vector_db_collection"] == "rag_chunks_sales"
    assert "15%" in body_sales["answer"]

    # 3. SKU, BOM, and compliance roadmap question -> routes to Product / CPQ
    r_prod = client.post(
        "/orchestration/query",
        json={"query": "What is the SKU, BOM datasheet, and compliance certification for X520-Pro?"},
    )
    assert r_prod.status_code == 200
    body_prod = r_prod.json()
    assert body_prod["grounded"] is True
    assert body_prod["tenant_id"] == "product"
    assert body_prod["application_id"] == "CPQ"
    assert body_prod["vector_db_collection"] == "rag_chunks_product"
    assert "AG-X520-PRO" in body_prod["answer"]


def test_compound_multi_rag_parallel_fan_out_and_entitlement_filter(orch_api):
    client, _, _ = orch_api

    # 1. Compound question spanning Sales (discount approval) + Product (SKU & BOM) -> Multi-RAG fan-out
    r_multi = client.post(
        "/orchestration/query",
        json={
            "query": "What is the X520-Pro SKU BOM certification and the CPQ discount approval margin tier?",
            "max_routes": 2,
        },
    )
    assert r_multi.status_code == 200
    multi_body = r_multi.json()
    assert multi_body["grounded"] is True
    assert multi_body["routing"]["is_multi_rag"] is True
    origins = {c["origin_tenant_id"] for c in multi_body["citations"]}
    assert "product" in origins and "sales" in origins

    # 2. RBAC / Entitlement filter restricts routing strictly to allowed_tenants=["product"]
    r_rbac = client.post(
        "/orchestration/route",
        json={
            "query": "What is the CPQ discount approval tier?",
            "allowed_tenants": ["product"],
        },
    )
    assert r_rbac.status_code == 200
    assert all(
        rt["tenant_id"] == "product" for rt in r_rbac.json()["selected_routes"]
    )


def test_llm_intent_supervisor_and_cross_app_score_fallback(orch_api):
    _, ingestion, rag = orch_api

    # Mock Stage-3 Gemini Intent Classifier for an ambiguous natural-language question
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "Catalog:" in body["contents"][0]["parts"][0]["text"]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "routes": [
                                                {
                                                    "tenant_id": "technical",
                                                    "application_id": "CPQ",
                                                    "confidence": 0.95,
                                                    "reason": "Precision-IQ field guidance question",
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    class Creds:
        valid = True
        token = "vertex-tok"

    classifier = VertexGeminiIntentClassifier(
        project_id="p",
        region="asia-south1",
        credentials_getter=lambda: Creds(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    router = MultiRagRouter(
        ingestion_service=ingestion,
        llm_classifier=classifier,
        ambiguity_threshold=0.90,  # force Stage-3 consultation
    )
    orchestrator = MultiRagOrchestrator(rag_service=rag, router=router)

    ans = orchestrator.query("Tell me about changing the pattern in Field Manager")
    assert ans.grounded is True
    assert ans.routing.strategy_used == "hybrid_skill_and_llm_supervisor"
    assert ans.tenant_id == "technical"
    assert ans.application_id == "CPQ"
    assert "Field Manager" in ans.answer
