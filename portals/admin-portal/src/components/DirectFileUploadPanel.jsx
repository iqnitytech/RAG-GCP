import React, { useState } from "react";

export function DirectFileUploadPanel({
  tenantId,
  tenantConfig,
  applicationId,
  onUploadFile,
}) {
  const [selectedFile, setSelectedFile] = useState(null);
  const [language, setLanguage] = useState("");
  const [brand, setBrand] = useState("");
  const [series, setSeries] = useState("");
  const [model, setModel] = useState("");
  const [technicalSkills, setTechnicalSkills] = useState("");
  const [uploading, setUploading] = useState(false);
  const [resultDoc, setResultDoc] = useState(null);
  const [errorMsg, setErrorMsg] = useState("");

  const allowedTypes = (tenantConfig && tenantConfig.allowed_types) || [];
  const configuredSkills = (tenantConfig && tenantConfig.skills) || [];

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!selectedFile) return;
    setUploading(true);
    setErrorMsg("");
    setResultDoc(null);
    try {
      const doc = await onUploadFile({
        file: selectedFile,
        language: language.trim() || undefined,
        brand: brand.trim() || undefined,
        series: series.trim() || undefined,
        model: model.trim() || undefined,
        technicalSkills: technicalSkills.trim() || undefined,
      });
      setResultDoc(doc);
    } catch (err) {
      setErrorMsg(err.message || "File upload failed");
    } finally {
      setUploading(false);
    }
  };

  return (
    <section className="admin-card">
      <h2>
        Main Admin Form &mdash; Direct File Upload &amp; Adaptive Ingestion ({tenantId} / {applicationId})
      </h2>
      <p className="muted">
        Upload any document or image. The pipeline automatically checks whether the file is{" "}
        <strong>Structured</strong> (splits by <em>Heading &rarr; Section &rarr; Sub-section</em>, slides, or sheets)
        or <strong>Unstructured</strong> (splits with recursive sliding-window overlap), preserves embedded images
        byte-for-byte unchanged, and tags taxonomy &amp; tenant skills.
      </p>

      {tenantConfig && (
        <div style={{ marginBottom: "0.75rem", fontSize: "0.85rem" }}>
          <div>
            <strong>Active Tenant:</strong> {tenantConfig.tenant_name} (<code>{tenantConfig.tenant_id}</code>)
          </div>
          <div>
            <strong>Allowed File Types:</strong> <code>{allowedTypes.join(", ")}</code>
          </div>
          <div>
            <strong>Tenant Skills Catalog:</strong> <code>{configuredSkills.join(", ")}</code>
          </div>
        </div>
      )}

      <form className="grid-form" onSubmit={handleSubmit}>
        <label className="full-width">
          Select Document or Image File
          <input
            type="file"
            accept={allowedTypes.join(",")}
            onChange={(e) => setSelectedFile(e.target.files && e.target.files[0])}
            required
          />
        </label>

        <label>
          Language (optional, auto-detected)
          <input
            type="text"
            placeholder="e.g. en, es, de, hi"
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
          />
        </label>

        <label>
          Brand (optional)
          <input
            type="text"
            placeholder="e.g. acme, siemens, *"
            value={brand}
            onChange={(e) => setBrand(e.target.value)}
          />
        </label>

        <label>
          Series (optional)
          <input
            type="text"
            placeholder="e.g. x500, *"
            value={series}
            onChange={(e) => setSeries(e.target.value)}
          />
        </label>

        <label>
          Model (optional)
          <input
            type="text"
            placeholder="e.g. x520-pro, *"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
        </label>

        <label className="full-width">
          Technical Skills (comma-separated; leave blank to auto-detect from tenant skills catalog)
          <input
            type="text"
            placeholder="e.g. hydraulic-repair, plc-programming, calibration"
            value={technicalSkills}
            onChange={(e) => setTechnicalSkills(e.target.value)}
          />
        </label>

        <div className="form-actions full-width">
          <button type="submit" className="btn-primary" disabled={uploading || !selectedFile}>
            {uploading ? "Uploading & Indexing..." : `Upload & Ingest into ${applicationId}`}
          </button>
          {errorMsg && <span className="error-alert">{errorMsg}</span>}
        </div>
      </form>

      {resultDoc && (
        <div className="links-drawer" style={{ marginTop: "1rem" }}>
          <h4>Ingestion Result: `{resultDoc.filename}`</h4>
          <ul>
            <li>
              <strong>Document ID:</strong> <code>{resultDoc.document_id}</code>
            </li>
            <li>
              <strong>Data Classification:</strong>{" "}
              <span className="tag">
                {resultDoc.structured
                  ? "STRUCTURED (Headings / Sections / Sub-sections)"
                  : "UNSTRUCTURED (Recursive Overlap)"}
              </span>
            </li>
            <li>
              <strong>Chunking Strategy:</strong> <code>{resultDoc.chunking_strategy}</code> ({resultDoc.chunk_count}{" "}
              chunks indexed)
            </li>
            <li>
              <strong>Preserved Images Count:</strong> {resultDoc.image_count}
            </li>
            <li>
              <strong>Extracted Taxonomy &amp; Skills:</strong>{" "}
              <code>{JSON.stringify(resultDoc.taxonomy)}</code>
            </li>
          </ul>
        </div>
      )}
    </section>
  );
}
