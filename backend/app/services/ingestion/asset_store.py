"""Original-image storage (images are kept exactly as uploaded, never re-encoded).

``GcsAssetStore`` writes to Google Cloud Storage (production); ``LocalAssetStore`` writes to disk
(development / tests). Keys are content-addressed (sha256) so identical images are stored once.
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Protocol

from sdk.errors import BadRequestError, NotFoundError


class AssetStore(Protocol):
    def put(self, *, key: str, data: bytes, mime_type: str) -> str:
        """Store ``data`` unchanged under ``key`` and return a durable URI."""
        ...

    def get(
        self,
        *,
        uri: str,
        tenant_id: str,
        application_id: str,
    ) -> tuple[bytes, str]:
        """Return a stored image only when its URI belongs to this tenant and application."""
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

    def get(
        self,
        *,
        uri: str,
        tenant_id: str,
        application_id: str,
    ) -> tuple[bytes, str]:
        if not uri.startswith("local://"):
            raise NotFoundError("Asset not found")

        key = uri.removeprefix("local://")
        tenant_app_root = (self._root / tenant_id / application_id).resolve()
        target = (self._root / key).resolve()
        try:
            target.relative_to(tenant_app_root)
            target.relative_to(self._root)
        except ValueError as exc:
            raise NotFoundError("Asset not found") from exc

        try:
            if not target.is_file():
                raise NotFoundError("Asset not found")
            return target.read_bytes(), _guess_mime_type(target.name)
        except FileNotFoundError as exc:
            raise NotFoundError("Asset not found") from exc


class GcsAssetStore:
    def __init__(
        self,
        storage,
        *,
        bucket_name: str,
        prefix: str = "assets",
    ) -> None:  # noqa: ANN001 - StorageService
        self._storage = storage
        self._bucket_name = bucket_name
        self._prefix = prefix.strip("/")

    def put(self, *, key: str, data: bytes, mime_type: str) -> str:
        return self._storage.upload_bytes(f"{self._prefix}/{key}", data, mime_type)

    def get(
        self,
        *,
        uri: str,
        tenant_id: str,
        application_id: str,
    ) -> tuple[bytes, str]:
        if not uri.startswith("gs://"):
            raise NotFoundError("Asset not found")

        bucket_and_object = uri.removeprefix("gs://").split("/", 1)
        if len(bucket_and_object) != 2 or bucket_and_object[0] != self._bucket_name:
            raise NotFoundError("Asset not found")

        object_name = bucket_and_object[1]
        prefix = f"{self._prefix}/" if self._prefix else ""
        tenant_app_prefix = f"{prefix}{tenant_id}/{application_id}/"
        if not object_name.startswith(tenant_app_prefix):
            raise NotFoundError("Asset not found")

        data = self._storage.download_bytes(object_name)
        return data, _guess_mime_type(object_name)


def _guess_mime_type(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"
