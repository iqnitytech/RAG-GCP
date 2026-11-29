"""Structure-aware chunking.

* **Structured documents** (headings / slides / sheets / row batches): one chunk per section when it
  fits; tiny sibling sections are merged; oversized sections are split with a sliding window.
  Every chunk keeps its heading path (``Chapter > Section``), page and linked image refs, and the
  breadcrumb is prepended to the text that is embedded (contextual chunk headers).
* **Unstructured text**: recursive paragraph -> line -> sentence -> word splitting with overlap.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator

from app.services.ingestion.chunker import chunk_text
from app.services.ingestion.structure import ParsedDocument

MIN_BODY_BUDGET = 200


@dataclass(frozen=True)
class Chunk:
    text: str  # raw chunk text (stored + shown to the LLM)
    embed_text: str  # text actually embedded (breadcrumb + text)
    heading_path: tuple[str, ...] = ()
    page: int | None = None
    image_indexes: tuple[int, ...] = field(default_factory=tuple)


def build_chunks(
    doc: ParsedDocument,
    *,
    chunk_size: int,
    chunk_overlap: int,
    min_chunk_chars: int = 250,
    prepend_breadcrumb: bool = True,
    header_prefix: str = "",
) -> Iterator[Chunk]:
    """Yield chunks for ``doc`` using the strategy appropriate to its structure."""

    def make(text: str, path: tuple[str, ...], page: int | None, images: list[int]) -> Chunk:
        crumb = " > ".join(path)
        pieces = [p for p in (header_prefix, crumb if prepend_breadcrumb else "", text) if p]
        return Chunk(text, "\n".join(pieces), path, page, tuple(images))

    if not doc.structured:
        full = "\n\n".join(s.text for s in doc.sections)
        all_images = sorted({i for s in doc.sections for i in s.image_indexes})
        for piece in chunk_text(full, chunk_size=chunk_size, overlap=min(chunk_overlap, chunk_size - 1)):
            yield make(piece, (), None, all_images)
        return

    pending: tuple[tuple[str, ...], list[str], int | None, list[int]] | None = None

    def flush() -> Iterator[Chunk]:
        nonlocal pending
        if pending is not None:
            path, texts, page, images = pending
            yield make("\n\n".join(texts), path, page, images)
            pending = None

    for sec in doc.sections:
        text = sec.text.strip()
        crumb_len = len(" > ".join(sec.heading_path)) + 1
        budget = max(MIN_BODY_BUDGET, chunk_size - crumb_len)
        if not text:
            # image-only section: keep a pointer chunk so the image stays discoverable
            if sec.image_indexes:
                yield from flush()
                yield make(sec.heading_path[-1] if sec.heading_path else "Image", sec.heading_path, sec.page, sec.image_indexes)
            continue
        if len(text) > budget:
            yield from flush()
            overlap = min(chunk_overlap, budget // 3)
            for piece in chunk_text(text, chunk_size=budget, overlap=overlap):
                yield make(piece, sec.heading_path, sec.page, sec.image_indexes)
            continue
        same_root = pending is not None and pending[0][:1] == sec.heading_path[:1]
        if pending is not None and same_root and sum(len(t) for t in pending[1]) < min_chunk_chars:
            merged_len = sum(len(t) for t in pending[1]) + len(text) + 2
            if merged_len <= budget:
                label = sec.heading_path[-1] if sec.heading_path else ""
                pending[1].append(f"{label}\n{text}" if label and label != pending[0][-1:] else text)
                pending[3].extend(i for i in sec.image_indexes if i not in pending[3])
                continue
        yield from flush()
        pending = (sec.heading_path, [text], sec.page, list(sec.image_indexes))
    yield from flush()


def strategy_name(doc: ParsedDocument) -> str:
    return "structure_aware" if doc.structured else "recursive_overlap"
