"""Ingestion orchestration: structure-aware parse -> chunk -> batched embed -> index.

Supports:
- Multi-tenancy (``tenant_id``) and multi-application scoping (``application_id``: ``CPQ``, ``CustomerExperience``, etc.)
- Per-application configurable chunking, retrieval, and taxonomy facets (``ApplicationConfigRegistry``)
- Structure-aware chunking by headings/sections/slides/sheets for structured documents and
  industry-standard recursive overlap chunking for unstructured documents
- Large-file streaming / batched embedding & indexing (``embed_batch_size``, ``max_chunks_per_document``)
- Original image preservation (images inside DOCX/PPTX/XLSX/PDF or standalone image uploads are
  stored byte-for-byte unchanged in ``AssetStore`` and linked via ``image_uris`` on each chunk)
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from threading import Lock
from typing import Any, Mapping

from sdk.errors import BadRequestError

from app.core.tenancy import DEFAULT_TENANT_ID, validate_tenant_id
from app.services.ingestion.app_config import (
    ApplicationConfigRegistry,
    extract_taxonomy,
    normalize_taxonomy,
    taxonomy_header,
)
from app.services.ingestion.asset_store import AssetStore, LocalAssetStore, asset_key
from app.services.ingestion.embedder import Embedder
from app.services.ingestion.event_listener import IngestionEventListener
from app.services.ingestion.ocr import OcrProvider
from app.services.ingestion.parsers import normalise_whitespace
from app.services.ingestion.pubsub import InMemoryPubSubBroker, PubSubBroker
from app.services.ingestion.registry import (
    DEFAULT_APPLICATION_ID,
    DocumentLink,
    DocumentNotFoundError,
    DocumentRecord,
    DocumentRegistry,
    InMemoryDocumentRegistry,
    validate_application_id,
)
from app.services.ingestion.structure import ParsedDocument
from app.services.ingestion.structured_chunker import (
    Chunk,
    build_chunks,
    strategy_name,
    sub_strategy_name,
)
from app.services.ingestion.structured_parsers import (
    parse_structured,
    split_text_into_sections,
)
from app.services.ingestion.vector_store import VectorPoint, VectorStore

logger = logging.getLogger("app.ingestion")

_NAMESPACE = uuid.UUID("6f1f2c5e-3a64-4a53-9d0e-2b7c1f0e9a11")


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class IngestionJob:
    job_id: str
    source_type: str
    application_id: str = DEFAULT_APPLICATION_ID
    tenant_id: str = DEFAULT_TENANT_ID
    status: JobStatus = JobStatus.PENDING
    files_discovered: int = 0
    files_processed: int = 0
    files_succeeded: int = 0
    files_failed: int = 0
    processed_files: list[str] = field(default_factory=list)
    documents_total: int = 0
    documents_indexed: int = 0
    documents_skipped: int = 0
    chunks_indexed: int = 0
    errors: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None


class JobStore:
    def __init__(self, state_store: Any | None = None) -> None:
        self._lock = Lock()
        self._jobs: dict[str, IngestionJob] = {}
        self._state_store = state_store

    def create(
        self,
        source_type: str,
        application_id: str = DEFAULT_APPLICATION_ID,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> IngestionJob:
        clean_app = validate_application_id(application_id)
        clean_tenant = validate_tenant_id(tenant_id)
        job = IngestionJob(
            job_id=uuid.uuid4().hex,
            source_type=source_type,
            application_id=clean_app,
            tenant_id=clean_tenant,
        )
        with self._lock:
            self._jobs[job.job_id] = job
        if self._state_store is not None:
            self._state_store.save_job(job)
        return job

    def save(self, job: IngestionJob) -> None:
        with self._lock:
            self._jobs[job.job_id] = job
        if self._state_store is not None:
            self._state_store.save_job(job)

    def get(self, job_id: str, *, tenant_id: str | None = None) -> IngestionJob | None:
        with self._lock:
            cached = self._jobs.get(job_id)
        if cached is not None:
            if tenant_id is not None and cached.tenant_id != tenant_id:
                return None
            return cached
        if self._state_store is not None:
            loaded = self._state_store.load_job(job_id)
            if loaded is not None:
                if tenant_id is not None and loaded.tenant_id != tenant_id:
                    return None
                with self._lock:
                    self._jobs[job_id] = loaded
                return loaded
        return None

    def list_jobs(
        self,
        application_id: str | None = None,
        *,
        tenant_id: str | None = None,
    ) -> list[IngestionJob]:
        if self._state_store is not None:
            return self._state_store.load_jobs(application_id=application_id, tenant_id=tenant_id)
        clean_app = validate_application_id(application_id) if application_id else None
        with self._lock:
            jobs = [
                j
                for j in self._jobs.values()
                if (tenant_id is None or j.tenant_id == tenant_id)
                and (clean_app is None or j.application_id == clean_app)
            ]
            return sorted(jobs, key=lambda j: j.created_at, reverse=True)


@dataclass(frozen=True)
class DocumentResult:
    doc_id: str
    chunks: int
    skipped: bool = False
    document_id: str = ""
    application_id: str = DEFAULT_APPLICATION_ID
    tenant_id: str = DEFAULT_TENANT_ID
    taxonomy: dict[str, Any] = field(default_factory=dict)
    image_uris: list[str] = field(default_factory=list)
    structured: bool = False
    chunking_strategy: str = ""


def document_id_for(
    source: str,
    application_id: str = DEFAULT_APPLICATION_ID,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> str:
    """Stable id for a document scoped by ``(tenant_id, application_id)``."""
    clean_app = validate_application_id(application_id)
    clean_tenant = validate_tenant_id(tenant_id)
    if clean_tenant == DEFAULT_TENANT_ID and clean_app == DEFAULT_APPLICATION_ID:
        key = source
    elif clean_tenant == DEFAULT_TENANT_ID:
        key = f"{clean_app}::{source}"
    else:
        key = f"{clean_tenant}::{clean_app}::{source}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def content_doc_id(
    source: str,
    text: str,
    application_id: str = DEFAULT_APPLICATION_ID,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return f"{document_id_for(source, application_id, tenant_id)}-{digest}"


class IngestionService:
    def __init__(
        self,
        *,
        embedder: Embedder,
        vector_store: VectorStore,
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        ocr: OcrProvider | None = None,
        registry: DocumentRegistry | None = None,
        pubsub: PubSubBroker | None = None,
        state_store: Any | None = None,
        app_configs: ApplicationConfigRegistry | None = None,
        asset_store: AssetStore | None = None,
        embed_batch_size: int = 64,
        max_document_bytes: int = 100 * 1024 * 1024,
        max_chunks_per_document: int = 20000,
        caption_embedded_images: bool = False,
    ) -> None:
        self._embedder = embedder
        self._store = vector_store
        self._ocr = ocr
        self._state_store = state_store
        self.registry: DocumentRegistry = registry or state_store or InMemoryDocumentRegistry()
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self.app_configs = app_configs or ApplicationConfigRegistry(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            state_store=state_store,
        )
        self.asset_store: AssetStore = asset_store or LocalAssetStore(
            tempfile.mkdtemp(prefix="rag_assets_")
        )
        self._embed_batch_size = max(1, embed_batch_size)
        self._max_document_bytes = max_document_bytes
        self._max_chunks_per_document = max_chunks_per_document
        self._caption_embedded_images = caption_embedded_images
        self.jobs = JobStore(state_store=state_store)
        self.event_listener = IngestionEventListener()
        self.pubsub: PubSubBroker = pubsub or InMemoryPubSubBroker()
        self._indexed_docs: set[str] = set()
        self._lock = Lock()

    def _is_version_indexed(self, doc_id: str) -> bool:
        with self._lock:
            if doc_id in self._indexed_docs:
                return True
        if self._state_store is not None and hasattr(self._state_store, "has_indexed_version"):
            if self._state_store.has_indexed_version(doc_id):
                with self._lock:
                    self._indexed_docs.add(doc_id)
                return True
        return False

    def _is_registered(self, document_id: str, tenant_id: str) -> bool:
        try:
            self.registry.get(document_id, tenant_id=tenant_id)
            return True
        except DocumentNotFoundError:
            return False

    def _index_parsed_document(
        self,
        parsed: ParsedDocument,
        *,
        source: str,
        filename: str,
        application_id: str,
        tenant_id: str,
        metadata: Mapping[str, Any] | None = None,
        taxonomy: Mapping[str, Any] | None = None,
    ) -> DocumentResult:
        clean_app = validate_application_id(application_id)
        clean_tenant = validate_tenant_id(tenant_id)
        app_cfg = self.app_configs.get(clean_app, tenant_id=clean_tenant)

        full_text = normalise_whitespace(parsed.full_text())
        image_fingerprint = ",".join(img.sha256[:16] for img in parsed.images)
        version_Basis = f"{full_text}\n#images:{image_fingerprint}" if image_fingerprint else full_text
        doc_id = content_doc_id(source, version_Basis, clean_app, clean_tenant)
        document_id = document_id_for(source, clean_app, clean_tenant)

        previous_version_id = None
        try:
            previous_version_id = self.registry.get(
                document_id, tenant_id=clean_tenant
            ).version_id
        except DocumentNotFoundError:
            pass

        if self._is_version_indexed(doc_id):
            return DocumentResult(
                doc_id,
                0,
                skipped=True,
                document_id=document_id,
                application_id=clean_app,
                tenant_id=clean_tenant,
            )

        resolved_taxonomy = extract_taxonomy(
            app_cfg,
            explicit=taxonomy,
            relative_path=filename or source,
            text=full_text,
        )
        header_str = taxonomy_header(resolved_taxonomy) if app_cfg.prepend_taxonomy_header else ""

        # Store every unique image byte-for-byte unchanged in AssetStore (deduplicate repeated page icons by sha256)
        stored_image_uris: list[str] = []
        sha_to_uri: dict[str, str] = {}
        for img in parsed.images:
            uri = sha_to_uri.get(img.sha256)
            if uri is None:
                key = asset_key(clean_tenant, clean_app, document_id, img.sha256, img.name)
                uri = self.asset_store.put(key=key, data=img.data, mime_type=img.mime_type)
                sha_to_uri[img.sha256] = uri
            stored_image_uris.append(uri)

        chunks_list: list[Chunk] = []
        for ch in build_chunks(
            parsed,
            chunk_size=app_cfg.chunk_size,
            chunk_overlap=app_cfg.chunk_overlap,
            header_prefix=header_str,
        ):
            chunks_list.append(ch)
            if len(chunks_list) >= self._max_chunks_per_document:
                logger.warning(
                    "Truncated document %s at max_chunks_per_document=%d",
                    source,
                    self._max_chunks_per_document,
                )
                break

        if not chunks_list:
            return DocumentResult(
                doc_id,
                0,
                skipped=True,
                document_id=document_id,
                application_id=clean_app,
                tenant_id=clean_tenant,
            )

        self._store.ensure_collection(self._embedder.dimensions)
        if hasattr(self._store, "ensure_facet_indexes"):
            self._store.ensure_facet_indexes(app_cfg.facet_keys())

        base_meta = dict(metadata or {})
        linked = (
            self.registry.linked_ids(document_id)
            if self._is_registered(document_id, clean_tenant)
            else []
        )
        strat = strategy_name(parsed)
        sub_strat = sub_strategy_name(parsed)
        total_chunks = len(chunks_list)
        if hasattr(self._store, "collection_for_tenant"):
            tenant_vec_collection = self._store.collection_for_tenant(clean_tenant)
        else:
            tenant_vec_collection = getattr(self._store, "collection", f"rag_chunks_{clean_tenant}")

        # Batched embedding + upsert so large documents never spike memory
        for batch_start in range(0, total_chunks, self._embed_batch_size):
            batch_chunks = chunks_list[batch_start : batch_start + self._embed_batch_size]
            vectors = self._embedder.embed_documents([c.embed_text for c in batch_chunks])
            points: list[VectorPoint] = []
            for offset, (chunk_obj, vec) in enumerate(zip(batch_chunks, vectors)):
                idx = batch_start + offset
                chunk_images = [
                    stored_image_uris[i]
                    for i in chunk_obj.image_indexes
                    if 0 <= i < len(stored_image_uris)
                ]
                points.append(
                    VectorPoint(
                        id=str(uuid.uuid5(_NAMESPACE, f"{doc_id}:{idx}")),
                        vector=vec,
                        payload={
                            **base_meta,
                            **resolved_taxonomy,
                            "tenant_id": clean_tenant,
                            "tenant_name": app_cfg.tenant_name,
                            "vector_db_collection": tenant_vec_collection,
                            "application_id": clean_app,
                            "doc_id": doc_id,
                            "document_id": document_id,
                            "linked_document_ids": linked,
                            "source": source,
                            "chunk_index": idx,
                            "chunk_count": total_chunks,
                            "text": chunk_obj.text,
                            "heading_path": list(chunk_obj.heading_path),
                            "heading": chunk_obj.heading,
                            "section": chunk_obj.section,
                            "subsection": chunk_obj.subsection,
                            "page": chunk_obj.page,
                            "image_uris": chunk_images,
                            "structured": parsed.structured,
                            "data_classification": "structured" if parsed.structured else "unstructured",
                            "chunking_strategy": strat,
                            "chunking_sub_strategy": sub_strat,
                            "chunk_type": chunk_obj.chunk_type,
                            "entity_key": chunk_obj.entity_key,
                            "table_columns": list(chunk_obj.table_columns),
                            "row_count": chunk_obj.row_count,
                            "parent_chunk_id": chunk_obj.parent_chunk_id,
                            "parent_text": chunk_obj.parent_text,
                            "contextual_header": chunk_obj.contextual_header,
                            "layout_type": chunk_obj.layout_type,
                        },
                    )
                )
            self._store.upsert(points)

        self.registry.register(
            DocumentRecord(
                document_id=document_id,
                source=source,
                filename=filename or source.rsplit("/", 1)[-1],
                version_id=doc_id,
                chunk_count=total_chunks,
                application_id=clean_app,
                tenant_id=clean_tenant,
                taxonomy=resolved_taxonomy,
                image_count=len(set(stored_image_uris)),
                structured=parsed.structured,
                chunking_strategy=strat,
            )
        )
        if previous_version_id and previous_version_id != doc_id:
            self._store.delete_document(previous_version_id)
        with self._lock:
            self._indexed_docs.add(doc_id)
        unique_image_uris = list(dict.fromkeys(stored_image_uris))
        logger.info(
            "Indexed document -- tenant=%s app=%s source=%s strategy=%s chunks=%d images=%d",
            clean_tenant,
            clean_app,
            source,
            strat,
            total_chunks,
            len(unique_image_uris),
        )
        return DocumentResult(
            doc_id=doc_id,
            chunks=total_chunks,
            skipped=False,
            document_id=document_id,
            application_id=clean_app,
            tenant_id=clean_tenant,
            taxonomy=resolved_taxonomy,
            image_uris=unique_image_uris,
            structured=parsed.structured,
            chunking_strategy=strat,
        )

    def ingest_text(
        self,
        text: str,
        *,
        source: str,
        metadata: Mapping[str, Any] | None = None,
        filename: str = "",
        application_id: str = DEFAULT_APPLICATION_ID,
        tenant_id: str = DEFAULT_TENANT_ID,
        taxonomy: Mapping[str, Any] | None = None,
    ) -> DocumentResult:
        """Index plain or markdown text using structure detection (headings vs overlap)."""
        clean = normalise_whitespace(text)
        if not clean:
            clean_app = validate_application_id(application_id)
            clean_tenant = validate_tenant_id(tenant_id)
            doc_id = content_doc_id(source, "", clean_app, clean_tenant)
            return DocumentResult(
                doc_id,
                0,
                skipped=True,
                document_id=document_id_for(source, clean_app, clean_tenant),
                application_id=clean_app,
                tenant_id=clean_tenant,
            )
        is_md = filename.lower().endswith((".md", ".markdown")) or clean.lstrip().startswith("#")
        sections, heading_count = split_text_into_sections(
            clean,
            markdown=is_md,
            min_headings=2 if is_md else 3,
        )
        parsed = ParsedDocument(
            sections=sections,
            images=[],
            structured=heading_count >= (1 if is_md else 3),
            source_format="markdown" if is_md else "text",
        )
        return self._index_parsed_document(
            parsed,
            source=source,
            filename=filename,
            application_id=application_id,
            tenant_id=tenant_id,
            metadata=metadata,
            taxonomy=taxonomy,
        )

    def ingest_bytes(
        self,
        data: bytes,
        *,
        filename: str,
        source: str,
        metadata: Mapping[str, Any] | None = None,
        application_id: str = DEFAULT_APPLICATION_ID,
        tenant_id: str = DEFAULT_TENANT_ID,
        taxonomy: Mapping[str, Any] | None = None,
    ) -> DocumentResult:
        if len(data) > self._max_document_bytes:
            raise BadRequestError(
                f"Document size {len(data)} exceeds max_document_bytes={self._max_document_bytes}",
                public_message="Document exceeds maximum allowed file size",
            )
        clean_app = validate_application_id(application_id)
        clean_tenant = validate_tenant_id(tenant_id)
        app_cfg = self.app_configs.get(clean_app, tenant_id=clean_tenant)
        if filename and "." in filename and not app_cfg.is_extension_allowed(filename):
            ext = "." + filename.lower().rsplit(".", 1)[-1]
            raise BadRequestError(
                f"File type {ext!r} is not in allowed_types for tenant={clean_tenant!r} app={clean_app!r}",
                public_message=(
                    f"File type '{ext}' is not allowed for tenant '{clean_tenant}' "
                    f"(allowed: {', '.join(app_cfg.allowed_types)})"
                ),
            )
        # Step 1: Inspect uploaded file to determine whether it is structured or unstructured
        # - Structured: split by headings, sections, sub-sections (or slides/sheets/keys)
        # - Unstructured: split with recursive paragraph -> line -> sentence -> word sliding-window overlap
        parsed = parse_structured(
            data,
            filename,
            self._ocr,
            caption_images=self._caption_embedded_images,
        )
        return self._index_parsed_document(
            parsed,
            source=source,
            filename=filename,
            application_id=clean_app,
            tenant_id=clean_tenant,
            metadata=metadata,
            taxonomy=taxonomy,
        )

    # ------------------------------------------------------------------ admin links & taxonomy
    def _sync_links(self, document_id: str) -> None:
        self._store.set_links(document_id, self.registry.linked_ids(document_id))

    def link_documents(
        self,
        source_id: str,
        target_id: str,
        relation_type: str,
        created_by: str = "",
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> DocumentLink:
        clean_tenant = validate_tenant_id(tenant_id)
        link = self.registry.add_link(
            source_id, target_id, relation_type, created_by, tenant_id=clean_tenant
        )
        self._sync_links(source_id)
        self._sync_links(target_id)
        logger.info(
            "Linked documents -- tenant=%s %s -[%s]-> %s by=%s",
            clean_tenant,
            source_id,
            relation_type,
            target_id,
            created_by or "-",
        )
        return link

    def unlink_documents(
        self,
        document_id: str,
        link_id: str,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> DocumentLink:
        clean_tenant = validate_tenant_id(tenant_id)
        link = self.registry.remove_link(document_id, link_id, tenant_id=clean_tenant)
        self._sync_links(link.source_document_id)
        self._sync_links(link.target_document_id)
        logger.info("Unlinked documents -- tenant=%s link_id=%s", clean_tenant, link_id)
        return link

    def update_document_taxonomy(
        self,
        document_id: str,
        taxonomy_updates: Mapping[str, Any],
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
    ) -> DocumentRecord:
        """Update taxonomy facets on an indexed document without re-embedding."""
        clean_tenant = validate_tenant_id(tenant_id)
        doc = self.registry.get(document_id, tenant_id=clean_tenant)
        app_cfg = self.app_configs.get(doc.application_id, tenant_id=clean_tenant)
        normalized = normalize_taxonomy(app_cfg, taxonomy_updates)
        merged = {**doc.taxonomy, **normalized}
        updated_doc = self.registry.update_taxonomy(document_id, merged, tenant_id=clean_tenant)
        if hasattr(self._store, "set_taxonomy"):
            self._store.set_taxonomy(document_id, merged)
        return updated_doc

    def record_result(
        self,
        job: IngestionJob,
        result: DocumentResult,
        *,
        file_path: str = "",
    ) -> None:
        job.documents_total += 1
        job.files_processed += 1
        job.files_succeeded += 1
        if file_path:
            job.processed_files.append(file_path)
        if result.skipped:
            job.documents_skipped += 1
        else:
            job.documents_indexed += 1
            job.chunks_indexed += result.chunks
        self.jobs.save(job)

    def record_error(self, job: IngestionJob, source: str, exc: Exception) -> None:
        job.documents_total += 1
        job.files_processed += 1
        job.files_failed += 1
        job.errors.append(f"{source}: {type(exc).__name__}")
        self.jobs.save(job)
        logger.error("Ingestion failed for %s: %s", source, exc)

    def finish(self, job: IngestionJob) -> None:
        job.status = (
            JobStatus.FAILED
            if job.errors and job.documents_indexed == 0 and job.documents_skipped == 0
            else JobStatus.COMPLETED
        )
        job.finished_at = datetime.now(timezone.utc).isoformat()
        self.jobs.save(job)

    def close(self) -> None:
        self._store.close()
        if self._state_store is not None and hasattr(self._state_store, "close"):
            self._state_store.close()
