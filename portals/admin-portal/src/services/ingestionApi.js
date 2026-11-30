/**
 * API client for the Enterprise RAG Admin, Ingestion & Retrieval Portal.
 * Supports multi-tenant (X-Tenant-ID), multi-application (application_id),
 * direct file upload & ingestion, shared folder scanning, document linking, and RAG retrieval.
 */

const DEFAULT_BASE_URL =
  (typeof import.meta !== "undefined" && import.meta.env && import.meta.env.VITE_API_BASE_URL) ||
  "http://127.0.0.1:8000";

function buildHeaders({ apiKey = "", tenantId = "", json = true } = {}) {
  const headers = {};
  if (json) {
    headers["Content-Type"] = "application/json";
  }
  if (apiKey) {
    headers["X-API-Key"] = apiKey;
  }
  if (tenantId) {
    headers["X-Tenant-ID"] = tenantId;
  }
  return headers;
}

async function requestJson(path, { method = "GET", body, apiKey = "", tenantId = "" } = {}) {
  const response = await fetch(`${DEFAULT_BASE_URL}${path}`, {
    method,
    headers: buildHeaders({ apiKey, tenantId, json: true }),
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.detail || `Request failed with HTTP ${response.status}`);
  }
  return data;
}

export const ingestionApi = {
  // Demo Seeder (Technical, Sales, Product)
  seedDemoTenants(apiKey) {
    return requestJson("/ingestion/demo/seed", { method: "POST", apiKey });
  },

  // Tenants (tenant_id, tenant_name, skills, allowed_types)
  listTenants(apiKey) {
    return requestJson("/ingestion/tenants", { apiKey });
  },

  getTenantConfig(tenantId, apiKey) {
    return requestJson(`/ingestion/tenants/${encodeURIComponent(tenantId)}/config`, {
      apiKey,
      tenantId,
    });
  },

  updateTenantConfig(tenantId, { tenantName, description, skills, allowedTypes }, apiKey) {
    return requestJson(`/ingestion/tenants/${encodeURIComponent(tenantId)}/config`, {
      method: "PUT",
      apiKey,
      tenantId,
      body: {
        tenant_name: tenantName,
        description,
        skills,
        allowed_types: allowedTypes,
      },
    });
  },

  // Applications
  listApplications(apiKey, tenantId = "default") {
    return requestJson("/ingestion/applications", { apiKey, tenantId });
  },

  registerApplication({ applicationId, name, description }, apiKey, tenantId = "default") {
    return requestJson("/ingestion/applications", {
      method: "POST",
      apiKey,
      tenantId,
      body: {
        application_id: applicationId,
        name: name || applicationId,
        description: description || "",
      },
    });
  },

  // Direct File Upload & Immediate Structure-Aware / Unstructured Ingestion
  async uploadAndIngestFile(
    { file, applicationId, language, brand, series, model, technicalSkills },
    apiKey,
    tenantId = "default"
  ) {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("application_id", applicationId || "CPQ");
    if (language) formData.append("language", language);
    if (brand) formData.append("brand", brand);
    if (series) formData.append("series", series);
    if (model) formData.append("model", model);
    if (technicalSkills) formData.append("technical_skills", technicalSkills);

    const response = await fetch(`${DEFAULT_BASE_URL}/ingestion/upload`, {
      method: "POST",
      headers: buildHeaders({ apiKey, tenantId, json: false }),
      body: formData,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.detail || `Upload failed with HTTP ${response.status}`);
    }
    return data;
  },

  // Shared folder background jobs
  startSharedPathJob(
    { applicationId, provider, sharedPaths, zone = "raw", limit = 200 },
    apiKey,
    tenantId = "default"
  ) {
    return requestJson("/ingestion/shared-paths", {
      method: "POST",
      apiKey,
      tenantId,
      body: {
        application_id: applicationId,
        provider,
        shared_paths: sharedPaths,
        zone,
        limit,
      },
    });
  },

  listJobs(applicationId, apiKey, tenantId = "default") {
    const query = applicationId ? `?application_id=${encodeURIComponent(applicationId)}` : "";
    return requestJson(`/ingestion/jobs${query}`, { apiKey, tenantId });
  },

  getJob(jobId, apiKey, tenantId = "default") {
    return requestJson(`/ingestion/jobs/${encodeURIComponent(jobId)}`, { apiKey, tenantId });
  },

  listDocuments(applicationId, apiKey, tenantId = "default") {
    const query = applicationId ? `?application_id=${encodeURIComponent(applicationId)}` : "";
    return requestJson(`/ingestion/documents${query}`, { apiKey, tenantId });
  },

  getDocumentLinks(documentId, apiKey, tenantId = "default") {
    return requestJson(`/ingestion/documents/${encodeURIComponent(documentId)}/links`, {
      apiKey,
      tenantId,
    });
  },

  linkDocuments(
    { sourceDocumentId, targetDocumentId, relationType = "depends_on", createdBy = "" },
    apiKey,
    tenantId = "default"
  ) {
    return requestJson(`/ingestion/documents/${encodeURIComponent(sourceDocumentId)}/links`, {
      method: "POST",
      apiKey,
      tenantId,
      body: {
        target_document_id: targetDocumentId,
        relation_type: relationType,
        created_by: createdBy,
      },
    });
  },

  unlinkDocuments({ documentId, linkId }, apiKey, tenantId = "default") {
    return requestJson(
      `/ingestion/documents/${encodeURIComponent(documentId)}/links/${encodeURIComponent(linkId)}`,
      { method: "DELETE", apiKey, tenantId }
    );
  },

  // Phase 2 RAG Query & Retrieval
  queryRag(
    {
      applicationId,
      query,
      topK = 5,
      expandLinkedDocuments = true,
      language,
      brand,
      series,
      model,
      technicalSkills,
    },
    apiKey,
    tenantId = "default"
  ) {
    const payload = {
      application_id: applicationId,
      query,
      top_k: Number(topK) || 5,
      expand_linked_documents: Boolean(expandLinkedDocuments),
    };
    if (language) payload.language = language;
    if (brand) payload.brand = brand;
    if (series) payload.series = series;
    if (model) payload.model = model;
    if (technicalSkills && technicalSkills.length > 0) {
      payload.technical_skills = technicalSkills;
    }
    return requestJson("/rag/query", {
      method: "POST",
      apiKey,
      tenantId,
      body: payload,
    });
  },

  async getAsset(uri, applicationId, apiKey, tenantId = "default") {
    const params = new URLSearchParams({ uri, application_id: applicationId });
    const response = await fetch(`${DEFAULT_BASE_URL}/ingestion/assets?${params}`, {
      headers: buildHeaders({ apiKey, tenantId, json: false }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.detail || `Image request failed with HTTP ${response.status}`);
    }
    return response.blob();
  },
};

export default ingestionApi;
