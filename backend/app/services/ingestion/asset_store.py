"""Original-image storage (images are kept exactly as uploaded, never re-encoded).

``GcsAssetStore`` writes to Google Cloud Storage (production); ``LocalAssetStore`` writes to disk
(development / tests). Keys are content-addressed (sha256) so identical images are stored once.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

from sdk.errors import BadRequestError


class AssetStore(Protocol):
    def put(self, *, key: str, data: bytes, mime_type: str) -> str:
        """Store ``data`` unchanged under ``key`` and return a durable URI."""
        ...


def asset_key(tenant_id: str, application_id: str, document_id: str, sha256: str, name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[-80:] or "image"
    return f"{tenant_id}/{application_id}/{document_id}/{sha256[:16]}_{safe}"


class LocalAssetStore:
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def put(self, *, key: str, data: bytes, mime_type: str) -> str:
        target = (self._root / key).resolve()
        try:
            target.relative_to(self._root)
        except ValueError as exc:
            raise BadRequestError("Asset key escapes root", public_message="Invalid asset key") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(data)
        return f"local://{key}"


class GcsAssetStore:
    def __init__(self, storage, prefix: str = "assets") -> None:  # noqa: ANN001 - StorageService
        self._storage = storage
        self._prefix = prefix.strip("/")

    def put(self, *, key: str, data: bytes, mime_type: str) -> str:
        return self._storage.upload_bytes(f"{self._prefix}/{key}", data, mime_type)
