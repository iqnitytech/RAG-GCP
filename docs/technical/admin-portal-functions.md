# Admin Portal functions

The Admin Portal is a React client. UI components own transient form state; the
`useIngestionAdmin` hook owns tenant/application data and calls the API client in
[`portals/admin-portal/src/services/ingestionApi.js`](../../portals/admin-portal/src/services/ingestionApi.js).

## State and user actions

| Function | Location | Behavior |
|---|---|---|
| `useIngestionAdmin(initialAppId, initialTenantId)` | `src/hooks/useIngestionAdmin.js` | Initializes tenant, application, jobs, documents, API-key, loading, and error state; returns state setters plus the actions below. |
| `refresh()` | Hook | Loads tenants, selected tenant config, applications, jobs, and documents concurrently. Updates state on success, exposes request errors, and always clears loading. |
| `addApplication(newAppId, name, description)` | Hook | Registers an application, selects the returned application ID, refreshes portal data, and returns the created application. |
| `uploadAndIngestFile({file, language, brand, series, model, technicalSkills})` | Hook | Submits the file and taxonomy fields for immediate ingestion, refreshes state, and returns the indexed document. |
| `triggerSharedFolderIngestion({provider, sharedPaths, zone, limit})` | Hook | Starts a background shared-path job for the selected application and tenant, refreshes, and returns the job. |
| `createDocumentLink({sourceDocumentId, targetDocumentId, relationType, createdBy})` | Hook | Creates a document relationship, refreshes document/link state, and returns the link. |
| `removeDocumentLink({documentId, linkId})` | Hook | Removes a link and refreshes state. |
| `runRagQuery(queryParams)` | Hook | Adds the currently selected application ID and sends the query under the current tenant. |
| `loadImage(uri)` | Hook | Fetches a retrieved image through the authenticated tenant-scoped image endpoint. |
| `seedDemoData()` | Hook | Runs the demo seeder, refreshes portal state, and returns its result. |

`useEffect` calls `refresh()` on initial load and when the active tenant, application, or API
key changes. While a job is pending or running, the hook polls only `/ingestion/jobs` every
30 seconds; when it completes, documents are refreshed once. No periodic API requests are
made when there are no active jobs.

## Page, layout, and component handlers

| Function | Location | Behavior |
|---|---|---|
| `IngestionAdminPage()` | `src/pages/IngestionAdminPage.jsx` | Composes the hook and UI; chooses admin, retrieval, or split view. |
| `handleTenantSwitch(nextTenantId)` | Page | Changes active tenant and selects the default application (`CustomerExperience` for technical; `CPQ` for sales/product). |
| `AdminLayout(props)` | `src/layouts/AdminLayout.jsx` | Renders API-key input, tenant navigation, view tabs, demo-seed/refresh controls, tenant context, and child content. |
| `handleSeed()` | Layout | Calls the optional demo seed callback while managing the local seeding state; `finally` clears the state. |
| `ApplicationSelector(props)` | `src/components/ApplicationSelector.jsx` | Renders application selection and registration form. |
| `handleCreate(event)` | Application selector | Prevents form navigation, submits the new application through the parent callback, and surfaces success/error feedback. |
| `DirectFileUploadPanel(props)` | `src/components/DirectFileUploadPanel.jsx` | Presents allowed file types and taxonomy inputs; renders indexing result metadata. |
| `handleSubmit(event)` | Upload panel | Rejects an empty selection, clears prior result/error, calls the upload callback, records result/error, and resets its busy state. |
| `SharedFolderIngestionForm(props)` | `src/components/SharedFolderIngestionForm.jsx` | Collects filesystem/GCS provider, path list, zone, and max-file limit. |
| `handleSubmit(event)` | Shared-folder form | Splits newline/comma-separated paths, ignores blank entries, starts the background job, and renders status/error feedback. |
| `JobsTrackerTable(props)` | `src/components/JobsTrackerTable.jsx` | Displays job status, progress counters, processed files, and failures for the selected application. |
| `DocumentLinker(props)` | `src/components/DocumentLinker.jsx` | Presents document/relation selectors and incoming/outgoing link inspection/removal. |
| `handleLink(event)` | Document linker | Creates a selected relationship; refreshes the selected link overview after creation and displays request feedback. |
| `inspectDocLinks(docId)` | Document linker | Fetches and displays the selected document's relationship overview. |
| `handleUnlink(docId, linkId)` | Document linker | Removes a relationship through the parent callback, then reloads the document overview. |
| `RagQueryPlayground(props)` | `src/components/RagQueryPlayground.jsx` | Collects question, taxonomy facets, top-k, and linked-document expansion; renders answer and citation Markdown (including GFM tables), scores, chunk metadata, taxonomy, and retrieved images. |
| `handleSearch(event)` | RAG playground | Trims/validates the query, parses comma-separated skills, invokes the query callback, and records result/error/busy state. |

## HTTP client functions

| Function | Behavior |
|---|---|
| `buildHeaders({apiKey, tenantId, json})` | Adds JSON content type when requested and attaches `X-API-Key` / `X-Tenant-ID` when provided. |
| `requestJson(path, options)` | Sends a JSON request to `VITE_API_BASE_URL` (fallback `http://127.0.0.1:8000`), parses the response, throws a readable error on non-2xx, and returns parsed data. |
| `seedDemoTenants(apiKey)` | `POST /ingestion/demo/seed`. |
| `listTenants(apiKey)` / `getTenantConfig(tenantId, apiKey)` / `updateTenantConfig(...)` | Lists tenants, reads one tenant's config, or updates tenant name/description/skills/allowed types. |
| `listApplications(...)` / `registerApplication(...)` | Lists or registers applications within a tenant. |
| `uploadAndIngestFile(...)` | Sends multipart form data to `POST /ingestion/upload`; does not set JSON content type so the browser supplies the boundary. |
| `startSharedPathJob(...)` | Sends shared-path job parameters to `POST /ingestion/shared-paths`. |
| `listJobs(...)` / `getJob(...)` / `listDocuments(...)` | Reads jobs, one job, or indexed documents, optionally filtering by application. |
| `getDocumentLinks(...)` / `linkDocuments(...)` / `unlinkDocuments(...)` | Reads, creates, or deletes document relationships. |
| `queryRag(...)` | Builds the RAG request body, includes provided taxonomy facets, and posts to `/rag/query`. |
| `getAsset(uri, applicationId, apiKey, tenantId)` | Fetches an image from `/ingestion/assets` with API-key and tenant headers, returning a Blob for safe browser rendering. |
