"""Structured and unstructured document model produced by the adaptive parsers."""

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
    chunk_type: str = "section"  # "table_summary" | "entity_group" | "section" | "page_layout"
    entity_key: str = ""
    table_columns: list[str] = field(default_factory=list)
    row_count: int = 0
    layout_type: str = ""  # "tabular" | "hierarchical_heading" | "page_block" | "prose"


@dataclass
class ParsedDocument:
    sections: list[Section]
    images: list[ImageAsset] = field(default_factory=list)
    structured: bool = False
    source_format: str = ""
    is_tabular_or_entity: bool = False

    def full_text(self) -> str:
        parts = []
        for s in self.sections:
            crumb = " > ".join(s.heading_path)
            parts.append(f"{crumb}\n{s.text}" if crumb else s.text)
        return "\n\n".join(parts)
