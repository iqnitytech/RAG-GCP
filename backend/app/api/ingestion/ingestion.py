"""Ingestion API: multi-tenant jobs, shared folders, applications, taxonomy config, and document links."""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sdk.errors import BadRequestError, NotFoundError

from app.core.security import rate_limit, require_api_key
from app.core.tenancy import DEFAULT_TENANT_ID, get_tenant_id
from app.dependencies import (
    get_ingestion_service_dependency,
    get_storage_service_dependency,
)
from app.models.request.ingestion import (
    ApplicationConfigUpdateRequest,
    ApplicationCreateRequest,
    ApplicationInfoResponse,
    CreateDocumentLinkRequest,
    DocumentLinkResponse,
    DocumentLinksOverviewResponse,
    FolderWatchSubscriptionRequest,
    FolderWatchSubscriptionResponse,
    IndexedDocumentResponse,
    IngestionEventResponse,
    IngestionJobRequest,
    IngestionJobResponse,
    IngestionWebhookEventRequest,
    PubSubPublishResponse,
    PubSubPushEnvelopeRequest,
    SharedPathIngestionRequest,
    TenantConfigResponse,
    TenantConfigUpdateRequest,
    UpdateDocumentTaxonomyRequest,
)
from app.services.ingestion.event_listener import IngestionEvent
from app.services.ingestion.folder_scanner import resolve_folder_scanner
from app.services.ingestion.pubsub import decode_pubsub_message
from app.services.ingestion.registry import validate_application_id
from app.services.ingestion.service import IngestionJob, IngestionService, JobStatus
from app.services.storage.storage_service import StorageService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/ingestion",
    tags=["Ingestion"],
    dependencies=[Depends(require_api_key), Depends(rate_limit)],
)


def _to_response(job: IngestionJob) -> IngestionJobResponse:
    data = asdict(job)
    data["status"] = job.status.value
    return IngestionJobResponse(**data)


