import React, { useState } from "react";
import { ApplicationSelector } from "../components/ApplicationSelector";
import { DirectFileUploadPanel } from "../components/DirectFileUploadPanel";
import { DocumentLinker } from "../components/DocumentLinker";
import { JobsTrackerTable } from "../components/JobsTrackerTable";
import { RagQueryPlayground } from "../components/RagQueryPlayground";
import { SharedFolderIngestionForm } from "../components/SharedFolderIngestionForm";
import { useIngestionAdmin } from "../hooks/useIngestionAdmin";
import { AdminLayout } from "../layouts/AdminLayout";

export function IngestionAdminPage() {
  const [activeView, setActiveView] = useState("admin"); // "admin" | "retrieval" | "both"
  const {
    apiKey,
    setApiKey,
    tenantId,
    setTenantId,
    tenants,
    tenantConfig,
    applications,
    applicationId,
    setApplicationId,
    jobs,
    documents,
    loading,
    error,
    refresh,
    addApplication,
    uploadAndIngestFile,
    triggerSharedFolderIngestion,
    createDocumentLink,
    removeDocumentLink,
    runRagQuery,
    runOrchestratedQuery,
    loadImage,
    seedDemoData,
  } = useIngestionAdmin("CustomerExperience", "technical");

  const handleTenantSwitch = (nextTenantId) => {
    setTenantId(nextTenantId);
    if (nextTenantId === "technical") {
      setApplicationId("CustomerExperience");
    } else if (nextTenantId === "sales" || nextTenantId === "product") {
      setApplicationId("CPQ");
    }
  };

  const showAdminForm = activeView === "admin" || activeView === "both";
  const showRetrievalForm = activeView === "retrieval" || activeView === "both";

  return (
    <AdminLayout
      apiKey={apiKey}
      onApiKeyChange={setApiKey}
      tenantId={tenantId}
      tenants={tenants}
      tenantConfig={tenantConfig}
      onTenantChange={handleTenantSwitch}
      activeView={activeView}
      onViewChange={setActiveView}
      onSeedDemo={seedDemoData}
      onRefresh={refresh}
      loading={loading}
    >
      {error && <div className="error-alert">{error}</div>}

      <ApplicationSelector
        applications={applications}
        selectedApplicationId={applicationId}
        onSelectApplication={setApplicationId}
        onAddApplication={addApplication}
      />

      {showAdminForm && (
        <div id="main-admin-form">
          <DirectFileUploadPanel
            tenantId={tenantId}
            tenantConfig={tenantConfig}
            applicationId={applicationId}
            onUploadFile={uploadAndIngestFile}
          />

          <SharedFolderIngestionForm
            applicationId={applicationId}
            onTriggerIngestion={triggerSharedFolderIngestion}
          />

          <JobsTrackerTable applicationId={applicationId} jobs={jobs} />

          <DocumentLinker
            applicationId={applicationId}
            documents={documents}
            apiKey={apiKey}
            onCreateLink={createDocumentLink}
            onRemoveLink={removeDocumentLink}
          />
        </div>
      )}

      {showRetrievalForm && (
        <div id="main-retrieval-form">
          <RagQueryPlayground
            tenantId={tenantId}
            tenantConfig={tenantConfig}
            applicationId={applicationId}
            onRunQuery={runRagQuery}
            onOrchestrateQuery={runOrchestratedQuery}
            onLoadImage={loadImage}
          />
        </div>
      )}
    </AdminLayout>
  );
}

export default IngestionAdminPage;
