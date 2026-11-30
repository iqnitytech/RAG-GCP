# Ingestion pipeline functions

The ingestion API delegates document work to `IngestionService`. Runtime construction and
the main indexing path are in [`service.py`](../../backend/app/services/ingestion/service.py);
the service is assembled from configuration by [`factory.py`](../../backend/app/services/ingestion/factory.py).

## Identity and job functions

| Function / method | Purpose, inputs, and effects |
|---|---|
| `document_id_for(source, application_id, tenant_id)` | Produces a stable SHA-256-derived document ID. Tenant and application identifiers are validated and included in the hash scope, except for the default tenant/application compatibility case. |
| `content_doc_id(source, text, application_id, tenant_id)` | Adds a digest of normalized content to the stable document ID. Content changes produce a new version ID while preserving document identity. |
| `JobStore.create(source_type, application_id, tenant_id)` | Validates tenant/application identifiers, generates a job ID, caches the job, and persists it when a state store is configured. |
| `JobStore.save(job)` | Updates the in-memory job cache and persists the current counters/status if the SQLite state store exists. |
| `JobStore.get(job_id, tenant_id)` | Reads cache first, then persistent state. Returns `None` when absent or when the optional tenant filter does not match. |
| `JobStore.list_jobs(application_id, tenant_id)` | Reads persisted jobs when available; otherwise filters the in-memory set and sorts newest first. |

## `IngestionService` functions

| Function / method | Purpose, inputs, and effects |
|---|---|
| `IngestionService.__init__(...)` | Injects embedder/vector store and optional OCR, registry/state store, config registry, asset store, and Pub/Sub broker. Applies chunk, batch, byte, and chunk-count limits; creates job and event helpers. |
| `_is_version_indexed(doc_id)` | Checks the local cache, then the state store's version lookup when present; caches persistent hits to avoid duplicate indexing. |
| `_is_registered(document_id, tenant_id)` | Tests tenant-scoped document registration and returns false only for `DocumentNotFoundError`. |
| `_index_parsed_document(parsed, source, filename, application_id, tenant_id, metadata, taxonomy)` | Core indexing operation. Resolves config and taxonomy, includes image digests in version identity, skips identical indexed versions, and replaces the previous vector points when changed content is registered for the same stable document ID. Preserves images, creates chunks, embeds/upserts bounded batches, and registers the current version. |
| `ingest_text(text, source, filename, ...)` | Normalizes text, returns a skipped result for empty content, detects Markdown/heading structure, creates a `ParsedDocument`, then delegates to `_index_parsed_document`. |
| `ingest_bytes(data, filename, source, ...)` | Enforces byte limit and tenant/application allowed extensions, parses format/layout and embedded images, then delegates to `_index_parsed_document`. |
| `_sync_links(document_id)` | Writes the current registry link IDs into all vector points for a document. |
| `link_documents(source_id, target_id, relation_type, created_by, tenant_id)` | Creates a validated registry relationship, syncs vector link payloads for both endpoints, logs the operation, and returns the link record. |
| `unlink_documents(document_id, link_id, tenant_id)` | Removes a link, synchronizes both endpoint payloads, and returns the removed record. |
| `update_document_taxonomy(document_id, taxonomy_updates, tenant_id)` | Loads the document and its app config, normalizes/merges taxonomy, updates the registry and vector payloads; embeddings are unchanged. |
| `record_result(job, result, file_path)` | Increments processed/succeeded and document counters, records the path, updates indexed/skipped/chunk counts, and persists the job. |
| `record_error(job, source, exc)` | Increments processed/failed counts, records a source plus exception type, persists the job, and emits an error log. |
| `finish(job)` | Marks the job failed only when it has errors and indexed/skipped no documents; otherwise marks it completed. Sets finish time and persists it. |
| `close()` | Closes the vector store and then the optional persistent state store. |

## Construction and provider selection

| Function | Location | Behavior |
|---|---|---|
| `build_embedder(settings)` | `factory.py` | Selects the configured embedding implementation and its model/dimension settings. |
| `build_vector_store(settings)` | `factory.py` | Constructs the configured vector adapter, including tenant-aware routing where configured. |
| `build_ocr(settings)` | `factory.py` | Returns the configured OCR provider or `None` when OCR is disabled. |
| `build_pubsub(settings)` | `factory.py` | Selects in-memory or GCP Pub/Sub broker from settings. |
| `build_asset_store(settings)` | `factory.py` | Selects local or GCS image-asset persistence. |
| `create_ingestion_service(settings)` | `factory.py` | Assembles state/config stores and adapters into an `IngestionService`. |
| `get_ingestion_service()` | `factory.py` | Returns the cached shared ingestion service. |
| `resolve_folder_scanner(provider, storage)` | [`folder_scanner.py`](../../backend/app/services/ingestion/folder_scanner.py) | Chooses a scanner implementation for the requested source provider; the current implementations in this module are filesystem and GCS. |

## Supporting transformations and adapters

| Function family | Module | Responsibility |
|---|---|---|
| `parse_structured`, `split_text_into_sections` | [`structured_parsers.py`](../../backend/app/services/ingestion/structured_parsers.py) | Converts supported file bytes into section/image-aware `ParsedDocument` data, with format-specific parsing helpers. |
| `build_chunks`, `_build_unstructured_chunks`, `_split_into_layout_blocks` | [`structured_chunker.py`](../../backend/app/services/ingestion/structured_chunker.py) | Creates chunks from section hierarchy or layout blocks and selects the corresponding strategy metadata. |
| `chunk_text`, `_split` | [`chunker.py`](../../backend/app/services/ingestion/chunker.py) | Provides the recursive overlap splitter used for plain-text chunking paths. |
| `extract_taxonomy`, `normalize_taxonomy`, `build_facet_filters`, `taxonomy_header` | [`app_config.py`](../../backend/app/services/ingestion/app_config.py) | Infers/normalizes tenant/application facets, produces vector filters, and optionally builds a text prefix from metadata. |
| `embed_documents`, `embed_query` | [`embedder.py`](../../backend/app/services/ingestion/embedder.py) | Embeds ingestion batches and query text through the configured embedder interface. |
| `ensure_collection`, `ensure_facet_indexes`, `upsert`, `search`, `get_by_document_ids`, `set_links`, `set_taxonomy` | [`vector_store.py`](../../backend/app/services/ingestion/vector_store.py) | Adapter operations for collection/index lifecycle, vector persistence/retrieval, link payload sync, and taxonomy updates. |
| `put` | [`asset_store.py`](../../backend/app/services/ingestion/asset_store.py) | Persists original image bytes and returns the URI attached to indexed chunk payloads. |
| `list_files`, `read_file` | [`folder_scanner.py`](../../backend/app/services/ingestion/folder_scanner.py) | Discovers and reads source files for background jobs. Filesystem resolution checks that requested paths remain under its configured root. |
| `decode_pubsub_message`, `publish`, `pull`, `ack` | [`pubsub.py`](../../backend/app/services/ingestion/pubsub.py) | Decodes incoming event formats and abstracts in-memory/GCP message publishing, receiving, and acknowledgement. |
| `add_subscription`, `detect_new_files`, `record_event` | [`event_listener.py`](../../backend/app/services/ingestion/event_listener.py) | Maintains watcher subscriptions, fingerprints observed file keys, and records the events associated with jobs. |
| `register`, `add_link`, `remove_link`, `linked_ids` | [`registry.py`](../../backend/app/services/ingestion/registry.py) and [`state_store.py`](../../backend/app/services/ingestion/state_store.py) | Provides in-memory/persistent document and relationship operations; the SQLite implementation persists records across process restarts. |
