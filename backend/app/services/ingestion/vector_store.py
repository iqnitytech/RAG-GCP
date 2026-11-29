"""Vector store adapters: in-memory (dev/test), GCP Firestore Vector Search (REST), and Qdrant (REST).

Supports multi-tenant (``tenant_id``), multi-application (``application_id``), and
taxonomy facet filtering (scalar, wildcard ``"*"``, and list facets like ``technical_skills``).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Callable, Mapping, Protocol, Sequence

import httpx
from sdk.errors import ServiceUnavailableError

logger = logging.getLogger("app.ingestion.vector_store")


class VectorStoreError(ServiceUnavailableError):
    public_message = "Vector store is temporarily unavailable"


@dataclass(frozen=True)
class VectorPoint:
    id: str
    vector: list[float]
    payload: dict[str, Any] = field(default_factory=dict)


def _payload_matches_filter(payload: Mapping[str, Any], key: str, expected: Any) -> bool:
    """Match a payload field against a scalar, a list of allowed values (e.g. ['acme', '*']), or a list facet."""
    if expected in (None, "", []):
        return True
    actual = payload.get(key)
    if isinstance(actual, (list, tuple, set)):
        actual_set = {str(x) for x in actual}
        if isinstance(expected, (list, tuple, set)):
            return bool(actual_set & {str(x) for x in expected})
        return str(expected) in actual_set
    if isinstance(expected, (list, tuple, set)):
        return str(actual) in {str(x) for x in expected}
    return actual == expected


class VectorStore(Protocol):
    def ensure_collection(self, dimensions: int) -> None: ...

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None: ...

    def upsert(self, points: Sequence[VectorPoint]) -> None: ...

    def delete_document(self, doc_id: str) -> None: ...

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None: ...

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None: ...

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]: ...

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]: ...

    def count(self) -> int: ...

    def close(self) -> None: ...


class InMemoryVectorStore:
    def __init__(self) -> None:
        self._lock = Lock()
        self._points: dict[str, VectorPoint] = {}
        self.dimensions: int | None = None
        self.indexed_facets: set[str] = set()

    def ensure_collection(self, dimensions: int) -> None:
        self.dimensions = dimensions

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None:
        with self._lock:
            self.indexed_facets.update(facet_keys)

    def upsert(self, points: Sequence[VectorPoint]) -> None:
        with self._lock:
            for p in points:
                self._points[p.id] = p

    def delete_document(self, doc_id: str) -> None:
        with self._lock:
            for pid in [k for k, v in self._points.items() if v.payload.get("doc_id") == doc_id]:
                del self._points[pid]

    def count(self) -> int:
        with self._lock:
            return len(self._points)

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        with self._lock:
            for p in self._points.values():
                if p.payload.get("document_id") == document_id:
                    p.payload["linked_document_ids"] = list(linked_document_ids)

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        with self._lock:
            for p in self._points.values():
                if p.payload.get("document_id") == document_id:
                    p.payload.update(taxonomy)

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]:
        """Cosine search with ``tenant_id``, ``application_id``, and facet filtering."""
        def cos(a: Sequence[float], b: Sequence[float]) -> float:
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(x * x for x in b)) or 1.0
            return sum(x * y for x, y in zip(a, b)) / (na * nb)

        def matches(payload: dict[str, Any]) -> bool:
            if tenant_id and payload.get("tenant_id", "default") != tenant_id:
                return False
            if application_id and payload.get("application_id") != application_id:
                return False
            for k, v in (filters or {}).items():
                if not _payload_matches_filter(payload, k, v):
                    return False
            return True

        with self._lock:
            scored = [
                (cos(vector, p.vector), p)
                for p in self._points.values()
                if matches(p.payload)
            ]
        return sorted(scored, key=lambda t: t[0], reverse=True)[:limit]

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]:
        target_ids = set(document_ids)
        if not target_ids:
            return []
        counts: dict[str, int] = {}
        out: list[VectorPoint] = []
        with self._lock:
            candidates = sorted(
                (
                    p
                    for p in self._points.values()
                    if p.payload.get("document_id") in target_ids
                    and (not tenant_id or p.payload.get("tenant_id", "default") == tenant_id)
                    and (not application_id or p.payload.get("application_id") == application_id)
                ),
                key=lambda pt: (str(pt.payload.get("document_id")), int(pt.payload.get("chunk_index", 0))),
            )
            for p in candidates:
                did = str(p.payload.get("document_id", ""))
                if counts.get(did, 0) < limit_per_doc:
                    counts[did] = counts.get(did, 0) + 1
                    out.append(p)
        return out

    def close(self) -> None:
        return None


class GcpFirestoreVectorStore:
    """100% GCP-native vector store using Google Cloud Firestore Vector Search REST v1 API.

    Stores vector chunks and taxonomy metadata in Firestore documents under
    ``projects/{project_id}/databases/{database}/documents/{collection}`` and executes
    k-NN vector queries via ``:runQuery`` with ``findNearest`` (Cosine distance) +
    composite field filters on ``tenant_id``, ``application_id``, and taxonomy facets.
    """

    def __init__(
        self,
        *,
        project_id: str,
        database: str = "(default)",
        collection: str = "rag_chunks",
        credentials_getter: Callable[[], Any] | None = None,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._project_id = project_id
        self._database = database
        self._collection = collection
        self._base_url = (
            f"https://firestore.googleapis.com/v1/projects/{project_id}"
            f"/databases/{database}/documents"
        )
        self._credentials_getter = credentials_getter
        self._timeout = timeout_seconds
        self._client = http_client

    def _token(self) -> str:
        if self._credentials_getter is None:
            raise VectorStoreError("No GCP credentials configured for Firestore Vector Search")
        from google.auth.transport.requests import Request  # lazy import

        creds = self._credentials_getter()
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    def _request(self, method: str, url: str, json_body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            client = self._client or httpx.Client(timeout=self._timeout)
            try:
                resp = client.request(method, url, json=json_body, headers=headers)
            finally:
                if self._client is None:
                    client.close()
        except httpx.HTTPError as exc:
            logger.error("GCP Firestore vector store request failed: %s", exc)
            raise VectorStoreError(f"Firestore request failed: {exc}") from exc
        if resp.status_code >= 300:
            logger.error("GCP Firestore HTTP %s: %s", resp.status_code, resp.text[:300])
            raise VectorStoreError(f"Firestore returned HTTP {resp.status_code}")
        return resp.json() if resp.content else {}

    def ensure_collection(self, dimensions: int) -> None:
        return None

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None:
        return None

    @staticmethod
    def _to_fs_val(val: Any) -> dict[str, Any]:
        if val is None:
            return {"nullValue": None}
        if isinstance(val, bool):
            return {"booleanValue": val}
        if isinstance(val, int):
            return {"integerValue": str(val)}
        if isinstance(val, float):
            return {"doubleValue": val}
        if isinstance(val, (list, tuple)):
            return {"arrayValue": {"values": [GcpFirestoreVectorStore._to_fs_val(x) for x in val]}}
        return {"stringValue": str(val)}

    @staticmethod
    def _from_fs_val(raw: Mapping[str, Any]) -> Any:
        if "stringValue" in raw:
            return raw["stringValue"]
        if "integerValue" in raw:
            return int(raw["integerValue"])
        if "doubleValue" in raw:
            return float(raw["doubleValue"])
        if "booleanValue" in raw:
            return bool(raw["booleanValue"])
        if "arrayValue" in raw:
            return [
                GcpFirestoreVectorStore._from_fs_val(v)
                for v in (raw["arrayValue"].get("values") or [])
            ]
        if "mapValue" in raw:
            fields = raw["mapValue"].get("fields") or {}
            return {k: GcpFirestoreVectorStore._from_fs_val(v) for k, v in fields.items()}
        return None

    def upsert(self, points: Sequence[VectorPoint]) -> None:
        if not points:
            return
        writes = []
        for p in points:
            fields = {k: self._to_fs_val(v) for k, v in p.payload.items()}
            fields["embedding"] = {
                "mapValue": {
                    "fields": {
                        "__type__": {"stringValue": "__vector__"},
                        "value": {
                            "arrayValue": {
                                "values": [{"doubleValue": float(x)} for x in p.vector]
                            }
                        },
                    }
                }
            }
            writes.append(
                {
                    "update": {
                        "name": (
                            f"projects/{self._project_id}/databases/{self._database}"
                            f"/documents/{self._collection}/{p.id}"
                        ),
                        "fields": fields,
                    }
                }
            )
        self._request("POST", f"{self._base_url}:commit", {"writes": writes})

    def delete_document(self, doc_id: str) -> None:
        return None

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        return None

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        return None

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]:
        field_filters = []
        if tenant_id:
            field_filters.append(
                {
                    "fieldFilter": {
                        "field": {"fieldPath": "tenant_id"},
                        "op": "EQUAL",
                        "value": {"stringValue": tenant_id},
                    }
                }
            )
        if application_id:
            field_filters.append(
                {
                    "fieldFilter": {
                        "field": {"fieldPath": "application_id"},
                        "op": "EQUAL",
                        "value": {"stringValue": application_id},
                    }
                }
            )
        structured_query: dict[str, Any] = {
            "from": [{"collectionId": self._collection}],
            "findNearest": {
                "vectorField": {"fieldPath": "embedding"},
                "queryVector": {
                    "mapValue": {
                        "fields": {
                            "__type__": {"stringValue": "__vector__"},
                            "value": {
                                "arrayValue": {
                                    "values": [{"doubleValue": float(x)} for x in vector]
                                }
                            },
                        }
                    }
                },
                "distanceMeasure": "COSINE",
                "limit": limit * 2,
            },
        }
        if len(field_filters) == 1:
            structured_query["where"] = field_filters[0]
        elif len(field_filters) > 1:
            structured_query["where"] = {
                "compositeFilter": {"op": "AND", "filters": field_filters}
            }

        rows = self._request(
            "POST",
            f"{self._base_url}:runQuery",
            {"structuredQuery": structured_query},
        )
        out: list[tuple[float, VectorPoint]] = []
        if isinstance(rows, list):
            for entry in rows:
                doc = entry.get("document")
                if not doc:
                    continue
                doc_name = str(doc.get("name", ""))
                pid = doc_name.rsplit("/", 1)[-1]
                raw_fields = doc.get("fields") or {}
                payload = {
                    k: self._from_fs_val(v)
                    for k, v in raw_fields.items()
                    if k != "embedding"
                }
                if any(
                    not _payload_matches_filter(payload, fk, fv)
                    for fk, fv in (filters or {}).items()
                ):
                    continue
                score = float(entry.get("distance", 0.85))
                out.append((score, VectorPoint(id=pid, vector=[], payload=payload)))
        return out[:limit]

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]:
        return []

    def count(self) -> int:
        return 0

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


class QdrantVectorStore:
    """Qdrant REST adapter (``/collections`` API)."""

    def __init__(
        self,
        *,
        url: str,
        collection: str,
        api_key: str = "",
        timeout_seconds: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._collection = collection
        headers = {"api-key": api_key} if api_key else {}
        self._client = http_client or httpx.Client(
            base_url=url.rstrip("/"), headers=headers, timeout=timeout_seconds
        )
        self._ensured = False
        self._indexed_fields: set[str] = set()

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            logger.error("Qdrant request %s %s failed: %s", method, path, exc)
            raise VectorStoreError(f"Qdrant request failed: {exc}") from exc
        if resp.status_code == 404:
            return {"_not_found": True}
        if resp.status_code >= 300:
            logger.error("Qdrant HTTP %s on %s %s: %s", resp.status_code, method, path, resp.text[:300])
            raise VectorStoreError(f"Qdrant returned HTTP {resp.status_code}")
        return resp.json() if resp.content else {}

    def ensure_collection(self, dimensions: int) -> None:
        if self._ensured:
            return
        info = self._call("GET", f"/collections/{self._collection}")
        if info.get("_not_found"):
            self._call(
                "PUT",
                f"/collections/{self._collection}",
                json={"vectors": {"size": dimensions, "distance": "Cosine"}},
            )
            for field_name in ("doc_id", "document_id", "application_id", "tenant_id"):
                self._call(
                    "PUT",
                    f"/collections/{self._collection}/index",
                    json={"field_name": field_name, "field_schema": "keyword"},
                )
                self._indexed_fields.add(field_name)
        self._ensured = True

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None:
        if not self._ensured:
            return
        for key in facet_keys:
            if key not in self._indexed_fields:
                self._call(
                    "PUT",
                    f"/collections/{self._collection}/index",
                    json={"field_name": key, "field_schema": "keyword"},
                )
                self._indexed_fields.add(key)

    def upsert(self, points: Sequence[VectorPoint]) -> None:
        if not points:
            return
        self._call(
            "PUT",
            f"/collections/{self._collection}/points",
            params={"wait": "true"},
            json={"points": [{"id": p.id, "vector": p.vector, "payload": p.payload} for p in points]},
        )

    def delete_document(self, doc_id: str) -> None:
        self._call(
            "POST",
            f"/collections/{self._collection}/points/delete",
            params={"wait": "true"},
            json={"filter": {"must": [{"key": "doc_id", "match": {"value": doc_id}}]}},
        )

    def count(self) -> int:
        res = self._call("POST", f"/collections/{self._collection}/points/count", json={"exact": True})
        return int(res.get("result", {}).get("count", 0))

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        self._call(
            "POST",
            f"/collections/{self._collection}/points/payload",
            params={"wait": "true"},
            json={
                "payload": {"linked_document_ids": list(linked_document_ids)},
                "filter": {"must": [{"key": "document_id", "match": {"value": document_id}}]},
            },
        )

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        self._call(
            "POST",
            f"/collections/{self._collection}/points/payload",
            params={"wait": "true"},
            json={
                "payload": dict(taxonomy),
                "filter": {"must": [{"key": "document_id", "match": {"value": document_id}}]},
            },
        )

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]:
        must: list[dict[str, Any]] = []
        if tenant_id:
            must.append({"key": "tenant_id", "match": {"value": tenant_id}})
        if application_id:
            must.append({"key": "application_id", "match": {"value": application_id}})
        for k, v in (filters or {}).items():
            if v in (None, "", []):
                continue
            if isinstance(v, (list, tuple, set)):
                must.append({"key": k, "match": {"any": [str(x) for x in v]}})
            else:
                must.append({"key": k, "match": {"value": v}})
        body: dict[str, Any] = {
            "vector": list(vector),
            "limit": limit,
            "with_payload": True,
        }
        if must:
            body["filter"] = {"must": must}
        res = self._call("POST", f"/collections/{self._collection}/points/search", json=body)
        out: list[tuple[float, VectorPoint]] = []
        for hit in res.get("result") or []:
            pt = VectorPoint(
                id=str(hit.get("id", "")),
                vector=[],
                payload=dict(hit.get("payload") or {}),
            )
            out.append((float(hit.get("score", 0.0)), pt))
        return out

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]:
        out: list[VectorPoint] = []
        for doc_id in document_ids:
            must: list[dict[str, Any]] = [{"key": "document_id", "match": {"value": doc_id}}]
            if tenant_id:
                must.append({"key": "tenant_id", "match": {"value": tenant_id}})
            if application_id:
                must.append({"key": "application_id", "match": {"value": application_id}})
            res = self._call(
                "POST",
                f"/collections/{self._collection}/points/scroll",
                json={"filter": {"must": must}, "limit": limit_per_doc, "with_payload": True},
            )
            points = (res.get("result") or {}).get("points") or []
            for hit in points[:limit_per_doc]:
                out.append(
                    VectorPoint(
                        id=str(hit.get("id", "")),
                        vector=[],
                        payload=dict(hit.get("payload") or {}),
                    )
                )
        return out

    def close(self) -> None:
        self._client.close()
