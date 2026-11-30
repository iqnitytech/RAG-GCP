import { useCallback, useEffect, useRef, useState } from "react";
import { ingestionApi } from "../services/ingestionApi";

export function useIngestionAdmin(initialAppId = "CustomerExperience", initialTenantId = "technical") {
  const [apiKey, setApiKey] = useState("");
  const [tenantId, setTenantId] = useState(initialTenantId);
  const [tenants, setTenants] = useState([
    { tenant_id: "technical", tenant_name: "Technical", skills: [], allowed_types: [] },
    { tenant_id: "sales", tenant_name: "Sales", skills: [], allowed_types: [] },
    { tenant_id: "product", tenant_name: "Product", skills: [], allowed_types: [] },
    { tenant_id: "default", tenant_name: "Default Enterprise Tenant", skills: [], allowed_types: [] },
  ]);
  const [tenantConfig, setTenantConfig] = useState(null);
  const [applications, setApplications] = useState([
    { application_id: "CPQ", name: "Configure, Price, Quote", description: "Pricing & quote documents" },
    { application_id: "CustomerExperience", name: "Customer Experience", description: "Support & CX knowledge" },
  ]);
  const [applicationId, setApplicationId] = useState(initialAppId);
  const [jobs, setJobs] = useState([]);
  const jobsRef = useRef(jobs);
  const [documents, setDocuments] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [tenantList, activeTenantCfg, apps, jobList, docList] = await Promise.all([
        ingestionApi.listTenants(apiKey),
        ingestionApi.getTenantConfig(tenantId, apiKey),
        ingestionApi.listApplications(apiKey, tenantId),
        ingestionApi.listJobs(applicationId, apiKey, tenantId),
        ingestionApi.listDocuments(applicationId, apiKey, tenantId),
      ]);
      if (Array.isArray(tenantList) && tenantList.length > 0) {
        setTenants(tenantList);
      }
      setTenantConfig(activeTenantCfg);
      if (Array.isArray(apps) && apps.length > 0) {
        setApplications(apps);
      }
      jobsRef.current = jobList;
      setJobs(jobList);
      setDocuments(docList);
    } catch (err) {
      setError(err.message || "Failed to load Admin Portal data");
    } finally {
      setLoading(false);
    }
  }, [applicationId, apiKey, tenantId]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    let cancelled = false;
    const pollJobs = async () => {
      if (!jobsRef.current.some((job) => job.status === "pending" || job.status === "running")) {
        return;
      }

      try {
        const jobList = await ingestionApi.listJobs(applicationId, apiKey, tenantId);
        if (cancelled) return;
        jobsRef.current = jobList;
        setJobs(jobList);

        if (!jobList.some((job) => job.status === "pending" || job.status === "running")) {
          const docList = await ingestionApi.listDocuments(applicationId, apiKey, tenantId);
          if (!cancelled) setDocuments(docList);
        }
      } catch (err) {
        if (!cancelled) setError(err.message || "Failed to refresh ingestion jobs");
      }
    };

    const timer = setInterval(pollJobs, 30000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [applicationId, apiKey, tenantId]);

  const addApplication = async (newAppId, name, description) => {
    const created = await ingestionApi.registerApplication(
      { applicationId: newAppId, name, description },
      apiKey,
      tenantId
    );
    setApplicationId(created.application_id);
    await refresh();
    return created;
  };

  const uploadAndIngestFile = async ({
    file,
    language,
    brand,
    series,
    model,
    technicalSkills,
  }) => {
    const doc = await ingestionApi.uploadAndIngestFile(
      { file, applicationId, language, brand, series, model, technicalSkills },
      apiKey,
      tenantId
    );
    await refresh();
    return doc;
  };

  const triggerSharedFolderIngestion = async ({ provider, sharedPaths, zone, limit }) => {
    const job = await ingestionApi.startSharedPathJob(
      { applicationId, provider, sharedPaths, zone, limit },
      apiKey,
      tenantId
    );
    await refresh();
    return job;
  };

  const createDocumentLink = async ({ sourceDocumentId, targetDocumentId, relationType, createdBy }) => {
    const link = await ingestionApi.linkDocuments(
      { sourceDocumentId, targetDocumentId, relationType, createdBy },
      apiKey,
      tenantId
    );
    await refresh();
    return link;
  };

  const removeDocumentLink = async ({ documentId, linkId }) => {
    await ingestionApi.unlinkDocuments({ documentId, linkId }, apiKey, tenantId);
    await refresh();
  };

  const runRagQuery = async (queryParams) => {
    return ingestionApi.queryRag(
      { applicationId, ...queryParams },
      apiKey,
      tenantId
    );
  };

  const loadImage = useCallback(
    (uri) => ingestionApi.getAsset(uri, applicationId, apiKey, tenantId),
    [applicationId, apiKey, tenantId]
  );

  const seedDemoData = async () => {
    const res = await ingestionApi.seedDemoTenants(apiKey);
    await refresh();
    return res;
  };

  return {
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
    loadImage,
    seedDemoData,
  };
}
