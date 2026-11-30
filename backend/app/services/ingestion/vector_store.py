"""Vector store adapters: in-memory (dev/test), GCP Firestore Vector Search (REST), and Qdrant (REST).

Supports multi-tenant (``tenant_id``), multi-application (``application_id``), and
taxonomy facet filtering (scalar, wildcard ``"*"``, and list facets like ``technical_skills``).
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Mapping, Protocol, Sequence

import httpx
from sdk.errors import ServiceUnavailableError

logger = logging.getLogger("app.ingestion.vector_store")

# Firestore result field that carries the cosine distance returned by ``findNearest``.
_FS_DISTANCE_FIELD = "_vector_distance"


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

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]: ...

    def count(self) -> int: ...

    def close(self) -> None: ...


class InMemoryVectorStore:
    def __init__(self, collection: str = "rag_chunks") -> None:
        self._lock = Lock()
        self.collection = collection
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

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]:
        if not doc_id or page is None:
            return []
        with self._lock:
            pts = [
                p
                for p in self._points.values()
                if p.payload.get("doc_id") == doc_id
                and p.payload.get("page") == page
                and (not tenant_id or p.payload.get("tenant_id", "default") == tenant_id)
                and (not application_id or p.payload.get("application_id") == application_id)
            ]
        pts.sort(key=lambda pt: int(pt.payload.get("chunk_index", 0) or 0))
        return pts[:limit]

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
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout_seconds)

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
            resp = self._client.request(method, url, json=json_body, headers=headers)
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
            safe_vec = list(p.vector)
            if safe_vec and not any(x != 0.0 for x in safe_vec):
                safe_vec[0] = 1.0
            fields["embedding"] = {
                "mapValue": {
                    "fields": {
                        "__type__": {"stringValue": "__vector__"},
                        "value": {
                            "arrayValue": {
                                "values": [{"doubleValue": float(x)} for x in safe_vec]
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
        page_size = 500
        offset = 0
        document_names: list[str] = []
        while True:
            rows = self._request(
                "POST",
                f"{self._base_url}:runQuery",
                {
                    "structuredQuery": {
                        "from": [{"collectionId": self._collection}],
                        "where": {
                            "fieldFilter": {
                                "field": {"fieldPath": "doc_id"},
                                "op": "EQUAL",
                                "value": {"stringValue": doc_id},
                            }
                        },
                        "limit": page_size,
                        "offset": offset,
                    }
                },
            )
            page_names = [
                str(entry["document"]["name"])
                for entry in rows
                if entry.get("document", {}).get("name")
            ] if isinstance(rows, list) else []
            document_names.extend(page_names)
            if len(page_names) < page_size:
                break
            offset += len(page_names)

        for start in range(0, len(document_names), page_size):
            writes = [{"delete": name} for name in document_names[start : start + page_size]]
            self._request("POST", f"{self._base_url}:commit", {"writes": writes})

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        self._patch_document_fields(document_id, {"linked_document_ids": list(linked_document_ids)})

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        if taxonomy:
            self._patch_document_fields(document_id, dict(taxonomy))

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
                # Ask Firestore to return the real cosine distance (otherwise it is omitted and
                # every hit looks identical, so the hybrid rerank cannot prefer the best chunk).
                "distanceResultField": _FS_DISTANCE_FIELD,
                "limit": min(1000, limit * (4 if filters else 2)),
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
            for rank, entry in enumerate(rows):
                doc = entry.get("document")
                if not doc:
                    continue
                doc_name = str(doc.get("name", ""))
                pid = doc_name.rsplit("/", 1)[-1]
                raw_fields = doc.get("fields") or {}
                payload = {
                    k: self._from_fs_val(v)
                    for k, v in raw_fields.items()
                    if k not in ("embedding", _FS_DISTANCE_FIELD)
                }
                if any(
                    not _payload_matches_filter(payload, fk, fv)
                    for fk, fv in (filters or {}).items()
                ):
                    continue
                distance = self._from_fs_val(raw_fields.get(_FS_DISTANCE_FIELD, {}))
                if isinstance(distance, (int, float)):
                    score = 1.0 - float(distance)  # COSINE distance = 1 - cosine similarity
                else:  # defensive: keep Firestore's nearest-first order if the field is missing
                    score = max(0.0, 1.0 - rank * 0.01)
                out.append((score, VectorPoint(id=pid, vector=[], payload=payload)))
        return out[:limit]

    def _query_docs(
        self, equals: Mapping[str, str], limit: int = 500
    ) -> list[tuple[str, dict[str, Any]]]:
        """Plain equality query (no vector index needed) -> ``[(document_name, payload), ...]``."""
        flt = [
            {
                "fieldFilter": {
                    "field": {"fieldPath": k},
                    "op": "EQUAL",
                    "value": {"stringValue": v},
                }
            }
            for k, v in equals.items()
        ]
        sq: dict[str, Any] = {"from": [{"collectionId": self._collection}], "limit": limit}
        if len(flt) == 1:
            sq["where"] = flt[0]
        elif flt:
            sq["where"] = {"compositeFilter": {"op": "AND", "filters": flt}}
        rows = self._request("POST", f"{self._base_url}:runQuery", {"structuredQuery": sq})
        docs: list[tuple[str, dict[str, Any]]] = []
        if isinstance(rows, list):
            for entry in rows:
                doc = entry.get("document")
                if not doc:
                    continue
                payload = {
                    k: self._from_fs_val(v)
                    for k, v in (doc.get("fields") or {}).items()
                    if k != "embedding"
                }
                docs.append((str(doc.get("name", "")), payload))
        return docs

    def _patch_document_fields(self, document_id: str, updates: Mapping[str, Any]) -> None:
        """Update only ``updates`` on every chunk of ``document_id`` (no re-embedding)."""
        names = [n for n, _ in self._query_docs({"document_id": document_id}, limit=10000)]
        for start in range(0, len(names), 400):
            writes = [
                {
                    "update": {
                        "name": name,
                        "fields": {k: self._to_fs_val(v) for k, v in updates.items()},
                    },
                    "updateMask": {"fieldPaths": list(updates.keys())},
                }
                for name in names[start : start + 400]
            ]
            self._request("POST", f"{self._base_url}:commit", {"writes": writes})

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]:
        out: list[VectorPoint] = []
        for did in document_ids:
            equals = {"document_id": did}
            if tenant_id:
                equals["tenant_id"] = tenant_id
            if application_id:
                equals["application_id"] = application_id
            docs = self._query_docs(equals, limit=max(limit_per_doc * 10, 20))
            docs.sort(key=lambda d: int(d[1].get("chunk_index", 0) or 0))
            for name, payload in docs[:limit_per_doc]:
                out.append(VectorPoint(id=name.rsplit("/", 1)[-1], vector=[], payload=payload))
        return out

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]:
        """Fetch all sibling chunks from the same ``(doc_id, page)`` using the single-field ``page`` index."""
        if not doc_id or page is None:
            return []
        sq_page: dict[str, Any] = {
            "from": [{"collectionId": self._collection}],
            "where": {
                "fieldFilter": {
                    "field": {"fieldPath": "page"},
                    "op": "EQUAL",
                    "value": {"integerValue": str(int(page))},
                }
            },
            "limit": max(limit * 2, 50),
        }
        rows = self._request("POST", f"{self._base_url}:runQuery", {"structuredQuery": sq_page})
        pts: list[VectorPoint] = []
        if isinstance(rows, list):
            for entry in rows:
                doc = entry.get("document")
                if not doc:
                    continue
                payload = {
                    k: self._from_fs_val(v)
                    for k, v in (doc.get("fields") or {}).items()
                    if k != "embedding"
                }
                if payload.get("doc_id") != doc_id:
                    continue
                if tenant_id and payload.get("tenant_id", "default") != tenant_id:
                    continue
                if application_id and payload.get("application_id") != application_id:
                    continue
                pid = str(doc.get("name", "")).rsplit("/", 1)[-1]
                pts.append(VectorPoint(id=pid, vector=[], payload=payload))
        pts.sort(key=lambda pt: int(pt.payload.get("chunk_index", 0) or 0))
        return pts[:limit]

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

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]:
        if not doc_id or page is None:
            return []
        must: list[dict[str, Any]] = [
            {"key": "doc_id", "match": {"value": doc_id}},
            {"key": "page", "match": {"value": int(page)}},
        ]
        if tenant_id:
            must.append({"key": "tenant_id", "match": {"value": tenant_id}})
        if application_id:
            must.append({"key": "application_id", "match": {"value": application_id}})
        res = self._call(
            "POST",
            f"/collections/{self._collection}/points/scroll",
            json={"filter": {"must": must}, "limit": limit, "with_payload": True},
        )
        points = (res.get("result") or {}).get("points") or []
        out = [
            VectorPoint(
                id=str(hit.get("id", "")),
                vector=[],
                payload=dict(hit.get("payload") or {}),
            )
            for hit in points
        ]
        out.sort(key=lambda pt: int(pt.payload.get("chunk_index", 0) or 0))
        return out[:limit]

    def close(self) -> None:
        self._client.close()


class LocalQdrantVectorStore:
    """Durable on-disk local Qdrant-compatible Vector DB (SQLite WAL + Cosine VSS + JSON payload indexes).

    Gives each tenant its own physical ``.sqlite3`` Qdrant database file on disk
    (e.g. ``backend/.qdrant_db/technical.sqlite3``, ``sales.sqlite3``, ``product.sqlite3``)
    so vectors, collections, links, and taxonomy facets persist across server restarts without
    requiring an external Docker container.
    """

    def __init__(
        self,
        *,
        db_path: str | Path,
        collection: str = "rag_chunks",
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.collection = collection
        self._lock = Lock()
        self._points: dict[str, VectorPoint] = {}
        self.dimensions: int | None = None
        self.indexed_facets: set[str] = set()
        self._init_db()
        self._load_points()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS qdrant_collections (
                    collection_name TEXT PRIMARY KEY,
                    dimensions INTEGER NOT NULL,
                    distance TEXT NOT NULL DEFAULT 'Cosine',
                    indexed_facets_json TEXT NOT NULL DEFAULT '[]'
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS qdrant_points (
                    collection_name TEXT NOT NULL,
                    point_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    application_id TEXT NOT NULL DEFAULT 'CPQ',
                    document_id TEXT NOT NULL DEFAULT '',
                    doc_id TEXT NOT NULL DEFAULT '',
                    vector_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (collection_name, point_id)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qdrant_tenant_app ON qdrant_points(collection_name, tenant_id, application_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qdrant_document_id ON qdrant_points(collection_name, document_id);"
            )
            conn.commit()

    def _load_points(self) -> None:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "SELECT dimensions, indexed_facets_json FROM qdrant_collections WHERE collection_name = ?",
                (self.collection,),
            )
            row = cur.fetchone()
            if row:
                self.dimensions = int(row[0])
                try:
                    self.indexed_facets = set(json.loads(row[1]))
                except Exception:
                    self.indexed_facets = set()
            pt_cur = conn.execute(
                "SELECT point_id, vector_json, payload_json FROM qdrant_points WHERE collection_name = ?",
                (self.collection,),
            )
            for pid, vec_str, pay_str in pt_cur.fetchall():
                try:
                    vec = [float(x) for x in json.loads(vec_str)]
                    payload = dict(json.loads(pay_str))
                    self._points[str(pid)] = VectorPoint(id=str(pid), vector=vec, payload=payload)
                except Exception:
                    continue

    def ensure_collection(self, dimensions: int) -> None:
        self.dimensions = dimensions
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO qdrant_collections(collection_name, dimensions, distance, indexed_facets_json)
                VALUES (?, ?, 'Cosine', ?)
                ON CONFLICT(collection_name) DO UPDATE SET dimensions = excluded.dimensions;
                """,
                (self.collection, dimensions, json.dumps(sorted(self.indexed_facets))),
            )
            conn.commit()

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None:
        with self._lock:
            self.indexed_facets.update(facet_keys)
            facets_json = json.dumps(sorted(self.indexed_facets))
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO qdrant_collections(collection_name, dimensions, distance, indexed_facets_json)
                    VALUES (?, ?, 'Cosine', ?)
                    ON CONFLICT(collection_name) DO UPDATE SET indexed_facets_json = excluded.indexed_facets_json;
                    """,
                    (self.collection, self.dimensions or 768, facets_json),
                )
                conn.commit()

    def upsert(self, points: Sequence[VectorPoint]) -> None:
        if not points:
            return
        with self._lock, self._connect() as conn:
            for p in points:
                self._points[p.id] = p
                conn.execute(
                    """
                    INSERT INTO qdrant_points(
                        collection_name, point_id, tenant_id, application_id, document_id, doc_id, vector_json, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(collection_name, point_id) DO UPDATE SET
                        tenant_id = excluded.tenant_id,
                        application_id = excluded.application_id,
                        document_id = excluded.document_id,
                        doc_id = excluded.doc_id,
                        vector_json = excluded.vector_json,
                        payload_json = excluded.payload_json;
                    """,
                    (
                        self.collection,
                        p.id,
                        str(p.payload.get("tenant_id", "default")),
                        str(p.payload.get("application_id", "CPQ")),
                        str(p.payload.get("document_id", "")),
                        str(p.payload.get("doc_id", "")),
                        json.dumps(p.vector),
                        json.dumps(p.payload, ensure_ascii=False),
                    ),
                )
            conn.commit()

    def delete_document(self, doc_id: str) -> None:
        with self._lock, self._connect() as conn:
            for pid in [k for k, v in self._points.items() if v.payload.get("doc_id") == doc_id]:
                del self._points[pid]
            conn.execute(
                "DELETE FROM qdrant_points WHERE collection_name = ? AND doc_id = ?",
                (self.collection, doc_id),
            )
            conn.commit()

    def count(self) -> int:
        with self._lock:
            return len(self._points)

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        with self._lock, self._connect() as conn:
            for p in self._points.values():
                if p.payload.get("document_id") == document_id:
                    p.payload["linked_document_ids"] = list(linked_document_ids)
                    conn.execute(
                        "UPDATE qdrant_points SET payload_json = ? WHERE collection_name = ? AND point_id = ?",
                        (json.dumps(p.payload, ensure_ascii=False), self.collection, p.id),
                    )
            conn.commit()

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            for p in self._points.values():
                if p.payload.get("document_id") == document_id:
                    p.payload.update(taxonomy)
                    conn.execute(
                        "UPDATE qdrant_points SET payload_json = ? WHERE collection_name = ? AND point_id = ?",
                        (json.dumps(p.payload, ensure_ascii=False), self.collection, p.id),
                    )
            conn.commit()

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]:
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

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]:
        if not doc_id or page is None:
            return []
        with self._lock:
            pts = [
                p
                for p in self._points.values()
                if p.payload.get("doc_id") == doc_id
                and p.payload.get("page") == page
                and (not tenant_id or p.payload.get("tenant_id", "default") == tenant_id)
                and (not application_id or p.payload.get("application_id") == application_id)
            ]
        pts.sort(key=lambda pt: int(pt.payload.get("chunk_index", 0) or 0))
        return pts[:limit]

    def close(self) -> None:
        return None


class _MergedPointsView:
    """Read-only view across all per-tenant in-memory vector stores for diagnostics/tests."""

    def __init__(self, router: "MultiTenantVectorStoreRouter") -> None:
        self._router = router

    def values(self) -> list[VectorPoint]:
        out: list[VectorPoint] = []
        for store in self._router.stores.values():
            pts = getattr(store, "_points", None)
            if isinstance(pts, dict):
                out.extend(pts.values())
        return out


class MultiTenantVectorStoreRouter:
    """Routes each ``tenant_id`` to its own dedicated Vector DB / collection (configured via ``.env``).

    - ``technical`` -> ``TECHNICAL_VECTOR_COLLECTION`` (e.g. ``rag_chunks_technical``)
    - ``sales``     -> ``SALES_VECTOR_COLLECTION``     (e.g. ``rag_chunks_sales``)
    - ``product``   -> ``PRODUCT_VECTOR_COLLECTION``   (e.g. ``rag_chunks_product``)
    - any other tenant -> ``rag_chunks_<tenant_id>``
    """

    def __init__(
        self,
        store_factory: Callable[[str, str], VectorStore],
        collection_resolver: Callable[[str], str],
    ) -> None:
        self._lock = Lock()
        self._store_factory = store_factory
        self._collection_resolver = collection_resolver
        self.stores: dict[str, VectorStore] = {}
        self._dimensions: int | None = None
        self._facet_keys: set[str] = set()
        self._points = _MergedPointsView(self)

    def collection_for_tenant(self, tenant_id: str | None) -> str:
        clean = (tenant_id or "default").strip().lower() or "default"
        return self._collection_resolver(clean)

    def store_for_tenant(self, tenant_id: str | None) -> VectorStore:
        clean = (tenant_id or "default").strip().lower() or "default"
        with self._lock:
            store = self.stores.get(clean)
            if store is None:
                coll = self._collection_resolver(clean)
                store = self._store_factory(clean, coll)
                if self._dimensions is not None:
                    store.ensure_collection(self._dimensions)
                if self._facet_keys:
                    store.ensure_facet_indexes(sorted(self._facet_keys))
                self.stores[clean] = store
            return store

    def ensure_collection(self, dimensions: int) -> None:
        self._dimensions = dimensions
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.ensure_collection(dimensions)

    def ensure_facet_indexes(self, facet_keys: Sequence[str]) -> None:
        self._facet_keys.update(facet_keys)
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.ensure_facet_indexes(facet_keys)

    def upsert(self, points: Sequence[VectorPoint]) -> None:
        by_tenant: dict[str, list[VectorPoint]] = {}
        for pt in points:
            tid = str(pt.payload.get("tenant_id", "default")).strip().lower() or "default"
            by_tenant.setdefault(tid, []).append(pt)
        for tid, group in by_tenant.items():
            store = self.store_for_tenant(tid)
            if self._dimensions is not None:
                store.ensure_collection(self._dimensions)
            if self._facet_keys:
                store.ensure_facet_indexes(sorted(self._facet_keys))
            store.upsert(group)

    def delete_document(self, doc_id: str) -> None:
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.delete_document(doc_id)

    def set_links(self, document_id: str, linked_document_ids: Sequence[str]) -> None:
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.set_links(document_id, linked_document_ids)

    def set_taxonomy(self, document_id: str, taxonomy: Mapping[str, Any]) -> None:
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.set_taxonomy(document_id, taxonomy)

    def search(
        self,
        vector: Sequence[float],
        limit: int = 5,
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[float, VectorPoint]]:
        store = self.store_for_tenant(tenant_id)
        return store.search(
            vector,
            limit=limit,
            tenant_id=tenant_id,
            application_id=application_id,
            filters=filters,
        )

    def get_by_document_ids(
        self,
        document_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit_per_doc: int = 2,
    ) -> list[VectorPoint]:
        store = self.store_for_tenant(tenant_id)
        return store.get_by_document_ids(
            document_ids,
            tenant_id=tenant_id,
            application_id=application_id,
            limit_per_doc=limit_per_doc,
        )

    def get_page_siblings(
        self,
        *,
        doc_id: str,
        page: int,
        tenant_id: str | None = None,
        application_id: str | None = None,
        limit: int = 30,
    ) -> list[VectorPoint]:
        store = self.store_for_tenant(tenant_id)
        if hasattr(store, "get_page_siblings"):
            return store.get_page_siblings(
                doc_id=doc_id,
                page=page,
                tenant_id=tenant_id,
                application_id=application_id,
                limit=limit,
            )
        return []

    def count(self, tenant_id: str | None = None) -> int:
        if tenant_id is not None:
            return self.store_for_tenant(tenant_id).count()
        with self._lock:
            stores = list(self.stores.values())
        return sum(s.count() for s in stores)

    def close(self) -> None:
        with self._lock:
            stores = list(self.stores.values())
        for s in stores:
            s.close()
