# Phase 1: Technical Architecture

**Parent Index:** [phase1.md](../phase1.md)

---

## 1. Technical Architecture Diagram

### Diagram 1: Phase 1 Enterprise RAG Ingestion & Linking Technical Architecture

```mermaid
flowchart TB
    subgraph Producers["1. Client Portals & Event Producers"]
        AdminUI["Admin Portal UI<br/>(portals/admin-portal)"]
        UploadAPI["File Upload APIs<br/>(POST /ingestion/upload or /documents/upload)"]
        GCPPubSub["Google Cloud Pub/Sub<br/>(Topic: rag-ingestion-events<br/>& GCS OBJECT_FINALIZE)"]
        FolderWatcher["Shared Folder Watcher<br/>(Subscriptions & Delta Poll)"]
    end

    subgraph Sources["2. Enterprise Document & Folder Sources"]
        FS["Shared Filesystem Folders<br/>(SHARED_FOLDERS_ROOT)"]
        GCS["Google Cloud Storage<br/>(GCS Document Bucket)"]
    end

    subgraph Gateway["3. FastAPI Security & Routing Layer (backend/app/api/ingestion)"]
        AuthRate["API-Key Auth + Rate Limiter<br/>+ X-Request-ID Middleware"]
        IngestRouter["Ingestion & Admin Router<br/>(/ingestion/jobs, /shared-paths,<br/>/applications, /documents, /events)"]
    end

    subgraph Core["4. Ingestion & Event Orchestration Layer (backend/app/services/ingestion)"]
        EventBus["IngestionEventListener<br/>& GcpPubSubBroker"]
        Scanner["Generic FolderScanner<br/>(folder_scanner.py)"]
        Parser["Structure-Aware Parser<br/>(structured_parsers.py + parsers.py)"]
        OCR["VertexGeminiOcr<br/>(ocr.py: Images & Scanned PDFs)"]
        Chunker["Structure-Aware / Recursive Chunker<br/>(structured_chunker.py)"]
        Embedder["VertexEmbedder / HashEmbedder"]
        Service["IngestionService Orchestrator<br/>(service.py)"]
    end

    subgraph Storage["5. Persistent State & Vector Storage Layer"]
        StateDB[("SqliteIngestionStateStore (WAL)<br/>(state_store.py)<br/>- Tenant-scoped apps, configs, jobs<br/>- Documents, versions, taxonomy & links")]
        VectorDB[("MultiTenantVectorStoreRouter<br/>(vector_store.py)<br/>- Firestore / Qdrant / in-memory<br/>- Tenant-specific collection routing<br/>- Chunk, taxonomy, image & link payloads")]
        Assets[("AssetStore<br/>(local or GCS)<br/>Original image bytes")]
    end

    subgraph Retrieval["6. Tenant-Scoped Retrieval"]
        RagAPI["RAG API<br/>(/rag/query, /rag/query/stream)"]
        QuerySvc["RagQueryService<br/>Facet filters, scoring,<br/>linked-document expansion"]
        Generator["Extractive or Vertex Gemini<br/>Answer + citations"]
    end

    AdminUI --> AuthRate
    UploadAPI --> AuthRate
    GCPPubSub --> AuthRate
    FolderWatcher --> AuthRate
    AuthRate --> IngestRouter
    IngestRouter --> EventBus
    IngestRouter --> Service
    EventBus --> Service
    Service --> Scanner
    Scanner --> FS
    Scanner --> GCS
    Service --> Parser
    Parser --> OCR
    Service --> Chunker
    Service --> Embedder
    Service --> StateDB
    Service --> VectorDB
    Service --> Assets
    AdminUI --> RagAPI
    RagAPI --> QuerySvc
    QuerySvc --> VectorDB
    QuerySvc --> StateDB
    QuerySvc --> Generator
```

---

## 2. Backend Components (`backend/app/services/ingestion/`)

| File | Responsibility |
|---|---|
| [parsers.py](../../backend/app/services/ingestion/parsers.py) | Extracts text from supported unstructured formats |
| [structured_parsers.py](../../backend/app/services/ingestion/structured_parsers.py) | Parses document layout and structure for headings, tables, slides, and sheets |
| [ocr.py](../../backend/app/services/ingestion/ocr.py) | OCR provider protocol and Vertex Gemini implementation |
| [structured_chunker.py](../../backend/app/services/ingestion/structured_chunker.py) | Builds document-aware chunks with section and layout metadata |
| [embedder.py](../../backend/app/services/ingestion/embedder.py) | Hash-based local embedder and Vertex AI embedder |
| [vector_store.py](../../backend/app/services/ingestion/vector_store.py) | In-memory, Firestore, and Qdrant vector store adapters plus tenant routing |
| [folder_scanner.py](../../backend/app/services/ingestion/folder_scanner.py) | Filesystem and GCS source scanning and provider selection |
| [event_listener.py](../../backend/app/services/ingestion/event_listener.py) | Ingestion event recording and watched-folder change detection |
| [pubsub.py](../../backend/app/services/ingestion/pubsub.py) | In-memory and Google Cloud Pub/Sub brokers and message decoding |
| [state_store.py](../../backend/app/services/ingestion/state_store.py) | SQLite persistence for tenants, applications, jobs, documents, links, and configuration |
| [registry.py](../../backend/app/services/ingestion/registry.py) | Document/application records, identity validation, and link interfaces |
| [service.py](../../backend/app/services/ingestion/service.py) | Tenant-scoped parsing, chunking, embedding, indexing, job accounting, and document links |
| [factory.py](../../backend/app/services/ingestion/factory.py) | Configures ingestion adapters and service from application settings |

