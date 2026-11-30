import React, { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

function RetrievedImage({ uri, onLoadImage }) {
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

  const name = uri.split(/[\\/]/).pop() || "Retrieved image";
  if (error) return <p className="error-alert">{name}: {error}</p>;
  if (!src) return <p className="muted">Loading {name}...</p>;

  return (
    <figure style={{ margin: 0, maxWidth: "100%" }}>
      <img
        src={src}
        alt={name}
        style={{ display: "block", maxWidth: "100%", maxHeight: "360px", objectFit: "contain" }}
      />
      <figcaption className="muted">{name}</figcaption>
    </figure>
  );
}

function MarkdownContent({ children }) {
  return (
    <div className="markdown-content">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{children || ""}</ReactMarkdown>
    </div>
  );
}

export function RagQueryPlayground({ tenantId, tenantConfig, applicationId, onRunQuery, onLoadImage }) {
  const [query, setQuery] = useState("");
  const [brand, setBrand] = useState("");
  const [series, setSeries] = useState("");
  const [model, setModel] = useState("");
  const [language, setLanguage] = useState("");
  const [skillsText, setSkillsText] = useState("");
  const [topK, setTopK] = useState(5);
  const [expandLinked, setExpandLinked] = useState(true);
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
      const res = await onRunQuery({
        query: query.trim(),
        topK: Number(topK) || 5,
        expandLinkedDocuments: expandLinked,
        language: language.trim() || undefined,
        brand: brand.trim() || undefined,
        series: series.trim() || undefined,
        model: model.trim() || undefined,
        technicalSkills: technicalSkills.length > 0 ? technicalSkills : undefined,
      });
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

        <div className="form-actions full-width">
          <button type="submit" className="btn-primary" disabled={searching}>
            {searching ? "Retrieving & Generating Answer..." : "Run RAG Query"}
          </button>
          {errorMsg && <span className="error-alert">{errorMsg}</span>}
        </div>
      </form>

      {response && (
        <div className="links-drawer" style={{ marginTop: "1rem" }}>
          <h4>
            Grounded Answer ({response.grounded ? "Grounded" : "No Matching Context"})
            {response.vector_db_collection && (
              <span className="tag" style={{ marginLeft: "10px" }}>
                Vector DB: {response.vector_db_collection}
              </span>
            )}
          </h4>
          <div style={{ background: "#f8fafc", padding: "0.75rem", borderRadius: "6px" }}>
            <MarkdownContent>{response.answer}</MarkdownContent>
          </div>

          {response.images && response.images.length > 0 && (
            <div style={{ marginBottom: "0.75rem" }}>
              <strong>Retrieved Images:</strong>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "1rem", marginTop: "0.5rem" }}>
                {response.images.map((uri) => (
                  <RetrievedImage key={uri} uri={uri} onLoadImage={onLoadImage} />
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
                  <MarkdownContent>{c.text}</MarkdownContent>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