async def run_ingestion_job(
    job: IngestionJob,
    request: IngestionJobRequest,
    service: IngestionService,
    storage: StorageService,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> None:
    job.status = JobStatus.RUNNING
    app_id = request.application_id
    try:
        if request.source_type == "gcs":
            job.files_discovered = len(request.object_names)
            for name in request.object_names:
                try:
                    data = await run_in_threadpool(storage.download_bytes, name)
                    result = await run_in_threadpool(
                        service.ingest_bytes,
                        data,
                        filename=name,
                        source=f"gcs://{name}",
                        metadata={"source_type": "gcs", "object_name": name},
                        application_id=app_id,
                        tenant_id=tenant_id,
                        taxonomy=request.taxonomy,
                    )
                    service.record_result(job, result, file_path=name)
                except Exception as exc:  # per-document isolation
                    service.record_error(job, name, exc)
        elif request.source_type == "shared_path":
            scanner = resolve_folder_scanner(
                request.provider,
                storage=storage,
            )
            discovered = await scanner.list_files(
                request.shared_paths,
                zone=request.zone,
                limit=request.limit,
            )
            job.files_discovered = len(discovered)
            for item in discovered:
                try:
                    data = await scanner.read_file(item)
                    result = await run_in_threadpool(
                        service.ingest_bytes,
                        data,
                        filename=item.file_key,
                        source=item.source_uri,
                        metadata={
                            "source_type": request.source_type,
                            "provider": item.provider,
                            "shared_path": item.shared_path,
                            "object_key": item.file_key,
                            "zone": item.zone,
                        },
                        application_id=app_id,
                        tenant_id=tenant_id,
                        taxonomy=request.taxonomy,
                    )
                    service.record_result(job, result, file_path=item.file_key)
                except Exception as exc:
                    service.record_error(job, item.file_key, exc)
    except Exception as exc:
        service.record_error(job, request.source_type, exc)
    finally:
        service.finish(job)
        logger.info(
            "Ingestion job finished -- job_id=%s tenant=%s app=%s status=%s discovered=%d processed=%d succeeded=%d failed=%d chunks=%d",
            job.job_id,
            tenant_id,
            app_id,
            job.status.value,
            job.files_discovered,
            job.files_processed,
            job.files_succeeded,
            job.files_failed,
            job.chunks_indexed,
        )


# ------------------------------------------------------------------ Tenants, Skills & Allowed Types Config
@router.get("/tenants", response_model=list[TenantConfigResponse])
async def list_tenants_config(
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[TenantConfigResponse]:
    """List all configured tenants with their ``tenant_id``, ``tenant_name``, ``skills``, and ``allowed_types``."""
    return [
        TenantConfigResponse(**t.to_dict())
        for t in service.app_configs.list_tenants()
    ]


@router.get("/assets", summary="Retrieve a tenant-scoped ingested image")
async def get_ingested_asset(
    uri: str = Query(..., min_length=1, max_length=2048),
    application_id: str = Query(...),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> Response:
    clean_app = validate_application_id(application_id)
    content, mime_type = await run_in_threadpool(
        service.asset_store.get,
        uri=uri,
        tenant_id=tenant_id,
        application_id=clean_app,
    )
    if not mime_type.startswith("image/"):
        raise NotFoundError("Asset not found")
    return Response(
        content=content,
        media_type=mime_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/tenants/config", response_model=TenantConfigResponse)
async def get_active_tenant_config(
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> TenantConfigResponse:
    """Return ``tenant_id``, ``tenant_name``, ``skills``, and ``allowed_types`` for the active ``X-Tenant-ID``."""
    cfg = service.app_configs.get_tenant_config(tenant_id)
    return TenantConfigResponse(**cfg.to_dict())


@router.get("/tenants/{target_tenant_id}/config", response_model=TenantConfigResponse)
async def get_tenant_config_by_id(
    target_tenant_id: str,
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> TenantConfigResponse:
    """Return ``tenant_id``, ``tenant_name``, ``skills``, and ``allowed_types`` for a specific ``target_tenant_id``."""
    from app.core.tenancy import validate_tenant_id

    clean_tid = validate_tenant_id(target_tenant_id)
    cfg = service.app_configs.get_tenant_config(clean_tid)
    return TenantConfigResponse(**cfg.to_dict())


@router.put("/tenants/{target_tenant_id}/config", response_model=TenantConfigResponse)
async def update_tenant_config_by_id(
    target_tenant_id: str,
    request: TenantConfigUpdateRequest,
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> TenantConfigResponse:
    """Create or update ``tenant_name``, ``skills``, and ``allowed_types`` for ``target_tenant_id``."""
    from app.core.tenancy import validate_tenant_id

    clean_tid = validate_tenant_id(target_tenant_id)
    payload = {k: v for k, v in request.model_dump().items() if v is not None}
    cfg = service.app_configs.set_tenant_override(clean_tid, payload)
    return TenantConfigResponse(**cfg.to_dict())


# ------------------------------------------------------------------ Vector DB Inspector (Per-Tenant Chunks & Collection Stats)
@router.get(
    "/vector-db/inspect",
    summary="Inspect the active tenant's dedicated Vector DB collection, total points, and stored vector chunks",
)
async def inspect_tenant_vector_db(
    application_id: str | None = Query(
        default=None,
        description="Optional filter by application_id (e.g. CPQ, CustomerExperience)",
    ),
    limit: int = Query(default=50, ge=1, le=500),
    include_vectors: bool = Query(
        default=False,
        description="Include raw float embedding vector preview (first 8 dimensions)",
    ),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> dict[str, Any]:
    """Inspect stored vector chunks inside the active tenant's dedicated Qdrant / Vector DB."""
    store = (
        service._store.store_for_tenant(tenant_id)
        if hasattr(service._store, "store_for_tenant")
        else service._store
    )
    collection_name = (
        service._store.collection_for_tenant(tenant_id)
        if hasattr(service._store, "collection_for_tenant")
        else getattr(store, "collection", f"rag_chunks_{tenant_id}")
    )
    db_path = str(getattr(store, "db_path", "")) if hasattr(store, "db_path") else ""
    pts_dict = getattr(store, "_points", {}) or {}
    all_points = list(pts_dict.values())
    filtered = [
        p
        for p in all_points
        if (not application_id or p.payload.get("application_id") == application_id)
    ]
    items: list[dict[str, Any]] = []
    for pt in filtered[:limit]:
        entry: dict[str, Any] = {
            "point_id": pt.id,
            "vector_dimensions": len(pt.vector),
            "tenant_id": pt.payload.get("tenant_id", tenant_id),
            "application_id": pt.payload.get("application_id", ""),
            "document_id": pt.payload.get("document_id", ""),
            "source": pt.payload.get("source", ""),
            "chunk_index": pt.payload.get("chunk_index", 0),
            "chunk_type": pt.payload.get("chunk_type", "section"),
            "chunking_strategy": pt.payload.get("chunking_strategy", ""),
            "chunking_sub_strategy": pt.payload.get("chunking_sub_strategy", ""),
            "heading": pt.payload.get("heading", ""),
            "section": pt.payload.get("section", ""),
            "subsection": pt.payload.get("subsection", ""),
            "entity_key": pt.payload.get("entity_key", ""),
            "table_columns": pt.payload.get("table_columns", []),
            "row_count": pt.payload.get("row_count", 0),
            "parent_chunk_id": pt.payload.get("parent_chunk_id", ""),
            "contextual_header": pt.payload.get("contextual_header", ""),
            "layout_type": pt.payload.get("layout_type", ""),
            "image_uris": pt.payload.get("image_uris", []),
            "text": pt.payload.get("text", ""),
        }
        if include_vectors:
            entry["vector_preview_first_8"] = [round(v, 5) for v in pt.vector[:8]]
        items.append(entry)

    return {
        "tenant_id": tenant_id,
        "vector_store_type": type(store).__name__,
        "vector_db_collection": collection_name,
        "db_file_path": db_path,
        "total_points_in_tenant_db": len(all_points),
        "returned_points": len(items),
        "points": items,
    }


# ------------------------------------------------------------------ Applications & Per-Application Config
@router.get("/applications", response_model=list[ApplicationInfoResponse])
async def list_applications(
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[ApplicationInfoResponse]:
    """List registered applications (e.g. ``CPQ``, ``CustomerExperience``) for the active tenant."""
    return [
        ApplicationInfoResponse(**asdict(a))
        for a in service.registry.list_applications(tenant_id=tenant_id)
    ]


@router.post("/applications", status_code=201, response_model=ApplicationInfoResponse)
async def register_application(
    request: ApplicationCreateRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> ApplicationInfoResponse:
    """Register or update an application ID and optional chunking/retrieval/facet overrides."""
    info = service.registry.register_application(
        request.application_id,
        name=request.name,
        description=request.description,
        tenant_id=tenant_id,
    )
    overrides: dict[str, Any] = {}
    if request.name:
        overrides["name"] = request.name
    if request.description:
        overrides["description"] = request.description
    if request.chunking is not None:
        overrides["chunking"] = request.chunking
    if request.retrieval is not None:
        overrides["retrieval"] = request.retrieval
    if request.facets is not None:
        overrides["facets"] = request.facets
    if overrides:
        cfg = service.app_configs.set_override(request.application_id, overrides, tenant_id=tenant_id)
        if hasattr(service._store, "ensure_facet_indexes"):
            service._store.ensure_facet_indexes(cfg.facet_keys())
    return ApplicationInfoResponse(**asdict(info))


@router.get("/applications/{application_id}/config")
async def get_application_config(
    application_id: str,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> dict[str, Any]:
    """Return the effective chunking, retrieval, and taxonomy facet config for ``application_id``."""
    clean_app = validate_application_id(application_id)
    cfg = service.app_configs.get(clean_app, tenant_id=tenant_id)
    return {"tenant_id": tenant_id, **cfg.to_dict()}


@router.put("/applications/{application_id}/config")
async def update_application_config(
    application_id: str,
    request: ApplicationConfigUpdateRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> dict[str, Any]:
    """Dynamically update chunking, retrieval, or taxonomy facets for an existing or new application."""
    clean_app = validate_application_id(application_id)
    service.registry.register_application(
        clean_app,
        name=request.name or "",
        description=request.description or "",
        tenant_id=tenant_id,
    )
    payload = {k: v for k, v in request.model_dump().items() if v is not None}
    cfg = service.app_configs.set_override(clean_app, payload, tenant_id=tenant_id)
    if hasattr(service._store, "ensure_facet_indexes"):
        service._store.ensure_facet_indexes(cfg.facet_keys())
    return {"tenant_id": tenant_id, **cfg.to_dict()}


# ------------------------------------------------------------------ Demo Seed (Technical, Sales, Product Tenants)
@router.post(
    "/demo/seed",
    status_code=201,
    summary="Seed Technical, Sales, and Product tenants with structured (DOCX+Image, Markdown, CSV) and unstructured demo documents & dependency links",
)
async def seed_demo_tenants(
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> dict[str, Any]:
    """One-click demo preparation across the 3 Enterprise Tenants:
    1. ``technical`` (Technical)
    2. ``sales`` (Sales)
    3. ``product`` (Product)
    """
    import io
    import zipfile

    def _seed_sync() -> dict[str, Any]:
        summary: dict[str, Any] = {"tenants_seeded": []}

        # ------------------------------------------------------------------ 1. TECHNICAL TENANT
        # A. Structured DOCX with Heading1 -> Heading2 -> Heading3 + Embedded Original PNG Diagram
        raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-technical-hydraulic-valve-schematic-v1"
        docx_buf = io.BytesIO()
        w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
        with zipfile.ZipFile(docx_buf, "w") as zf:
            zf.writestr(
                "word/document.xml",
                f'<w:document xmlns:w="{w_ns}" xmlns:r="{r_ns}" xmlns:a="{a_ns}">'
                "<w:body>"
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Chapter 1: Hydraulic &amp; PLC Diagnostics</w:t></w:r></w:p>'
                "<w:p><w:r><w:t>Standard field diagnostic procedures for Acme X500 industrial series.</w:t></w:r></w:p>"
                '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>1.1 Relief Valve Calibration</w:t></w:r></w:p>'
                "<w:p><w:r><w:t>Perform hydraulic repair and calibration when line pressure fluctuates above threshold.</w:t></w:r></w:p>"
                '<w:p><w:pPr><w:pStyle w:val="Heading3"/></w:pPr><w:r><w:t>1.1.1 Primary Pressure Relief Setting</w:t></w:r></w:p>'
                "<w:p><w:r><w:t>Calibrate the X520-Pro primary hydraulic relief valve to 320 bar (+-2 bar) using the digital pressure manifold and verify PLC programming register 40012.</w:t></w:r>"
                '<w:drawing><a:graphic><a:blip r:embed="rIdImg1"/></a:graphic></w:drawing></w:p>'
                "</w:body></w:document>",
            )
            zf.writestr(
                "word/_rels/document.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rIdImg1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/x520_valve_schematic.png"/>'
                "</Relationships>",
            )
            zf.writestr("word/media/x520_valve_schematic.png", raw_png)

        tech_doc1 = service.ingest_bytes(
            docx_buf.getvalue(),
            filename="acme/x500/x520-pro/x520_pro_service_manual.docx",
            source="demo://technical/acme/x500/x520-pro/x520_pro_service_manual.docx",
            application_id="CustomerExperience",
            tenant_id="technical",
        )

        # B. Unstructured Field Service Log (linked to tech_doc1 via depends_on)
        tech_log_bytes = (
            "Field Service Escalation Log & Safety Lock-Out Tag-Out Notes:\n"
            "Before performing any hydraulic repair or firmware upgrade on X500 Series equipment, "
            "de-energize the 480V electrical bus, bleed residual accumulator pressure to 0 bar, "
            "and attach physical safety inspection lock-out tags. For P1 SLA escalation, contact "
            "Level-3 Engineering within 15 minutes."
        ).encode("utf-8")
        tech_doc2 = service.ingest_bytes(
            tech_log_bytes,
            filename="x500_safety_lockout_notes.txt",
            source="demo://technical/acme/x500/x500_safety_lockout_notes.txt",
            application_id="CustomerExperience",
            tenant_id="technical",
            taxonomy={"brand": "acme", "series": "x500", "model": "*"},
        )
        try:
            service.link_documents(
                tech_doc1.document_id,
                tech_doc2.document_id,
                "depends_on",
                "demo-seeder",
                tenant_id="technical",
            )
        except Exception:
            pass

        summary["tenants_seeded"].append(
            {
                "tenant_id": "technical",
                "tenant_name": "Technical",
                "application_id": "CustomerExperience",
                "documents": [tech_doc1.document_id, tech_doc2.document_id],
            }
        )

        # ------------------------------------------------------------------ 2. SALES TENANT
        # A. Structured Markdown Pricing & Discount Matrix (Heading -> Section -> Sub-section)
        sales_md = (
            "# Enterprise CPQ Pricing & Discount Policy 2026\n"
            "Global commercial pricing and quoting guidelines for Acme X500 Series.\n\n"
            "## 1. Discount Approval Tiers\n"
            "All commercial quotes must follow margin analysis and discount approval thresholds.\n\n"
            "### 1.1 VP & Deal Desk Approval Rules\n"
            "Standard sales rep discount authority is up to 15%. Discounts between 15% and 25% require "
            "Regional Sales Director approval. Any enterprise deal discount above 25% requires VP of Sales "
            "and Deal Desk margin analysis sign-off.\n\n"
            "## 2. Enterprise Licensing & Bundle Quoting\n"
            "### 2.1 Multi-Year Renewal Negotiation\n"
            "Multi-year enterprise licensing agreements (3+ years) qualify for an automatic 8% loyalty "
            "bundle discount and a 5% annual uplift cap."
        ).encode("utf-8")
        sales_doc1 = service.ingest_bytes(
            sales_md,
            filename="acme/x500/x520-pro/cpq_pricing_discount_policy.md",
            source="demo://sales/acme/x500/x520-pro/cpq_pricing_discount_policy.md",
            application_id="CPQ",
            tenant_id="sales",
        )

        # B. Structured Master Services Agreement Appendix (linked to sales_doc1 via amends)
        sales_msa_md = (
            "# Master Services Agreement (MSA) — Commercial Appendix B\n"
            "## 1. Payment & Invoicing Terms\n"
            "### 1.1 Net Payment Schedule\n"
            "Standard enterprise contract review payment terms are Net-45 days from invoice date, "
            "with early-payment 2% rebate for Net-15 settlement."
        ).encode("utf-8")
        sales_doc2 = service.ingest_bytes(
            sales_msa_md,
            filename="msa_commercial_appendix_b.md",
            source="demo://sales/acme/x500/msa_commercial_appendix_b.md",
            application_id="CPQ",
            tenant_id="sales",
            taxonomy={"brand": "acme", "series": "x500", "model": "*"},
        )
        try:
            service.link_documents(
                sales_doc1.document_id,
                sales_doc2.document_id,
                "depends_on",
                "demo-seeder",
                tenant_id="sales",
            )
        except Exception:
            pass

        summary["tenants_seeded"].append(
            {
                "tenant_id": "sales",
                "tenant_name": "Sales",
                "application_id": "CPQ",
                "documents": [sales_doc1.document_id, sales_doc2.document_id],
            }
        )

        # ------------------------------------------------------------------ 3. PRODUCT TENANT
        # A. Structured Markdown Product Datasheet & Roadmap (Heading -> Section -> Sub-section)
        product_md = (
            "# Acme X500 Series Product Specifications & 2026 Roadmap\n"
            "Official product specs, feature matrix, and compliance certification datasheet.\n\n"
            "## 1. Model Comparison & Feature Matrix\n"
            "Comparison of X510-Lite and X520-Pro hardware and bundle configuration options.\n\n"
            "### 1.1 X520-Pro Flagship Specifications\n"
            "The X520-Pro features a 320 bar dual-stage hydraulic pump, IP67 rugged enclosure, "
            "redundant EtherCAT PLC controller, and ISO-13849 PL-e compliance certification.\n\n"
            "## 2. Product Lifecycle & Release Roadmap\n"
            "### 2.1 Q3 2026 Edge AI Telemetry Release\n"
            "Roadmap planning includes over-the-air predictive maintenance release notes and BOM management "
            "upgrades for all X500 Series units manufactured after July 2026."
        ).encode("utf-8")
        prod_doc1 = service.ingest_bytes(
            product_md,
            filename="acme/x500/x520-pro/x500_product_datasheet_roadmap.md",
            source="demo://product/acme/x500/x520-pro/x500_product_datasheet_roadmap.md",
            application_id="CPQ",
            tenant_id="product",
        )

        # B. Structured CSV Bill of Materials & SKU Catalog (linked to prod_doc1)
        product_csv = (
            "sku,model,bundle_configuration,base_list_price_usd,compliance_certification,lifecycle_status\n"
            "ACM-X520-PRO,x520-pro,Flagship Dual-Pump + EtherCAT Bundle,48500,ISO-13849-PLe / CE / UL,GA-Active\n"
            "ACM-X510-LTE,x510-lite,Standard Single-Pump Bundle,29900,CE / UL,GA-Active\n"
        ).encode("utf-8")
        prod_doc2 = service.ingest_bytes(
            product_csv,
            filename="acme/x500/x500_sku_bom_catalog.csv",
            source="demo://product/acme/x500/x500_sku_bom_catalog.csv",
            application_id="CPQ",
            tenant_id="product",
            taxonomy={"brand": "acme", "series": "x500", "model": "*"},
        )
        try:
            service.link_documents(
                prod_doc1.document_id,
                prod_doc2.document_id,
                "depends_on",
                "demo-seeder",
                tenant_id="product",
            )
        except Exception:
            pass

        summary["tenants_seeded"].append(
            {
                "tenant_id": "product",
                "tenant_name": "Product",
                "application_id": "CPQ",
                "documents": [prod_doc1.document_id, prod_doc2.document_id],
            }
        )
        return summary

    return await run_in_threadpool(_seed_sync)


# ------------------------------------------------------------------ Direct File Upload & Immediate Ingestion
@router.post(
    "/upload",
    status_code=201,
    response_model=IndexedDocumentResponse,
    summary="Upload a file and immediately parse, chunk (structured vs unstructured), embed, and index it",
)
async def upload_and_ingest_document(
    file: UploadFile = File(..., description="Document or image file to upload and ingest"),
    application_id: str = Form(default="CPQ"),
    language: str | None = Form(default=None),
    brand: str | None = Form(default=None),
    series: str | None = Form(default=None),
    model: str | None = Form(default=None),
    technical_skills: str | None = Form(
        default=None,
        description="Optional comma-separated skills (e.g. 'hydraulic-repair,plc-programming')",
    ),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> IndexedDocumentResponse:
    """Direct file upload endpoint for the Admin Portal & API testing.

    1. Validates ``application_id`` and the active ``tenant_id``'s ``allowed_types``.
    2. Detects whether the uploaded file is **structured** (headings, sections, sub-sections, slides, sheets)
       or **unstructured** (recursive sliding-window overlap).
    3. Preserves embedded or standalone images byte-for-byte unchanged in ``AssetStore``.
    4. Extracts/auto-detects taxonomy facets (including the tenant's configured ``skills``) and indexes into the Vector Store.
    """
    clean_app = validate_application_id(application_id)
    filename = (file.filename or "").strip()
    if not filename:
        raise BadRequestError("Filename is required", public_message="Filename is required")
    data = await file.read()
    if not data:
        raise BadRequestError("Empty file", public_message="Uploaded file is empty")

    explicit_tax: dict[str, Any] = {}
    if language:
        explicit_tax["language"] = language
    if brand:
        explicit_tax["brand"] = brand
    if series:
        explicit_tax["series"] = series
    if model:
        explicit_tax["model"] = model
    if technical_skills:
        skills_list = [s.strip() for s in technical_skills.split(",") if s.strip()]
        if skills_list:
            explicit_tax["technical_skills"] = skills_list

    service.registry.register_application(clean_app, tenant_id=tenant_id)
    source_uri = f"upload://{tenant_id}/{clean_app}/{filename}"
    result = await run_in_threadpool(
        lambda: service.ingest_bytes(
            data,
            filename=filename,
            source=source_uri,
            metadata={"source_type": "direct_upload", "original_filename": filename},
            application_id=clean_app,
            tenant_id=tenant_id,
            taxonomy=explicit_tax or None,
        )
    )
    doc = service.registry.get(result.document_id, tenant_id=tenant_id)
    return IndexedDocumentResponse(
        **asdict(doc),
        linked_document_ids=service.registry.linked_ids(doc.document_id),
    )


# ------------------------------------------------------------------ Background Ingestion Jobs
@router.post("/jobs", status_code=202, response_model=IngestionJobResponse)
async def create_ingestion_job(
    request: IngestionJobRequest,
    background_tasks: BackgroundTasks,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> IngestionJobResponse:
    """Queue an indexing job scoped to ``(tenant_id, request.application_id)``."""
    service.registry.register_application(request.application_id, tenant_id=tenant_id)
    job = service.jobs.create(
        request.source_type,
        application_id=request.application_id,
        tenant_id=tenant_id,
    )
    background_tasks.add_task(
        run_ingestion_job, job, request, service, storage, tenant_id
    )
    return _to_response(job)


@router.post(
    "/shared-paths",
    status_code=202,
    response_model=IngestionJobResponse,
    summary="Ingest files from a shared folder/path (filesystem or GCS) in the background",
)
async def create_shared_path_ingestion_job(
    request: SharedPathIngestionRequest,
    background_tasks: BackgroundTasks,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> IngestionJobResponse:
    """Discover and ingest all files under one or more shared folders (filesystem or GCS)."""
    service.registry.register_application(request.application_id, tenant_id=tenant_id)
    job_request = IngestionJobRequest(
        application_id=request.application_id,
        source_type="shared_path",
        provider=request.provider,
        shared_paths=request.shared_paths,
        zone=request.zone,
        limit=request.limit,
        taxonomy=request.taxonomy,
    )
    job = service.jobs.create(
        "shared_path",
        application_id=request.application_id,
        tenant_id=tenant_id,
    )
    background_tasks.add_task(
        run_ingestion_job, job, job_request, service, storage, tenant_id
    )
    return _to_response(job)


@router.get("/jobs", response_model=list[IngestionJobResponse])
async def list_ingestion_jobs(
    application_id: str | None = Query(
        default=None,
        description="Optional filter by application_id (e.g. CPQ, CustomerExperience)",
    ),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[IngestionJobResponse]:
    """List ingestion jobs for the active tenant with file progress counts."""
    return [
        _to_response(j)
        for j in service.jobs.list_jobs(application_id=application_id, tenant_id=tenant_id)
    ]


@router.get("/jobs/{job_id}", response_model=IngestionJobResponse)
async def get_ingestion_job(
    job_id: str,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> IngestionJobResponse:
    job = service.jobs.get(job_id, tenant_id=tenant_id)
    if job is None:
        raise NotFoundError(f"Ingestion job {job_id} not found", public_message="Ingestion job not found")
    return _to_response(job)


# ------------------------------------------------------------------ Admin Portal Documents, Taxonomy & Linking
@router.get("/documents", response_model=list[IndexedDocumentResponse])
async def list_indexed_documents(
    application_id: str | None = Query(
        default=None,
        description="Optional filter by application_id (e.g. CPQ, CustomerExperience)",
    ),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[IndexedDocumentResponse]:
    """List indexed documents for the active tenant (optionally filtered by ``application_id``)."""
    docs = service.registry.list_documents(application_id=application_id, tenant_id=tenant_id)
    return [
        IndexedDocumentResponse(
            **asdict(doc),
            linked_document_ids=service.registry.linked_ids(doc.document_id),
        )
        for doc in docs
    ]


@router.put("/documents/{document_id}/taxonomy", response_model=IndexedDocumentResponse)
async def update_document_taxonomy(
    document_id: str,
    request: UpdateDocumentTaxonomyRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> IndexedDocumentResponse:
    """Update taxonomy facets (language, brand, series, model, technical_skills) without re-embedding."""
    doc = await run_in_threadpool(
        lambda: service.update_document_taxonomy(
            document_id,
            request.resolved_updates(),
            tenant_id=tenant_id,
        )
    )
    return IndexedDocumentResponse(
        **asdict(doc),
        linked_document_ids=service.registry.linked_ids(doc.document_id),
    )


@router.post(
    "/documents/{document_id}/links",
    status_code=201,
    response_model=DocumentLinkResponse,
)
async def create_document_link(
    document_id: str,
    request: CreateDocumentLinkRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> DocumentLinkResponse:
    """Link ``document_id`` to ``request.target_document_id`` within the same tenant & application."""
    link = await run_in_threadpool(
        lambda: service.link_documents(
            document_id,
            request.target_document_id,
            request.relation_type,
            request.created_by,
            tenant_id=tenant_id,
        )
    )
    return DocumentLinkResponse(**asdict(link))


@router.get(
    "/documents/{document_id}/links",
    response_model=DocumentLinksOverviewResponse,
)
async def get_document_links(
    document_id: str,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> DocumentLinksOverviewResponse:
    """Inspect outgoing and incoming links for ``document_id``."""
    doc = service.registry.get(document_id, tenant_id=tenant_id)
    outgoing, incoming = service.registry.links_for(document_id, tenant_id=tenant_id)
    return DocumentLinksOverviewResponse(
        document_id=document_id,
        tenant_id=doc.tenant_id,
        application_id=doc.application_id,
        outgoing=[DocumentLinkResponse(**asdict(l)) for l in outgoing],
        incoming=[DocumentLinkResponse(**asdict(l)) for l in incoming],
        linked_document_ids=service.registry.linked_ids(document_id),
    )


@router.delete(
    "/documents/{document_id}/links/{link_id}",
    response_model=DocumentLinkResponse,
)
async def delete_document_link(
    document_id: str,
    link_id: str,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> DocumentLinkResponse:
    """Remove an admin document link and update vector payloads."""
    link = await run_in_threadpool(
        lambda: service.unlink_documents(document_id, link_id, tenant_id=tenant_id)
    )
    return DocumentLinkResponse(**asdict(link))


# ------------------------------------------------------------------ Event Listener & Folder Watcher
@router.post(
    "/events/webhook",
    status_code=202,
    response_model=IngestionEventResponse,
    summary="Receive file/folder events and trigger background ingestion",
)
async def receive_ingestion_webhook_event(
    request: IngestionWebhookEventRequest,
    background_tasks: BackgroundTasks,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> IngestionEventResponse:
    """Handle a real-time file/folder event and queue background ingestion."""
    import uuid

    service.registry.register_application(request.application_id, tenant_id=tenant_id)
    job_request = IngestionJobRequest(
        application_id=request.application_id,
        source_type="shared_path",
        provider=request.provider,
        shared_paths=request.paths,
        zone=request.zone,
    )
    job = service.jobs.create(
        "shared_path",
        application_id=request.application_id,
        tenant_id=tenant_id,
    )
    event = IngestionEvent(
        event_id=uuid.uuid4().hex[:16],
        event_type=request.event_type,
        application_id=request.application_id,
        provider=request.provider,
        paths=tuple(request.paths),
        zone=request.zone,
    )
    service.event_listener.record_event(event, job.job_id)
    background_tasks.add_task(
        run_ingestion_job, job, job_request, service, storage, tenant_id
    )
    return IngestionEventResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        application_id=event.application_id,
        provider=event.provider,
        paths=list(event.paths),
        zone=event.zone,
        received_at=event.received_at,
        job_id=job.job_id,
    )


@router.post(
    "/events/subscriptions",
    status_code=201,
    response_model=FolderWatchSubscriptionResponse,
    summary="Subscribe a shared folder to the Event Listener watcher",
)
async def create_folder_watch_subscription(
    request: FolderWatchSubscriptionRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> FolderWatchSubscriptionResponse:
    """Register a shared folder path to watch for newly added or modified files."""
    service.registry.register_application(request.application_id, tenant_id=tenant_id)
    sub = service.event_listener.add_subscription(
        application_id=request.application_id,
        provider=request.provider,
        shared_path=request.shared_path,
        zone=request.zone,
    )
    return FolderWatchSubscriptionResponse(**asdict(sub))


@router.get(
    "/events/subscriptions",
    response_model=list[FolderWatchSubscriptionResponse],
)
async def list_folder_watch_subscriptions(
    application_id: str | None = Query(default=None),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[FolderWatchSubscriptionResponse]:
    """List active folder-watch subscriptions."""
    return [
        FolderWatchSubscriptionResponse(**asdict(s))
        for s in service.event_listener.list_subscriptions(application_id=application_id)
    ]


@router.delete(
    "/events/subscriptions/{subscription_id}",
    response_model=FolderWatchSubscriptionResponse,
)
async def delete_folder_watch_subscription(
    subscription_id: str,
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> FolderWatchSubscriptionResponse:
    sub = service.event_listener.remove_subscription(subscription_id)
    return FolderWatchSubscriptionResponse(**asdict(sub))


@router.post(
    "/events/poll",
    response_model=list[IngestionEventResponse],
    summary="Poll watched folders and trigger ingestion events for new/changed files",
)
async def poll_watched_folders(
    background_tasks: BackgroundTasks,
    application_id: str | None = Query(default=None),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> list[IngestionEventResponse]:
    """Scan all watched folders, detect newly arrived or modified files, and queue background ingestion."""
    import hashlib
    import uuid

    triggered: list[IngestionEventResponse] = []
    subscriptions = service.event_listener.list_subscriptions(application_id=application_id)
    for sub in subscriptions:
        if not sub.enabled:
            continue
        scanner = resolve_folder_scanner(
            sub.provider,
            storage=storage,
        )
        discovered = await scanner.list_files([sub.shared_path], zone=sub.zone, limit=200)
        fingerprints: list[tuple[str, str]] = []
        for item in discovered:
            try:
                raw = await scanner.read_file(item)
                fp = hashlib.sha256(raw).hexdigest()[:16]
            except Exception:
                fp = item.file_key
            fingerprints.append((item.file_key, fp))

        new_keys = service.event_listener.detect_new_files(sub.subscription_id, fingerprints)
        if not new_keys:
            continue

        job_request = IngestionJobRequest(
            application_id=sub.application_id,
            source_type="shared_path",
            provider=sub.provider,  # type: ignore[arg-type]
            shared_paths=new_keys,
            zone=sub.zone,  # type: ignore[arg-type]
        )
        job = service.jobs.create(
            "shared_path",
            application_id=sub.application_id,
            tenant_id=tenant_id,
        )
        sub.last_job_id = job.job_id
        event = IngestionEvent(
            event_id=uuid.uuid4().hex[:16],
            event_type="folder.detected",
            application_id=sub.application_id,
            provider=sub.provider,
            paths=tuple(new_keys),
            zone=sub.zone,
        )
        service.event_listener.record_event(event, job.job_id)
        background_tasks.add_task(
            run_ingestion_job, job, job_request, service, storage, tenant_id
        )
        triggered.append(
            IngestionEventResponse(
                event_id=event.event_id,
                event_type=event.event_type,
                application_id=event.application_id,
                provider=event.provider,
                paths=list(event.paths),
                zone=event.zone,
                received_at=event.received_at,
                job_id=job.job_id,
            )
        )
    return triggered


@router.get("/events", response_model=list[IngestionEventResponse])
async def list_ingestion_events(
    application_id: str | None = Query(default=None),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> list[IngestionEventResponse]:
    """List recent events processed by the Event Listener."""
    return [
        IngestionEventResponse(
            event_id=ev.event_id,
            event_type=ev.event_type,
            application_id=ev.application_id,
            provider=ev.provider,
            paths=list(ev.paths),
            zone=ev.zone,
            received_at=ev.received_at,
            job_id=jid,
        )
        for ev, jid in service.event_listener.list_recent_events(application_id=application_id)
    ]


# ------------------------------------------------------------------ Google Cloud Pub/Sub Publisher & Subscriber
@router.post(
    "/events/pubsub/publish",
    status_code=202,
    response_model=PubSubPublishResponse,
    summary="Publish an ingestion event to Google Cloud Pub/Sub",
)
async def publish_ingestion_event_to_pubsub(
    request: IngestionWebhookEventRequest,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
) -> PubSubPublishResponse:
    """Publish a file/folder ingestion event to the configured Cloud Pub/Sub topic."""
    import uuid

    service.registry.register_application(request.application_id, tenant_id=tenant_id)
    event = IngestionEvent(
        event_id=uuid.uuid4().hex[:16],
        event_type=request.event_type,
        application_id=request.application_id,
        provider=request.provider,
        paths=tuple(request.paths),
        zone=request.zone,
    )
    msg_id = await run_in_threadpool(service.pubsub.publish, event)
    return PubSubPublishResponse(
        message_id=msg_id,
        event_id=event.event_id,
        application_id=event.application_id,
        provider=event.provider,
        paths=list(event.paths),
    )


@router.post(
    "/events/pubsub/push",
    status_code=202,
    response_model=IngestionEventResponse,
    summary="Receive Google Cloud Pub/Sub Push Subscription or GCS OBJECT_FINALIZE messages",
)
async def receive_pubsub_push_message(
    envelope: PubSubPushEnvelopeRequest,
    background_tasks: BackgroundTasks,
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> IngestionEventResponse:
    """Decode a Cloud Pub/Sub Push message (custom event or native GCS OBJECT_FINALIZE) and queue ingestion."""
    received = decode_pubsub_message(
        envelope.message,
        subscription=envelope.subscription,
    )
    ev = received.event
    service.registry.register_application(ev.application_id, tenant_id=tenant_id)
    job_request = IngestionJobRequest(
        application_id=ev.application_id,
        source_type="shared_path",
        provider=ev.provider,  # type: ignore[arg-type]
        shared_paths=list(ev.paths),
        zone=ev.zone,  # type: ignore[arg-type]
    )
    job = service.jobs.create(
        "shared_path",
        application_id=ev.application_id,
        tenant_id=tenant_id,
    )
    service.event_listener.record_event(ev, job.job_id)
    background_tasks.add_task(
        run_ingestion_job, job, job_request, service, storage, tenant_id
    )
    return IngestionEventResponse(
        event_id=ev.event_id,
        event_type=ev.event_type,
        application_id=ev.application_id,
        provider=ev.provider,
        paths=list(ev.paths),
        zone=ev.zone,
        received_at=ev.received_at,
        job_id=job.job_id,
        pubsub_message_id=received.message_id,
    )


@router.post(
    "/events/pubsub/pull",
    response_model=list[IngestionEventResponse],
    summary="Pull pending messages from Google Cloud Pub/Sub subscription and queue ingestion",
)
async def pull_pubsub_messages(
    background_tasks: BackgroundTasks,
    max_messages: int = Query(default=10, ge=1, le=100),
    tenant_id: str = Depends(get_tenant_id),
    service: IngestionService = Depends(get_ingestion_service_dependency),
    storage: StorageService = Depends(get_storage_service_dependency),
) -> list[IngestionEventResponse]:
    """Pull messages from the configured Pub/Sub subscription, queue background ingestion, and acknowledge."""
    messages = await run_in_threadpool(service.pubsub.pull, max_messages)
    if not messages:
        return []

    ack_ids: list[str] = []
    responses: list[IngestionEventResponse] = []
    for received in messages:
        ev = received.event
        service.registry.register_application(ev.application_id, tenant_id=tenant_id)
        job_request = IngestionJobRequest(
            application_id=ev.application_id,
            source_type="shared_path",
            provider=ev.provider,  # type: ignore[arg-type]
            shared_paths=list(ev.paths),
            zone=ev.zone,  # type: ignore[arg-type]
        )
        job = service.jobs.create(
            "shared_path",
            application_id=ev.application_id,
            tenant_id=tenant_id,
        )
        service.event_listener.record_event(ev, job.job_id)
        background_tasks.add_task(
            run_ingestion_job, job, job_request, service, storage, tenant_id
        )
        if received.ack_id:
            ack_ids.append(received.ack_id)
        responses.append(
            IngestionEventResponse(
                event_id=ev.event_id,
                event_type=ev.event_type,
                application_id=ev.application_id,
                provider=ev.provider,
                paths=list(ev.paths),
                zone=ev.zone,
                received_at=ev.received_at,
                job_id=job.job_id,
                pubsub_message_id=received.message_id,
            )
        )

    if ack_ids:
        await run_in_threadpool(service.pubsub.ack, ack_ids)
    return responses