- **API Router:** [ingestion.py](../../backend/app/api/ingestion/ingestion.py)
- **Request/Response Models:** [ingestion.py](../../backend/app/models/request/ingestion.py)

---

## 3. Admin Portal UI Architecture (`portals/admin-portal/`)

| File | Responsibility |
|---|---|
| [ApplicationSelector.jsx](../../portals/admin-portal/src/components/ApplicationSelector.jsx) | Switch active application or register one |
| [DirectFileUploadPanel.jsx](../../portals/admin-portal/src/components/DirectFileUploadPanel.jsx) | Upload a file with language, product, skill, and taxonomy metadata |
| [SharedFolderIngestionForm.jsx](../../portals/admin-portal/src/components/SharedFolderIngestionForm.jsx) | Configure and launch a shared-path ingestion job |
| [JobsTrackerTable.jsx](../../portals/admin-portal/src/components/JobsTrackerTable.jsx) | Display ingestion job progress and errors |
| [DocumentLinker.jsx](../../portals/admin-portal/src/components/DocumentLinker.jsx) | Manage document dependency links |
| [RagQueryPlayground.jsx](../../portals/admin-portal/src/components/RagQueryPlayground.jsx) | Run tenant/application-scoped RAG queries |
| [ingestionApi.js](../../portals/admin-portal/src/services/ingestionApi.js) | REST client for ingestion and RAG endpoints |
| [useIngestionAdmin.js](../../portals/admin-portal/src/hooks/useIngestionAdmin.js) | Admin Portal state, periodic refresh, and user actions |

---

## 4. Supported Document Formats

| Type | Extensions | Extraction Method |
|---|---|---|
| Text & Config | `.txt .md .markdown .log .rst .ini .cfg .yaml .yml .toml .tex` | UTF-8 / UTF-16 / CP1252 decoding + whitespace normalization |
| Tabular | `.csv .tsv` | Delimiter auto-detection; each row formatted as `header: value \| header: value` |
| Structured | `.json .jsonl .ndjson .xml` | Structured text normalization |
| Web / Email / RTF | `.html .htm .eml .rtf` | Script/style stripping, email header + body extraction, RTF control stripping |
| Office | `.docx .pptx .xlsx` | Pure standard-library XML extraction per paragraph, slide, or worksheet |
| PDF | `.pdf` | `pypdf` digital text extraction with automatic fallback to `VertexGeminiOcr` for scanned PDFs |
| Images | `.png .jpg .jpeg .webp .gif .bmp .tif .tiff .heic` | Multimodal OCR via `VertexGeminiOcr` (`OCR_PROVIDER=vertex`) |

---

## 5. Storage & Vector Payload Schema

### A. Vector Point Payload
Each indexed chunk carries tenant/application scope, retrieval metadata, and the text/vector:
```json
{
  "tenant_id": "technical",
  "application_id": "CPQ",
  "doc_id": "a1b2c3d4e5f60718-9f8e7d6c5b4a3210...",
  "document_id": "a1b2c3d4e5f60718",
  "linked_document_ids": ["f0e1d2c3b4a59687"],
  "source": "shared_path://filesystem/cpq/2026/pricing_policy.txt",
  "source_type": "shared_path",
  "provider": "filesystem",
  "shared_path": "cpq/2026",
  "object_key": "cpq/2026/pricing_policy.txt",
  "zone": "raw",
  "chunk_index": 0,
  "chunk_count": 3,
  "heading_path": ["Pricing", "Discount Rules"],
  "taxonomy": {"brand": "acme", "series": "x500"},
  "image_uris": [],
  "text": "Enterprise CPQ discount tier requires VP approval..."
}
```

### B. SQLite WAL Persistent Tables (`SqliteIngestionStateStore`)
Tables are tenant-scoped; application configuration is persisted separately:
- `applications` (`tenant_id`, `application_id`, `name`, `description`, `created_at`)
- `documents` (`tenant_id`, `application_id`, `document_id`, `source`, `filename`, `version_id`, `chunk_count`, `taxonomy_json`, `indexed_at`)
- `document_links` (`tenant_id`, `application_id`, `source_document_id`, `target_document_id`, `relation_type`, `created_by`, `created_at`)
- `ingestion_jobs` (`tenant_id`, `application_id`, `job_id`, `source_type`, `status`, file/document/chunk counters, `errors_json`, timestamps)
- `application_configs` (`tenant_id`, `application_id`, `config_json`, `updated_at`)
