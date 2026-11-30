import React from "react";

export function AdminLayout({
  apiKey,
  onApiKeyChange,
  tenantId,
  tenants = [],
  tenantConfig,
  onTenantChange,
  activeView = "admin",
  onViewChange,
  onSeedDemo,
  onRefresh,
  loading,
  children,
}) {
  const [seeding, setSeeding] = React.useState(false);

  const handleSeed = async () => {
    if (!onSeedDemo) return;
    setSeeding(true);
    try {
      await onSeedDemo();
    } finally {
      setSeeding(false);
    }
  };

  return (
    <div className="admin-shell">
      <header className="admin-topbar">
        <div className="admin-brand">
          <span className="admin-logo">RAG-GCP</span>
          <div>
            <h1>Enterprise Multi-Tenant RAG Platform</h1>
            <p className="subtitle">
              Per-Tenant Isolated Vector DBs &bull; Adaptive Structured (Headings/Sections) vs. Unstructured Ingestion
              &bull; Grounded Retrieval
            </p>
          </div>
        </div>
        <div className="admin-topbar-controls">
          <input
            type="password"
            placeholder="X-API-Key (optional in dev)"
            value={apiKey}
            onChange={(e) => onApiKeyChange(e.target.value)}
          />
          {onSeedDemo && (
            <button
              type="button"
              className="btn-primary"
              onClick={handleSeed}
              disabled={seeding || loading}
            >
              {seeding ? "Seeding Demo..." : "Seed 3 Demo Tenants"}
            </button>
          )}
          <button type="button" className="btn-secondary" onClick={onRefresh} disabled={loading}>
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </header>

      {/* Horizontal Tenant Menu + Main Form Switcher (Main Admin Form | Main Retrieval Form) */}
      <nav className="horizontal-nav-bar" aria-label="Tenant and Form Navigation">
        <div className="tenant-horizontal-menu">
          <span className="tenant-menu-label">Tenants:</span>
          {tenants.map((t, index) => {
            const isActive = tenantId === t.tenant_id;
            const vecDb = t.vector_db_collection || `rag_chunks_${t.tenant_id}`;
            return (
              <button
                key={t.tenant_id}
                type="button"
                className={`tenant-menu-item ${isActive ? "active" : ""}`}
                onClick={() => onTenantChange && onTenantChange(t.tenant_id)}
              >
                <span className="tenant-menu-title">
                  {index + 1}. {t.tenant_name}
                </span>
                <span className="tenant-menu-db">Vector DB: {vecDb}</span>
              </button>
            );
          })}
        </div>

        <div className="main-form-tabs">
          <button
            type="button"
            className={`main-form-tab ${activeView === "admin" ? "active" : ""}`}
            onClick={() => onViewChange && onViewChange("admin")}
          >
            Main Admin Form
          </button>
          <button
            type="button"
            className={`main-form-tab ${activeView === "retrieval" ? "active" : ""}`}
            onClick={() => onViewChange && onViewChange("retrieval")}
          >
            Main Retrieval Form
          </button>
          <button
            type="button"
            className={`main-form-tab ${activeView === "both" ? "active" : ""}`}
            onClick={() => onViewChange && onViewChange("both")}
          >
            Split View (Both)
          </button>
        </div>
      </nav>

      {tenantConfig && (
        <div className="tenant-context-banner">
          <div>
            <strong>Active Tenant:</strong> {tenantConfig.tenant_name} (<code>X-Tenant-ID: {tenantConfig.tenant_id}</code>)
            {" | "}
            <strong>Dedicated Vector DB:</strong>{" "}
            <code>{tenantConfig.vector_db_collection || `rag_chunks_${tenantConfig.tenant_id}`}</code>
          </div>
          <div>
            <strong>Skills ({(tenantConfig.skills || []).length}):</strong>{" "}
            <code>{(tenantConfig.skills || []).slice(0, 6).join(", ")}</code>
            {(tenantConfig.skills || []).length > 6 ? " ..." : ""}
          </div>
        </div>
      )}

      <main className="admin-content">{children}</main>
    </div>
  );
}
