# Function-by-function technical references

These references describe the current implementation rather than the target architecture.
They follow the runtime path from HTTP entry points through ingestion and retrieval services
to the Admin Portal:

1. [Backend API functions](./backend-api-functions.md) — route handlers, tenant/application
   configuration, uploads, jobs, links, and event triggers.
2. [Ingestion pipeline functions](./ingestion-pipeline-functions.md) — document identity,
   parsing/indexing orchestration, job accounting, storage adapters, and factory functions.
3. [RAG retrieval functions](./rag-retrieval-functions.md) — query validation, retrieval,
   scoring, linked-document expansion, answer generation, and streaming.
4. [Admin Portal functions](./admin-portal-functions.md) — React pages/components, state
   actions, and the HTTP client.

Related high-level references: [architecture](../architecture/phase1-architecture.md),
[ingestion workflow](../diagrams/phase1-end-to-end-ingestion.md), and
[sequence diagrams](../diagrams/phase1-sequence-diagrams.md).
