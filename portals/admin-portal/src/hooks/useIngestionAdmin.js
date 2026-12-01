import { useCallback, useEffect, useRef, useState } from "react";
import { ingestionApi } from "../services/ingestionApi";

export function useIngestionAdmin(initialAppId = "CustomerExperience", initialTenantId = "technical") {
  const [apiKey, setApiKey] = useState("");
  const [debouncedApiKey, setDebouncedApiKey] = useState("");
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

  // Deduplicate concurrent refresh() calls (e.g. React.StrictMode double-mount) and cache image blobs
  const inFlightRefreshRef = useRef({ key: "", promise: null });
  const tenantsLoadedForKeyRef = useRef(null);
  const assetCacheRef = useRef(new Map());

  // Debounce API key typing so each keystroke does not fire 5 API calls
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedApiKey(apiKey), 350);
    return () => clearTimeout(timer);
  }, [apiKey]);

  const refresh = useCallback(
    async ({ forceTenants = false } = {}) => {
      const reqKey = `${tenantId}::${applicationId}::${debouncedApiKey}::${forceTenants ? "1" : "0"}`;
      if (inFlightRefreshRef.current.key === reqKey && inFlightRefreshRef.current.promise) {
        return inFlightRefreshRef.current.promise;
      }

      const run = (async () => {
        setLoading(true);
        setError("");
        try {
          const needTenants = forceTenants || tenantsLoadedForKeyRef.current !== debouncedApiKey;
          const [tenantList, activeTenantCfg, apps, jobList, docList] = await Promise.all([
            needTenants ? ingestionApi.listTenants(debouncedApiKey) : Promise.resolve(null),
            ingestionApi.getTenantConfig(tenantId, debouncedApiKey),
            ingestionApi.listApplications(debouncedApiKey, tenantId),
            ingestionApi.listJobs(applicationId, debouncedApiKey, tenantId),
            ingestionApi.listDocuments(applicationId, debouncedApiKey, tenantId),
          ]);
          if (Array.isArray(tenantList) && tenantList.length > 0) {
            setTenants(tenantList);
            tenantsLoadedForKeyRef.current = debouncedApiKey;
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
          if (inFlightRefreshRef.current.key === reqKey) {
            inFlightRefreshRef.current = { key: "", promise: null };
          }
        }
      })();

      inFlightRefreshRef.current = { key: reqKey, promise: run };
      return run;
    },
    [applicationId, debouncedApiKey, tenantId]
  );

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
        const jobList = await ingestionApi.listJobs(applicationId, debouncedApiKey, tenantId);
        if (cancelled) return;
        jobsRef.current = jobList;
        setJobs(jobList);

        if (!jobList.some((job) => job.status === "pending" || job.status === "running")) {
          const docList = await ingestionApi.listDocuments(applicationId, debouncedApiKey, tenantId);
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
  }, [applicationId, debouncedApiKey, tenantId]);

  const addApplication = useCallback(
    async (newAppId, name, description) => {
      const created = await ingestionApi.registerApplication(
        { applicationId: newAppId, name, description },
        apiKey,
        tenantId
      );
      setApplicationId(created.application_id);
      return created;
    },
    [apiKey, tenantId]
  );

  const uploadAndIngestFile = useCallback(
    async ({ file, language, brand, series, model, technicalSkills }) => {
      const doc = await ingestionApi.uploadAndIngestFile(
        { file, applicationId, language, brand, series, model, technicalSkills },
        apiKey,
        tenantId
      );
      await refresh();
      return doc;
    },
    [apiKey, applicationId, refresh, tenantId]
  );

  const triggerSharedFolderIngestion = useCallback(
    async ({ provider, sharedPaths, zone, limit }) => {
      const job = await ingestionApi.startSharedPathJob(
        { applicationId, provider, sharedPaths, zone, limit },
        apiKey,
        tenantId
      );
      await refresh();
      return job;
    },
    [apiKey, applicationId, refresh, tenantId]
  );

  const createDocumentLink = useCallback(
    async ({ sourceDocumentId, targetDocumentId, relationType, createdBy }) => {
      const link = await ingestionApi.linkDocuments(
        { sourceDocumentId, targetDocumentId, relationType, createdBy },
        apiKey,
        tenantId
      );
      await refresh();
      return link;
    },
    [apiKey, refresh, tenantId]
  );

  const removeDocumentLink = useCallback(
    async ({ documentId, linkId }) => {
      await ingestionApi.unlinkDocuments({ documentId, linkId }, apiKey, tenantId);
      await refresh();
    },
    [apiKey, refresh, tenantId]
  );

  const runRagQuery = useCallback(
    async (queryParams) => {
      return ingestionApi.queryRag({ applicationId, ...queryParams }, apiKey, tenantId);
    },
    [apiKey, applicationId, tenantId]
  );

  const runOrchestratedQuery = useCallback(
    async (queryParams) => {
      return ingestionApi.orchestrateQuery(
        { preferredApplicationId: applicationId, ...queryParams },
        apiKey,
        tenantId
      );
    },
    [apiKey, applicationId, tenantId]
  );

  const loadImage = useCallback(
    (uri) => {
      const cacheKey = `${tenantId}::${applicationId}::${apiKey}::${uri}`;
      const existing = assetCacheRef.current.get(cacheKey);
      if (existing) {
        return existing;
      }
      const promise = ingestionApi.getAsset(uri, applicationId, apiKey, tenantId).catch((err) => {
        assetCacheRef.current.delete(cacheKey);
        throw err;
      });
      if (assetCacheRef.current.size >= 200) {
        const oldestKey = assetCacheRef.current.keys().next().value;
        assetCacheRef.current.delete(oldestKey);
      }
      assetCacheRef.current.set(cacheKey, promise);
      return promise;
    },
    [applicationId, apiKey, tenantId]
  );

  const seedDemoData = useCallback(async () => {
    const res = await ingestionApi.seedDemoTenants(apiKey);
    await refresh({ forceTenants: true });
    return res;
  }, [apiKey, refresh]);

  const manualRefresh = useCallback(() => refresh({ forceTenants: true }), [refresh]);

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
    refresh: manualRefresh,
    addApplication,
    uploadAndIngestFile,
    triggerSharedFolderIngestion,
    createDocumentLink,
    removeDocumentLink,
    runRagQuery,
    runOrchestratedQuery,
    loadImage,
    seedDemoData,
  };
}
