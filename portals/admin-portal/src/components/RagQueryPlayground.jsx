import React, { memo, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

const EMPTY_IMAGES = [];

function cleanImageName(uri) {
  const base = (uri || "").split(/[\\/]/).pop() || "Retrieved image";
  return base.replace(/^[0-9a-f]{16}_/i, "");
}

const RetrievedImage = memo(function RetrievedImage({ uri, index, onLoadImage }) {
  const [src, setSrc] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    let objectUrl = "";
    setSrc("");
    setError("");

    onLoadImage(uri)
      .then((blob) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setSrc(objectUrl);
      })
      .catch((err) => {
        if (!cancelled) setError(err.message || "Image could not be loaded");
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [onLoadImage, uri]);

  const figNum = index + 1;
  const name = cleanImageName(uri);
  if (error) return <p className="error-alert">Figure #{figNum} ({name}): {error}</p>;
  if (!src) return <p className="muted">Loading Figure #{figNum} ({name})...</p>;

  return (
    <figure
      id={`retrieved-image-${figNum}`}
      style={{
        margin: 0,
        padding: "0.6rem",
        border: "1px solid #e2e8f0",
        borderRadius: "8px",
        background: "#ffffff",
        maxWidth: "340px",
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "0.5rem",
          marginBottom: "0.4rem",
          fontSize: "0.82rem",
        }}
      >
        <span className="tag">Figure #{figNum}</span>
        <a href={src} target="_blank" rel="noreferrer" style={{ fontWeight: 600 }}>
          Open Full Size &#8599;
        </a>
      </div>
      <img
        src={src}
        alt={`Figure ${figNum} - ${name}`}
        style={{ display: "block", maxWidth: "100%", maxHeight: "300px", objectFit: "contain" }}
      />
      <figcaption className="muted" style={{ marginTop: "0.35rem", fontSize: "0.8rem" }}>
        {name}
      </figcaption>
    </figure>
  );
});

const InlineStepImage = memo(function InlineStepImage({ uri, figNum, alt, onLoadImage }) {
  const [src, setSrc] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    let objectUrl = "";
    setSrc("");
    setError("");

    onLoadImage(uri)
      .then((blob) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setSrc(objectUrl);
      })
      .catch((err) => {
        if (!cancelled) setError(err.message || "Image could not be loaded");
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [onLoadImage, uri]);

  const name = cleanImageName(uri);
  const label = alt && !/^figure\s*\d+/i.test(alt.trim()) ? alt.trim() : name;

  return (
    <span
      style={{
        display: "block",
        margin: "0.55rem 0 0.85rem 0",
        padding: "0.6rem 0.75rem",
        border: "1px solid #cbd5e1",
        borderLeft: "4px solid #2563eb",
        borderRadius: "6px",
        background: "#ffffff",
        maxWidth: "560px",
      }}
    >
      <span
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "0.5rem",
          marginBottom: src ? "0.45rem" : 0,
          fontSize: "0.82rem",
        }}
      >
        <span>
          <strong>Figure #{figNum}:</strong> {label}
        </span>
        <span style={{ display: "inline-flex", gap: "0.75rem" }}>
          {src && (
            <a href={src} target="_blank" rel="noreferrer" style={{ fontWeight: 600 }}>
              Open Image &#8599;
            </a>
          )}
          <a href={`#retrieved-image-${figNum}`} style={{ color: "#475569" }}>
            Gallery #{figNum} &#8595;
          </a>
        </span>
      </span>
      {error && <span className="error-alert">{error}</span>}
      {!src && !error && <span className="muted">Loading step visual ({name})...</span>}
      {src && (
        <img
          src={src}
          alt={label}
          style={{ display: "block", maxWidth: "100%", maxHeight: "240px", objectFit: "contain" }}
        />
      )}
    </span>
  );
});

function resolveRagImageRef(rawRef, images) {
  if (!rawRef || !Array.isArray(images) || images.length === 0) return null;
  const m = String(rawRef).match(/(?:^|\/)rag-image\/(\d+)/i);
  if (m) {
    const num = parseInt(m[1], 10);
    if (num >= 1 && num <= images.length) {
      return { uri: images[num - 1], figNum: num };
    }
  }
  const cleanTarget = cleanImageName(rawRef).toLowerCase();
  const idx = images.findIndex((u) => cleanImageName(u).toLowerCase() === cleanTarget);
  if (idx >= 0) {
    return { uri: images[idx], figNum: idx + 1 };
  }
  return null;
}

