"""Advanced Enterprise Chunking Engine for Structured & Unstructured Data.

1. **Structured Data (``doc.structured == True``):**
   - **Table-Level Summary Indexing (`chunk_type="table_summary"`):** Indexes a schema, column list, row count,
     distinct entity summary, and sample record preview for every table/sheet/JSON/XML dataset so high-level
     dataset questions match immediately.
   - **Entity-Centric / Grouped Chunking (`chunk_type="entity_group"`):** Groups rows/records by primary entity
     key (e.g. ``sku``, ``model``, ``series``, ``brand``, ``id``) so all attributes for an entity stay together.
   - **Heading -> Section -> Sub-section Hierarchy (`chunk_type="section"`):** Preserves ``heading``, ``section``,
     and ``subsection`` breadcrumbs and prepends contextual headers to ``embed_text``.

2. **Unstructured Data (``doc.structured == False``):**
   - **Layout-Aware & Page-Level Chunking:** Detects page boundaries (PDF pages, form-feeds ``\\f``, ``--- Page N ---``)
     and layout blocks (Markdown/ASCII tables, code fences, bullet/numbered lists, prose paragraphs) so tables and
     lists are never sliced mid-row.
   - **Hierarchical (Parent-Child) Chunking:** Builds a larger **Parent Context Window** (``parent_chunk_id`` &
     ``parent_text``, up to ``2.5x chunk_size``) and splits it into fine-grained **Child Chunks** using
     Structure-Aware Recursive Splitting (paragraph -> line -> sentence -> word with overlap).
   - **Contextual Enrichment:** Prepends a rich contextual header (``[DocumentContext | Page | Layout | ParentPreview]``)
     to ``embed_text`` while keeping ``text`` clean for display and stores ``parent_text`` for LLM context expansion.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterator

from app.services.ingestion.chunker import chunk_text
from app.services.ingestion.structure import ParsedDocument, Section

MIN_BODY_BUDGET = 200
_PAGE_MARKER_RE = re.compile(r"(?:^\s*---\s*Page\s+(\d+)\s*---\s*$|\f)", re.IGNORECASE | re.MULTILINE)
_FIGURE_TAG_RE = re.compile(r"\[Figure:\s*([^\]]+)\]")


def _strip_figure_tags(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _FIGURE_TAG_RE.sub("", text)).strip()


@dataclass(frozen=True)
class Chunk:
    text: str  # raw child/entity chunk text
    embed_text: str  # contextually enriched text sent to Vertex AI / Embedder
    heading_path: tuple[str, ...] = ()
    page: int | None = None
    image_indexes: tuple[int, ...] = field(default_factory=tuple)
    chunk_type: str = "section"  # "table_summary" | "entity_group" | "section" | "hierarchical_child"
    entity_key: str = ""
    table_columns: tuple[str, ...] = ()
    row_count: int = 0
    parent_chunk_id: str = ""
    parent_text: str = ""
    contextual_header: str = ""
    layout_type: str = "prose"  # "tabular" | "list" | "code" | "page_block" | "prose"

    @property
    def heading(self) -> str:
        """Top-level heading (level 1)."""
        return self.heading_path[0] if self.heading_path else ""

    @property
    def section(self) -> str:
        """Full breadcrumb path (``Heading > Section > Sub-section``)."""
        return " > ".join(self.heading_path)

    @property
    def subsection(self) -> str:
        """Deepest sub-section (or section) heading when nested."""
        return self.heading_path[-1] if len(self.heading_path) > 1 else ""


def _detect_layout_type(block: str) -> str:
    """Classify an unstructured layout block (table, code, list, or prose)."""
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if not lines:
        return "prose"
    if any(ln.startswith("```") for ln in lines):
        return "code"
    pipe_lines = sum(1 for ln in lines if "|" in ln)
    if len(lines) >= 2 and pipe_lines / len(lines) >= 0.6:
        return "tabular"
    list_lines = sum(
        1 for ln in lines if re.match(r"^(?:[-*•]|\d+[.)]|[a-zA-Z][.)])\s+", ln)
    )
    if len(lines) >= 2 and list_lines / len(lines) >= 0.5:
        return "list"
    return "prose"


def _split_into_layout_blocks(text: str) -> list[tuple[str, str]]:
    """Split unstructured page text into layout-aware blocks ``(layout_type, block_text)``."""
    raw_paras = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    if not raw_paras:
        return []
    blocks: list[tuple[str, str]] = []
    for p in raw_paras:
        ltype = _detect_layout_type(p)
        # Merge consecutive small blocks of the same layout type
        if blocks and blocks[-1][0] == ltype and len(blocks[-1][1]) + len(p) < 600:
            blocks[-1] = (ltype, f"{blocks[-1][1]}\n\n{p}")
        else:
            blocks.append((ltype, p))
    return blocks


def _build_unstructured_chunks(
    doc: ParsedDocument,
    *,
    chunk_size: int,
    chunk_overlap: int,
    header_prefix: str = "",
) -> Iterator[Chunk]:
    """Unstructured Pipeline:
    1. Layout-Aware & Page-Level grouping
    2. Hierarchical (Parent-Child) windowing (Parent = ~2.5x chunk_size, Child = chunk_size with overlap)
    3. Contextual Enrichment prepended to ``embed_text``
    4. Structure-Aware Recursive Splitting (paragraph -> line -> sentence -> word)
    """
    parent_budget = max(chunk_size * 2, int(chunk_size * 2.5))
    effective_overlap = min(chunk_overlap, max(0, chunk_size - 1))

    # Collect page-level sections (either pre-split PDF pages or split on form-feed / page markers)
    page_entries: list[tuple[int | None, tuple[str, ...], str, list[int]]] = []
    for sec in doc.sections:
        if sec.page is not None or len(doc.sections) > 1:
            page_entries.append((sec.page, sec.heading_path, sec.text, list(sec.image_indexes)))
        else:
            # Check if raw text contains explicit form-feeds or --- Page N --- markers
            parts = re.split(r"\f|(?:^\s*---\s*Page\s+\d+\s*---\s*$)", sec.text, flags=re.IGNORECASE | re.MULTILINE)
            clean_parts = [p.strip() for p in parts if p and p.strip()]
            if len(clean_parts) > 1:
                for pno, ptext in enumerate(clean_parts, 1):
                    page_entries.append((pno, (f"Page {pno}",), ptext, list(sec.image_indexes)))
            else:
                page_entries.append((sec.page, sec.heading_path, sec.text, list(sec.image_indexes)))

    parent_index = 0
    for page_no, base_path, page_text, page_images in page_entries:
        layout_blocks = _split_into_layout_blocks(page_text)
        if not layout_blocks:
            continue

        # Group layout blocks into Parent Windows up to parent_budget
        parent_windows: list[tuple[str, str]] = []
        cur_types: list[str] = []
        cur_texts: list[str] = []
        cur_len = 0

        for ltype, btext in layout_blocks:
            if cur_texts and cur_len + len(btext) + 2 > parent_budget:
                dom_type = cur_types[0] if len(set(cur_types)) == 1 else "mixed_layout"
                parent_windows.append((dom_type, "\n\n".join(cur_texts)))
                cur_types, cur_texts, cur_len = [], [], 0
            cur_types.append(ltype)
            cur_texts.append(btext)
            cur_len += len(btext) + 2
        if cur_texts:
            dom_type = cur_types[0] if len(set(cur_types)) == 1 else "mixed_layout"
            parent_windows.append((dom_type, "\n\n".join(cur_texts)))

        for layout_type, parent_text in parent_windows:
            parent_index += 1
            parent_digest = hashlib.sha256(f"{page_no}:{parent_index}:{parent_text[:200]}".encode("utf-8")).hexdigest()[:12]
            parent_id = f"parent-p{page_no or 1}-{parent_index}-{parent_digest}"

            # Contextual Enrichment Header
            first_line = parent_text.splitlines()[0].strip()[:110] if parent_text else ""
            ctx_parts = [p for p in [
                header_prefix,
                f"Page {page_no}" if page_no is not None else "",
                f"Layout: {layout_type}",
                f"Context: {first_line}" if first_line else "",
            ] if p]
            contextual_header = " | ".join(ctx_parts)

            # Structure-Aware Recursive Splitting into Child Chunks
            child_pieces = chunk_text(parent_text, chunk_size=chunk_size, overlap=effective_overlap)
            if not child_pieces:
                continue
            for child_idx, piece in enumerate(child_pieces, 1):
                path = base_path or ((f"Page {page_no}", f"Parent {parent_index}") if page_no else (f"Parent {parent_index}",))
                embed_pieces = [p for p in (contextual_header, " > ".join(path), _strip_figure_tags(piece)) if p]
                yield Chunk(
                    text=piece,
                    embed_text="\n".join(embed_pieces),
                    heading_path=path,
                    page=page_no,
                    image_indexes=tuple(page_images),
                    chunk_type="hierarchical_child",
                    parent_chunk_id=parent_id,
                    parent_text=parent_text,
                    contextual_header=contextual_header,
                    layout_type=layout_type,
                )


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

    if not doc.structured:
        yield from _build_unstructured_chunks(
            doc,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            header_prefix=header_prefix,
        )
        return

    def make_structured(
        text: str,
        sec: Section,
        *,
        override_path: tuple[str, ...] | None = None,
        override_images: list[int] | None = None,
    ) -> Chunk:
        path = override_path if override_path is not None else sec.heading_path
        images = override_images if override_images is not None else sec.image_indexes
        crumb = " > ".join(path)
        ent_tag = f"[Entity: {sec.entity_key}]" if sec.entity_key else ""
        ctx_header = " | ".join(p for p in (header_prefix, ent_tag, crumb if prepend_breadcrumb else "") if p)
        embed_body = _strip_figure_tags(text) or text
        pieces = [p for p in (ctx_header, embed_body) if p]
        return Chunk(
            text=text,
            embed_text="\n".join(pieces),
            heading_path=path,
            page=sec.page,
            image_indexes=tuple(images),
            chunk_type=sec.chunk_type or "section",
            entity_key=sec.entity_key,
            table_columns=tuple(sec.table_columns),
            row_count=sec.row_count,
            contextual_header=ctx_header,
            layout_type=sec.layout_type or ("tabular" if doc.is_tabular_or_entity else "hierarchical_heading"),
        )

    def _piece_images(piece: str, sec: Section, full_sec_text: str) -> list[int] | None:
        if not sec.image_indexes or not doc.images:
            return None
        if not _FIGURE_TAG_RE.search(full_sec_text):
            return None
        tag_names = {m.strip().lower() for m in _FIGURE_TAG_RE.findall(piece)}
        matched = [
            idx for idx in sec.image_indexes
            if 0 <= idx < len(doc.images) and doc.images[idx].name.lower() in tag_names
        ]
        return matched

    pending: tuple[Section, list[str], list[int]] | None = None

    def flush() -> Iterator[Chunk]:
        nonlocal pending
        if pending is not None:
            p_sec, texts, images = pending
            yield make_structured("\n\n".join(texts), p_sec, override_images=images)
            pending = None

    for sec in doc.sections:
        text = sec.text.strip()
        crumb_len = len(" > ".join(sec.heading_path)) + 1
        budget = max(MIN_BODY_BUDGET, chunk_size - crumb_len)

        # Never merge Table-Level Summary chunks or distinct Entity-Centric Group chunks with sibling sections
        if sec.chunk_type in {"table_summary", "entity_group"}:
            yield from flush()
            if len(text) <= budget:
                yield make_structured(text, sec)
            else:
                overlap = min(chunk_overlap, budget // 3)
                for piece in chunk_text(text, chunk_size=budget, overlap=overlap):
                    yield make_structured(piece, sec, override_images=_piece_images(piece, sec, text))
            continue

        if not text:
            if sec.image_indexes:
                yield from flush()
                yield make_structured(
                    sec.heading_path[-1] if sec.heading_path else "Image",
                    sec,
                )
            continue

        if len(text) > budget:
            yield from flush()
            overlap = min(chunk_overlap, budget // 3)
            for piece in chunk_text(text, chunk_size=budget, overlap=overlap):
                yield make_structured(piece, sec, override_images=_piece_images(piece, sec, text))
            continue

        same_path = pending is not None and pending[0].heading_path == sec.heading_path
        if pending is not None and same_path and sum(len(t) for t in pending[1]) < min_chunk_chars:
            merged_len = sum(len(t) for t in pending[1]) + len(text) + 2
            if merged_len <= budget:
                label = sec.heading_path[-1] if sec.heading_path else ""
                pending[1].append(f"{label}\n{text}" if label and label != pending[0].heading_path[-1:] else text)
                pending[2].extend(i for i in sec.image_indexes if i not in pending[2])
                continue
        yield from flush()
        pending = (sec, [text], list(sec.image_indexes))
    yield from flush()


def strategy_name(doc: ParsedDocument) -> str:
    return "structure_aware" if doc.structured else "recursive_overlap"


def sub_strategy_name(doc: ParsedDocument) -> str:
    """Detailed sub-strategy descriptor for enterprise observability."""
    if doc.structured:
        if doc.is_tabular_or_entity:
            return "entity_centric_and_table_summary"
        return "headings_sections_subsections"
    return "layout_page_hierarchical_parent_child_contextual_recursive"
