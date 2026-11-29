"""Structured document model produced by the structure-aware parsers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass
class ImageAsset:
    """An image kept exactly as uploaded/embedded (original bytes are never re-encoded)."""

    name: str
    mime_type: str
    data: bytes
    sha256: str = ""

    def __post_init__(self) -> None:
        if not self.sha256:
            self.sha256 = hashlib.sha256(self.data).hexdigest()


@dataclass
class Section:
    heading_path: tuple[str, ...]
    text: str
    page: int | None = None
    image_indexes: list[int] = field(default_factory=list)


@dataclass
class ParsedDocument:
    sections: list[Section]
    images: list[ImageAsset] = field(default_factory=list)
    structured: bool = False
    source_format: str = ""

    def full_text(self) -> str:
        parts = []
        for s in self.sections:
            crumb = " > ".join(s.heading_path)
            parts.append(f"{crumb}\n{s.text}" if crumb else s.text)
        return "\n\n".join(parts)
