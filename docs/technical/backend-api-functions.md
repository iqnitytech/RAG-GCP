# Backend API functions

The API is implemented in `backend/app/api/`. The ingestion and document routers apply the
shared API-key and rate-limit dependencies at router level. Tenant-aware handlers resolve
`X-Tenant-ID` through `get_tenant_id`; handlers that do not request that dependency should
not be assumed to provide tenant-scoped filtering.

## Application assembly and document upload

| Function | Location / route | Technical behavior |
|---|---|---|
| `create_app()` | [`backend/app/main.py`](../../backend/app/main.py) | Loads settings, rejects missing GCP project or document bucket configuration, configures the SDK base app and lifecycle/readiness hooks, then mounts document, ingestion, and RAG routers. SDK version compatibility is checked at module import. |
| `upload_document()` | [`backend/app/api/documents/documents.py`](../../backend/app/api/documents/documents.py), `POST /documents/upload` | Validates the multipart upload, sends the blocking GCS write through `run_in_threadpool`, returns storage metadata, and closes the uploaded file in `finally`. Upload validation and body limits are handled by request validation and SDK middleware. |
| `_to_response(job)` | [`backend/app/api/ingestion/ingestion.py`](../../backend/app/api/ingestion/ingestion.py) | Converts the `IngestionJob` dataclass to the response schema and serializes its enum status as a string. |

## Tenant and application configuration

| Function | Route | Technical behavior |
|---|---|---|
| `list_tenants_config()` | `GET /ingestion/tenants` | Serializes the configured tenant catalog from `service.app_configs`. |
| `get_active_tenant_config()` | `GET /ingestion/tenants/config` | Returns configuration for the tenant selected by the `X-Tenant-ID` dependency. |
| `get_tenant_config_by_id(target_tenant_id)` | `GET /ingestion/tenants/{target_tenant_id}/config` | Validates the supplied tenant identifier and returns that tenant's effective configuration. |
| `update_tenant_config_by_id(target_tenant_id, request)` | `PUT /ingestion/tenants/{target_tenant_id}/config` | Validates the tenant ID, removes unset fields from the request, persists the override, and returns the resulting tenant config. |
| `list_applications()` | `GET /ingestion/applications` | Lists registered applications for the active tenant. |
| `register_application(request)` | `POST /ingestion/applications` | Registers or updates the tenant-scoped application. Optional name, description, chunking, retrieval, and facet overrides are stored; vector facet indexes are refreshed when supported. |
| `get_application_config(application_id)` | `GET /ingestion/applications/{application_id}/config` | Validates the application ID and returns its effective config merged with the tenant identifier. |
| `update_application_config(application_id, request)` | `PUT /ingestion/applications/{application_id}/config` | Registers the application if needed, stores non-null config fields, refreshes facet indexes, and returns the effective config. |

## Demo data and ingestion jobs

| Function | Route | Technical behavior |
|---|---|---|
| `seed_demo_tenants()` | `POST /ingestion/demo/seed` | Runs a synchronous seeding routine in a worker thread. It creates structured and unstructured sample documents and links for technical, sales, and product tenants. Individual demo link failures are ignored by the seeder. |
| `upload_and_ingest_document(file, ...)` | `POST /ingestion/upload` | Validates application and file content, converts explicit taxonomy form fields, registers the application, builds a tenant/application-scoped `upload://` source, and calls `ingest_bytes` in a worker thread. Returns the indexed document and its link IDs. |
| `run_ingestion_job(job, request, service, storage, tenant_id)` | Background task | Marks the job running, discovers shared-path files or iterates GCS object names, reads/parses/indexes each file, isolates per-file errors, records progress, and always calls `service.finish(job)` in `finally`. Blocking ingestion and storage operations run in worker threads. |
| `create_ingestion_job(request, background_tasks)` | `POST /ingestion/jobs` | Registers the application, persists a tenant-scoped job, schedules `run_ingestion_job`, and returns HTTP 202 with the pending job state. |
| `create_shared_path_ingestion_job(request, background_tasks)` | `POST /ingestion/shared-paths` | Builds a `shared_path` job request from provider, paths, zone, limit, and taxonomy; registers the application, persists the job, and schedules it. |
| `list_ingestion_jobs(application_id)` | `GET /ingestion/jobs` | Returns jobs for the active tenant, with an optional application filter. |
| `get_ingestion_job(job_id)` | `GET /ingestion/jobs/{job_id}` | Loads a job constrained by the active tenant; raises not-found if it is absent or belongs to another tenant. |

## Documents, taxonomy, and relationships

| Function | Route | Technical behavior |
|---|---|---|
| `list_indexed_documents(application_id)` | `GET /ingestion/documents` | Lists document records for the active tenant and optionally the supplied application; attaches current linked document IDs to each response. |
| `get_ingested_asset(uri, application_id)` | `GET /ingestion/assets` | Returns an ingested image only when its URI belongs to the active tenant/application and is stored in the configured asset store; the route remains API-key protected. |
| `update_document_taxonomy(document_id, request)` | `PUT /ingestion/documents/{document_id}/taxonomy` | Applies resolved taxonomy updates through the ingestion service in a worker thread, without re-embedding document content. |
| `create_document_link(document_id, request)` | `POST /ingestion/documents/{document_id}/links` | Creates the requested relationship for the active tenant. The service validates records and synchronizes vector payload link IDs. |
| `get_document_links(document_id)` | `GET /ingestion/documents/{document_id}/links` | Returns document identity, incoming/outgoing relationships, and flattened linked IDs. |
| `delete_document_link(document_id, link_id)` | `DELETE /ingestion/documents/{document_id}/links/{link_id}` | Removes the relationship and synchronizes vector payloads for both endpoint documents. |

## Events and watched folders

| Function | Route | Technical behavior |
|---|---|---|
| `receive_ingestion_webhook_event(request, background_tasks)` | `POST /ingestion/events/webhook` | Creates a shared-path job and records an event for the supplied paths, then schedules background ingestion. |
| `create_folder_watch_subscription(request)` | `POST /ingestion/events/subscriptions` | Registers the application and adds a watcher subscription for provider, path, and zone. |
| `list_folder_watch_subscriptions(application_id)` | `GET /ingestion/events/subscriptions` | Lists watcher subscriptions, optionally filtered by application. This handler does not resolve a tenant ID. |
| `delete_folder_watch_subscription(subscription_id)` | `DELETE /ingestion/events/subscriptions/{subscription_id}` | Removes and returns the subscription. This handler does not resolve a tenant ID. |
| `poll_watched_folders(application_id, background_tasks)` | `POST /ingestion/events/poll` | Scans enabled subscriptions, hashes file contents (falling back to the file key when a read fails), detects new/changed files, records events, creates jobs, and schedules ingestion. |
| `list_ingestion_events(application_id)` | `GET /ingestion/events` | Serializes recent recorded events with associated job IDs. This handler does not resolve a tenant ID. |
| `publish_ingestion_event_to_pubsub(request)` | `POST /ingestion/events/pubsub/publish` | Registers the application, creates an event, publishes it using the configured broker in a worker thread, and returns its broker message ID. |
| `receive_pubsub_push_message(envelope, background_tasks)` | `POST /ingestion/events/pubsub/push` | Decodes a custom or GCS notification message, records the event, creates a job, and queues shared-path ingestion. |
| `pull_pubsub_messages(max_messages, background_tasks)` | `POST /ingestion/events/pubsub/pull` | Pulls up to the validated message limit, creates a job per message, schedules each job, then acknowledges the received messages. |

The RAG routes are documented in [RAG retrieval functions](./rag-retrieval-functions.md).