const MarkdownContent = memo(function MarkdownContent({
  children,
  images = EMPTY_IMAGES,
  onLoadImage,
  compact = false,
}) {
  const rawText = String(children || "");
  const normalizedText = useMemo(
    () =>
      compact
        ? rawText.replace(/\[Figure:\s*([^\]]+)\]/gi, (_, fname) => {
            const resolved = resolveRagImageRef(fname.trim(), images);
            return resolved
              ? `[Figure #${resolved.figNum}: ${fname.trim()}](#retrieved-image-${resolved.figNum})`
              : `*[Figure: ${fname.trim()}]*`;
          })
        : rawText,
    [compact, images, rawText]
  );

  const mdComponents = useMemo(
    () => ({
      img: ({ src, alt }) => {
        const resolved = resolveRagImageRef(src, images);
        if (resolved && onLoadImage && !compact) {
          return (
            <InlineStepImage
              uri={resolved.uri}
              figNum={resolved.figNum}
              alt={alt}
              onLoadImage={onLoadImage}
            />
          );
        }
        if (resolved) {
          return (
            <a href={`#retrieved-image-${resolved.figNum}`} style={{ fontWeight: 600 }}>
              [View Figure #{resolved.figNum}: {alt || cleanImageName(resolved.uri)}]
            </a>
          );
        }
        return <img src={src} alt={alt || ""} style={{ maxWidth: "100%" }} />;
      },
      a: ({ href, children: linkChildren }) => {
        const resolved = resolveRagImageRef(href, images);
        if (resolved) {
          return (
            <a href={`#retrieved-image-${resolved.figNum}`} style={{ fontWeight: 600 }}>
              {linkChildren} (Figure #{resolved.figNum})
            </a>
          );
        }
        return (
          <a href={href} target={href && href.startsWith("#") ? undefined : "_blank"} rel="noreferrer">
            {linkChildren}
          </a>
        );
      },
    }),
    [compact, images, onLoadImage]
  );

  return (
    <div className="markdown-content">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        urlTransform={(url) => url}
        components={mdComponents}
      >
        {normalizedText}
      </ReactMarkdown>
    </div>
  );
});

export function RagQueryPlayground({
  tenantId,
  tenantConfig,
  applicationId,
  onRunQuery,
  onOrchestrateQuery,
  onLoadImage,
}) {
  const [query, setQuery] = useState("");
  const [brand, setBrand] = useState("");
  const [series, setSeries] = useState("");
  const [model, setModel] = useState("");
  const [language, setLanguage] = useState("");
  const [skillsText, setSkillsText] = useState("");
  const [topK, setTopK] = useState(5);
  const [expandLinked, setExpandLinked] = useState(true);
  const [autoOrchestrate, setAutoOrchestrate] = useState(true);
  const [searching, setSearching] = useState(false);
  const [response, setResponse] = useState(null);
  const [errorMsg, setErrorMsg] = useState("");

  const handleSearch = async (e) => {
    e.preventDefault();
    if (!query.trim()) return;
    setSearching(true);
    setErrorMsg("");
    try {
      const technicalSkills = skillsText
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const queryPayload = {
        query: query.trim(),
        topK: Number(topK) || 5,
        expandLinkedDocuments: expandLinked,
        language: language.trim() || undefined,
        brand: brand.trim() || undefined,
        series: series.trim() || undefined,
        model: model.trim() || undefined,
        technicalSkills: technicalSkills.length > 0 ? technicalSkills : undefined,
      };
      const res =
        autoOrchestrate && onOrchestrateQuery
          ? await onOrchestrateQuery(queryPayload)
          : await onRunQuery(queryPayload);
      setResponse(res);
    } catch (err) {
      setErrorMsg(err.message || "RAG query failed");
    } finally {
      setSearching(false);
    }
  };

  return (
    <section className="admin-card">
      <h2>
        Main Retrieval Form &mdash; Enterprise RAG Search &amp; Citations ({tenantId} / {applicationId})
      </h2>
      <p className="muted">
        Queries the active tenant&apos;s dedicated Vector DB (
        <code>
          {(tenantConfig && tenantConfig.vector_db_collection) || `rag_chunks_${tenantId}`}
        </code>
        ) with taxonomy facet pre-filtering, wildcard (<code>*</code>) matching, automatic linked-document expansion,
        heading/section/sub-section breadcrumbs, and images associated with retrieved chunks.
      </p>

      <form className="grid-form" onSubmit={handleSearch}>
        <label className="full-width">
          Ask a Question
          <input
            type="text"
            placeholder="e.g. What is the hydraulic relief valve pressure or servo motor alignment tolerance?"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            required
          />
        </label>

        <label>
          Filter Brand (optional)
          <input
            type="text"
            placeholder="e.g. acme"
            value={brand}
            onChange={(e) => setBrand(e.target.value)}
          />
        </label>

        <label>
          Filter Series (optional)
          <input
            type="text"
            placeholder="e.g. x500"
            value={series}
            onChange={(e) => setSeries(e.target.value)}
          />
        </label>

        <label>
          Filter Model (optional)
          <input
            type="text"
            placeholder="e.g. x520-pro"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
        </label>

        <label>
          Filter Language (optional)
          <input
            type="text"
            placeholder="e.g. en"
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
          />
        </label>

        <label>
          Filter Skills (comma-separated)
          <input
            type="text"
            placeholder="e.g. hydraulic-repair, calibration"
            value={skillsText}
            onChange={(e) => setSkillsText(e.target.value)}
          />
        </label>

        <label>
          Top K Chunks
          <input
            type="number"
            min="1"
            max="20"
            value={topK}
            onChange={(e) => setTopK(e.target.value)}
          />
        </label>

        <label style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
          <input
            type="checkbox"
            checked={expandLinked}
            onChange={(e) => setExpandLinked(e.target.checked)}
          />
          Auto-expand Admin-linked documents
        </label>

        <label style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
          <input
            type="checkbox"
            checked={autoOrchestrate}
            onChange={(e) => setAutoOrchestrate(e.target.checked)}
          />
          Auto-route across all RAGs (Orchestrator)
        </label>

        <div className="form-actions full-width">
          <button type="submit" className="btn-primary" disabled={searching}>
            {searching
              ? "Routing, Retrieving & Generating Answer..."
              : autoOrchestrate
              ? "Orchestrate & Run RAG Query"
              : "Run RAG Query"}
          </button>
          {errorMsg && <span className="error-alert">{errorMsg}</span>}
        </div>
      </form>

      {response && (
        <div className="links-drawer" style={{ marginTop: "1rem" }}>
          {response.routing && (
            <div
              style={{
                background: "#eff6ff",
                border: "1px solid #bfdbfe",
                borderRadius: "6px",
                padding: "0.65rem 0.85rem",
                marginBottom: "0.85rem",
                fontSize: "0.88rem",
              }}
            >
              <div>
                <strong>Orchestration Router Decision:</strong>{" "}
                <code>{response.routing.strategy_used}</code>{" "}
                <span className="tag" style={{ marginLeft: "6px" }}>
                  {response.routing.is_multi_rag ? "Multi-RAG Parallel Fan-Out" : "Single-RAG Route"}
                </span>
              </div>
              <div style={{ marginTop: "0.3rem" }}>
                <strong>Selected RAG Target(s):</strong>{" "}
                {(response.routing.selected_routes || []).map((rt, i) => (
                  <span key={`${rt.tenant_id}-${rt.application_id}`} style={{ marginRight: "0.75rem" }}>
                    {i > 0 ? "+ " : ""}
                    <code>
                      {rt.tenant_id} / {rt.application_id}
                    </code>{" "}
                    (&rarr; <code>{rt.vector_db_collection}</code>, conf:{" "}
                    <strong>{Math.round((rt.confidence || 0) * 100)}%</strong>
                    {rt.reason ? ` — ${rt.reason}` : ""})
                  </span>
                ))}
              </div>
              {response.route_executions && response.route_executions.length > 0 && (
                <div style={{ marginTop: "0.3rem", color: "#334155" }}>
                  <strong>Executed Routes:</strong>{" "}
                  {response.route_executions.map((ex, idx) => (
                    <span key={`${ex.tenant_id}-${ex.application_id}-${idx}`} style={{ marginRight: "0.75rem" }}>
                      <code>
                        {ex.tenant_id}/{ex.application_id}
                      </code>
                      : {ex.grounded ? `Grounded (top=${ex.top_score}, hits=${ex.citation_count})` : "No match"}
                      {ex.used_as_fallback ? " [Fallback]" : ""}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          <h4>
            Grounded Answer ({response.grounded ? "Grounded" : "No Matching Context"})
            {response.vector_db_collection && (
              <span className="tag" style={{ marginLeft: "10px" }}>
                Vector DB: {response.vector_db_collection}
              </span>
            )}
          </h4>
          <div style={{ background: "#f8fafc", padding: "0.75rem", borderRadius: "6px" }}>
            <MarkdownContent images={response.images || EMPTY_IMAGES} onLoadImage={onLoadImage}>
              {response.answer}
            </MarkdownContent>
          </div>

          {response.images && response.images.length > 0 && (
            <div style={{ marginTop: "0.9rem", marginBottom: "0.75rem" }}>
              <strong>Retrieved Images Gallery ({response.images.length}):</strong>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "1rem", marginTop: "0.5rem" }}>
                {response.images.map((uri, idx) => (
                  <RetrievedImage key={uri} uri={uri} index={idx} onLoadImage={onLoadImage} />
                ))}
              </div>
            </div>
          )}

          {response.linked_documents_included && response.linked_documents_included.length > 0 && (
            <div style={{ marginBottom: "0.75rem" }}>
              <strong>Auto-Expanded Linked Documents:</strong>{" "}
              <code>{response.linked_documents_included.join(", ")}</code>
            </div>
          )}

          <h4>Citations ({response.citations.length})</h4>
          <ul>
            {response.citations.map((c) => (
              <li key={`${c.document_id}-${c.chunk_index}`} style={{ marginBottom: "0.75rem" }}>
                <div>
                  <strong>[{c.citation_index}]</strong> <code>{c.source}</code> (Hybrid Score:{" "}
                  <strong>{c.score}</strong> | VSS Cosine: <code>{c.vss_score ?? c.score}</code> | Semantic Boost:{" "}
                  <code>+{c.semantic_boost ?? 0}</code> | Facet Boost: <code>+{c.facet_boost ?? 0}</code> | Strategy:{" "}
                  <code>{c.chunking_strategy}</code>
                  {c.is_linked_document ? " | LINKED DOC" : ""})
                </div>
                {c.section && (
                  <div>
                    <strong>Heading / Section / Sub-section:</strong> <code>{c.section}</code>
                  </div>
                )}
                <div>
                  <strong>Chunk Type &amp; Sub-Strategy:</strong>{" "}
                  <code>{c.chunk_type || "section"}</code> (
                  <code>{c.chunking_sub_strategy || c.chunking_strategy}</code>
                  {c.layout_type ? `, layout: ${c.layout_type}` : ""})
                </div>
                {c.entity_key && (
                  <div>
                    <strong>Entity Group Key:</strong> <code>{c.entity_key}</code>
                    {c.row_count > 0 ? ` (${c.row_count} rows)` : ""}
                    {c.table_columns && c.table_columns.length > 0
                      ? ` | Columns: ${c.table_columns.join(", ")}`
                      : ""}
                  </div>
                )}
                {c.parent_chunk_id && (
                  <div>
                    <strong>Hierarchical Parent ID:</strong> <code>{c.parent_chunk_id}</code>
                    {c.page ? ` | Page ${c.page}` : ""}
                  </div>
                )}
                {c.contextual_header && (
                  <div>
                    <strong>Contextual Enrichment Header:</strong> <code>{c.contextual_header}</code>
                  </div>
                )}
                <div>
                  <strong>Taxonomy:</strong> <code>{JSON.stringify(c.taxonomy)}</code>
                </div>
                {c.image_uris && c.image_uris.length > 0 && (
                  <div>
                    <strong>Chunk Image URIs:</strong> <code>{c.image_uris.join(", ")}</code>
                  </div>
                )}
                <div style={{ marginTop: "0.25rem", color: "#334155" }}>
                  <MarkdownContent compact images={response.images || EMPTY_IMAGES}>
                    {c.text}
                  </MarkdownContent>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
