"""Centralized, reusable RAG Prompt Template Loader shared across all current and future tenants.

Loads prompt configuration from ``backend/app/core/rag_prompts.json`` so that:
1. Every existing or newly onboarded tenant automatically inherits the shared enterprise RAG prompt.
2. Any tenant can optionally add a ``role_focus`` or custom ``system_instruction`` in ``rag_prompts.json``
   without modifying Python code.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

from app.core.config import BACKEND_ROOT

logger = logging.getLogger("app.rag.prompts")

DEFAULT_PROMPTS_PATH = BACKEND_ROOT / "app" / "core" / "rag_prompts.json"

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
        context_blocks = "\n\n".join(
            f"[{c.citation_index}] (source: {c.source}, section: {c.section or '-'}, "
            f"page: {c.page or '-'}, chunk_type: {getattr(c, 'chunk_type', '') or 'section'}, "
            f"entity_key: {getattr(c, 'entity_key', '') or '-'}, "
            f"document_id: {c.document_id})\n"
            f"{c.parent_text[:3600] if getattr(c, 'parent_text', '') else c.text}"
            for c in chunks
        )
        focus_line = f"\nTenant Domain Focus: {self.role_focus}\n" if self.role_focus else "\n"
        return (
            f"{self.system_instruction}"
            f"{focus_line}"
            f"Only if the passages are completely unrelated to the query, reply with: "
            f"{effective_no_answer!r}\n\n"
            f"Context:\n{context_blocks}\n\n"
            f"Question: {query}\nAnswer:"
        )


@lru_cache(maxsize=4)
def _load_prompts_json(config_path: str) -> dict[str, Any]:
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
    resolved_path = str(Path(prompts_path or DEFAULT_PROMPTS_PATH).resolve())
    data = _load_prompts_json(resolved_path)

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
