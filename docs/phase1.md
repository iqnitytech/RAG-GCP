# Phase 1: Enterprise Multi-Application Document Ingestion, Event Listener & Document Dependency Pipeline

**Status:** Implemented in the backend. Run the current backend and SDK suites using the commands in the [local verification guide](./build-and-run/phase1-local-run.md).

---

## Phase 1 Documentation Split Index

Phase 1 documentation is organized into the architecture, diagrams, and build/run folders:

1. **[Technical Architecture (`phase1-architecture.md`)](./architecture/phase1-architecture.md)**
   - **Diagram 1:** Current ingestion and tenant-scoped retrieval architecture (6-layer Mermaid diagram)
   - Backend Components table (`backend/app/services/ingestion/`)
   - Admin Portal UI Architecture (`portals/admin-portal/`)
   - Supported formats and structure-aware parsing/OCR
   - Tenant-scoped SQLite state and vector-store routing

2. **[End-to-End Document Ingestion & Linking Workflow (`phase1-end-to-end-ingestion.md`)](./diagrams/phase1-end-to-end-ingestion.md)**
   - **Diagram 2:** Phase 1 End-to-End Document Ingestion & Progress Tracking Workflow
   - Tenant/application scoping, filesystem/GCS discovery, fault isolation, OCR fallback, content deduplication, adaptive chunking, vector upsert, and progress counters
   - Event-Driven Ingestion (Google Cloud Pub/Sub Push `OBJECT_FINALIZE`, Pull Subscriber, and Shared-Folder Watcher)
   - Admin Portal Document Dependency Linking & Cycle Detection rules

3. **[Sequence Diagrams (`phase1-sequence-diagrams.md`)](./diagrams/phase1-sequence-diagrams.md)**
   - **Sequence Diagram 1:** Shared Folder & Background Ingestion Flow
   - **Sequence Diagram 2:** Google Cloud Pub/Sub Push (`OBJECT_FINALIZE`) & Pull Subscriber Flow
   - **Sequence Diagram 3:** Admin Portal Document Dependency Linking & Vector Payload Sync
   - **Sequence Diagram 4:** Shared Folder Watcher Subscription & Delta Polling Flow

4. **[Local Run & End-to-End Verification Guide (`phase1-local-run.md`)](./build-and-run/phase1-local-run.md)**
   - Virtual environment activation & `pip install` commands
   - Environment configuration reference (`backend/.env.local`)
   - Uvicorn Backend & Admin Portal UI startup commands
   - Step-by-step PowerShell walkthrough (`CPQ` & `CustomerExperience` shared-folder ingestion, job tracking, document linking, and Pub/Sub publish/pull)
   - Automated `pytest` verification commands

5. **[Function-by-function technical references](./technical/README.md)**
   - Backend API route handlers and job lifecycle
   - Ingestion pipeline and adapters
   - RAG retrieval, scoring, citations, and generation
   - Admin Portal state, handlers, and API client
