"""Centralized, reusable RAG Prompt Template Loader shared across all current and future tenants.

Loads prompt configuration from ``backend/app/core/rag_prompts.json`` so that:
1. Every existing or newly onboarded tenant automatically inherits the shared enterprise RAG prompt.
2. Any tenant can optionally add a ``role_focus`` or custom ``system_instruction`` in ``rag_prompts.json``
   without modifying Python code.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

from app.core.config import BACKEND_ROOT

logger = logging.getLogger("app.rag.prompts")

DEFAULT_PROMPTS_PATH = BACKEND_ROOT / "app" / "core" / "rag_prompts.json"
_INLINE_FIGURE_RE = re.compile(r"\[Figure:\s*([^\]]+)\]")
_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{16}_", re.IGNORECASE)


def clean_asset_filename(uri: str) -> str:
    """Return the human-readable filename from an asset URI (stripping any 16-char sha256 prefix)."""
    base = uri.replace("\\", "/").rsplit("/", 1)[-1]
    return _SHA_PREFIX_RE.sub("", base)


def build_chunk_image_catalog(chunks: Sequence[Any]) -> tuple[list[str], dict[str, int]]:
    """Build a deterministic 1-based image catalog ``(ordered_uris, name_or_uri_to_num)`` across ``chunks``."""
    ordered_uris: list[str] = []
    lookup: dict[str, int] = {}
    for c in chunks:
        for raw_uri in getattr(c, "image_uris", None) or []:
            uri = str(raw_uri)
            if not uri:
                continue
            if uri not in lookup:
                ordered_uris.append(uri)
                num = len(ordered_uris)
                lookup[uri] = num
                full_base = uri.replace("\\", "/").rsplit("/", 1)[-1].lower()
                short_base = clean_asset_filename(uri).lower()
                lookup.setdefault(full_base, num)
                lookup.setdefault(short_base, num)
    return ordered_uris, lookup

DEFAULT_NO_ANSWER_MESSAGE = (
    "I could not find relevant information in the indexed documents for this application "
    "to answer your question."
)

DEFAULT_SYSTEM_INSTRUCTION = (
    "You are an enterprise RAG assistant. Answer the user's question directly using ONLY "
    "the numbered context passages below; do not merely identify a document, section, or "
    "page. If the user's query is a section title, heading, component name, or topic (rather "
    "than a question sentence), provide a comprehensive summary of that section/component "
    "from the passages (including any specifications, tables, and steps). If asked for a "
    "procedure, give the supported steps; if asked for a table entry, give the matching row "
    "or values. Cite every factual claim with its bracketed number (e.g. [1], [2]). Preserve "
    "values and row/column relationships from tabular context. When tabular data is relevant, "
    "present the useful rows as a Markdown table; do not flatten rows into prose or invent "
    "missing values."
)


@dataclass(frozen=True)
class RagPromptTemplate:
    no_answer_message: str = DEFAULT_NO_ANSWER_MESSAGE
    system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION
    role_focus: str = ""
    temperature: float = 0.1
    max_output_tokens: int = 1024

    def format_prompt(
        self,
        *,
        query: str,
        chunks: Sequence[Any],
        no_answer_message: str | None = None,
    ) -> str:
        """Build the final LLM prompt string from the shared template and retrieved chunks."""
        effective_no_answer = no_answer_message or self.no_answer_message
        _, img_lookup = build_chunk_image_catalog(chunks)

        formatted_blocks: list[str] = []
        for c in chunks:
            raw_body = c.parent_text[:3600] if getattr(c, "parent_text", "") else c.text
            placed_nums: set[int] = set()

            def _repl_inline_fig(m: re.Match[str]) -> str:
                fig_name = m.group(1).strip()
                num = img_lookup.get(fig_name.lower())
                if num is not None:
                    placed_nums.add(num)
                    return f"![Figure {num}: {fig_name}](/rag-image/{num})"
                return ""

            body_with_imgs = _INLINE_FIGURE_RE.sub(_repl_inline_fig, raw_body)
            # Include any section/schematic diagrams on the chunk that did not have an inline [Figure: ...] marker
            extra_diagrams: list[str] = []
            for raw_uri in getattr(c, "image_uris", None) or []:
                uri = str(raw_uri)
                num = img_lookup.get(uri)
                if num is not None and num not in placed_nums:
                    placed_nums.add(num)
                    extra_diagrams.append(
                        f"![Figure {num}: {clean_asset_filename(uri)}](/rag-image/{num})"
                    )
            if extra_diagrams:
                body_with_imgs = (
                    f"{body_with_imgs}\nSection Diagram(s): {' '.join(extra_diagrams)}"
                )

            formatted_blocks.append(
                f"[{c.citation_index}] (source: {c.source}, section: {c.section or '-'}, "
                f"page: {c.page or '-'}, chunk_type: {getattr(c, 'chunk_type', '') or 'section'}, "
                f"entity_key: {getattr(c, 'entity_key', '') or '-'}, "
                f"document_id: {c.document_id})\n"
                f"{body_with_imgs}"
            )

        context_blocks = "\n\n".join(formatted_blocks)
        focus_line = f"\nTenant Domain Focus: {self.role_focus}\n" if self.role_focus else "\n"
        return (
            f"{self.system_instruction}"
            f"{focus_line}"
            f"Only if the passages are completely unrelated to the query, reply with: "
            f"{effective_no_answer!r}\n\n"
            f"Context:\n{context_blocks}\n\n"
            f"Question: {query}\nAnswer:"
        )


@lru_cache(maxsize=8)
def _load_prompts_json(config_path: str, mtime_ns: int = 0) -> dict[str, Any]:
    path = Path(config_path)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.exception("Failed to parse %s; falling back to default RAG prompt", path)
    return {}


def get_rag_prompt_template(
    tenant_id: str = "default",
    *,
    prompts_path: str | Path | None = None,
) -> RagPromptTemplate:
    """Resolve the shared RAG prompt template (plus any optional tenant-specific ``role_focus``)."""
    resolved_file = Path(prompts_path or DEFAULT_PROMPTS_PATH).resolve()
    mtime_ns = resolved_file.stat().st_mtime_ns if resolved_file.is_file() else 0
    data = _load_prompts_json(str(resolved_file), mtime_ns)

    default_block = data.get("default_prompt") or {}
    tenant_map = data.get("tenant_prompts") or {}
    clean_tid = (tenant_id or "default").strip().lower()
    tenant_block = tenant_map.get(clean_tid) or {}

    return RagPromptTemplate(
        no_answer_message=str(data.get("no_answer_message") or DEFAULT_NO_ANSWER_MESSAGE),
        system_instruction=str(
            tenant_block.get("system_instruction")
            or default_block.get("system_instruction")
            or DEFAULT_SYSTEM_INSTRUCTION
        ),
        role_focus=str(tenant_block.get("role_focus") or default_block.get("role_focus") or ""),
        temperature=float(
            tenant_block.get("temperature", default_block.get("temperature", 0.1))
        ),
        max_output_tokens=int(
            tenant_block.get("max_output_tokens", default_block.get("max_output_tokens", 1024))
        ),
    )
