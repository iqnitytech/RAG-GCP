# RAG retrieval functions

The HTTP interface is [`backend/app/api/rag/rag.py`](../../backend/app/api/rag/rag.py); retrieval,
scoring, citation assembly, and answer generation are in
[`backend/app/services/rag/query_service.py`](../../backend/app/services/rag/query_service.py).

## Request and route functions

| Function | Technical behavior |
|---|---|
| `query_rag(request, tenant_id, rag_service)` — `POST /rag/query` | Calls synchronous retrieval in a worker thread with tenant/application scope, top-k, linked-document expansion, score threshold, resolved facets, and explicit filters. Maps `RagAnswer` and each retrieved chunk to response models. |
| `stream_query_rag(request, tenant_id, rag_service)` — `POST /rag/query/stream` | Materializes `stream_query` events in a worker thread, then returns Server-Sent Events with each event name and JSON data. Despite the SSE response format, retrieval/generation is completed before streaming starts. |

Both routes use API-key and rate-limit dependencies and derive tenant scope from the tenant header dependency.

## Validation and generation

| Function / method | Inputs and behavior |
|---|---|
| `check_prompt_injection(query)` | Trims and rejects an empty query, then rejects the known instruction-override patterns before embedding or model invocation. Returns the normalized query otherwise. |
| `ExtractiveAnswerGenerator.generate(query, chunks)` | Deterministically returns a no-answer message for no chunks; otherwise joins up to three citation-tagged snippets. Used when the configured LLM provider is not Vertex/GCP, and in tests. |
| `VertexGeminiAnswerGenerator._token()` | Resolves GCP credentials, refreshes an expired token, and returns the bearer token; raises the service's generation error if no credential getter exists. |
| `VertexGeminiAnswerGenerator.generate(query, chunks)` | Builds a context-only prompt containing citation and page references; instructs Vertex Gemini to answer procedures/table entries directly and preserve relevant rows as Markdown tables. Calls `generateContent` and returns generated text. HTTP/transport failures become `GenerationError`; empty candidate text returns the no-answer text. |
| `_lexical_overlap_boost(query, text, section)` | Computes a bounded additive score based on the proportion of query terms (longer than two characters) also present in chunk text/section. |
| `_facet_boost(config, requested_facets, payload)` | Adds configured facet match boosts for normalized scalar or list facets that match the chunk payload. |

## Retrieval orchestration

`RagQueryService.__init__(ingestion_service, generator)` stores the shared ingestion service and
uses the provided generator, or the deterministic extractive generator by default.

`RagQueryService.query(question, application_id, tenant_id, top_k, expand_linked_documents,
min_score, facets, filters)` performs these steps:

1. Validates the prompt and tenant/application identifiers; loads effective application config.
2. Resolves defaults for result count, minimum score, and linked-document expansion.
3. Builds facet filters and merges them with caller filters; embeds the query and searches only
   the tenant/application vector scope.
4. If strict facet filtering yields no hits and the app enables soft fallback, retries without
   facet filters while retaining explicit caller filters.
5. Adds lexical and facet boosts to vector scores, applies the minimum threshold, sorts, and
   selects the configured top-k chunks.
6. Collects linked IDs from vector payloads and the document registry. If expansion is enabled,
   fetches up to two points per missing linked document and appends them as linked citations.
7. Builds citation metadata (section hierarchy, page, image URIs, chunk strategy, table/entity
   fields, taxonomy), generates an answer, and returns grounded status, collection name, images,
   and expanded IDs. With no selected chunks it returns the no-answer result without calling
   the generator.

`RagQueryService.stream_query(...)` calls `query(...)`, then yields `citation` events, answer
`token` events split on spaces, and a final `done` event. This preserves the same retrieval
result and citations as the non-streaming method.

## Factory functions

| Function | Behavior |
|---|---|
| `create_rag_query_service(settings)` | Gets app settings and the shared ingestion service. Selects Vertex Gemini based on the configured LLM provider independently of the embedding provider, using `LLM_MODEL`; otherwise uses extractive generation. |
| `get_rag_query_service()` | Returns the single cached query service, created by `create_rag_query_service`. |
