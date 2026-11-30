"""Structure-aware parsing.

Structured formats are split by their real structure (markdown/HTML/DOCX headings, slides,
sheets, row batches, JSON keys). Unstructured text falls back to heading *heuristics*
(numbered headings, ALL-CAPS lines, setext underlines) and, if there are too few headings,
stays a single unstructured block that is chunked with sliding-window overlap.

Images found inside DOCX/PPTX/XLSX/PDF are extracted **byte-for-byte unchanged** and linked
to the section they appear in; standalone image files are kept as-is as well.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

from app.services.ingestion.ocr import OcrProvider
from app.services.ingestion.parsers import (
    IMAGE_MIME,
    UnsupportedDocumentError,
    _decode,
    _local,
    _open_zip,
    _xml_root,
    normalise_whitespace,
    parse_document,
)
from app.services.ingestion.structure import ImageAsset, ParsedDocument, Section

logger = logging.getLogger("app.ingestion.structured_parsers")

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ROW_BATCH = 40
MEDIA_MIME = {
    **{ext: mime for ext, mime in IMAGE_MIME.items()},
    ".emf": "image/x-emf",
    ".wmf": "image/x-wmf",
    ".svg": "image/svg+xml",
}

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_NUMBERED = re.compile(r"^(\d+(?:\.\d+){1,4})\s+(\S.{2,90})$")
_CHAPTER_HEADING = re.compile(
    r"^(\d{1,2})\s+([A-Z][A-Za-z0-9/&,\- ]{3,70})$"
)


def _mime_for(name: str) -> str:
    ext = "." + name.lower().rsplit(".", 1)[-1] if "." in name else ""
    return MEDIA_MIME.get(ext, "application/octet-stream")


# ---------------------------------------------------------------- heading heuristics
def _heading_of(line: str, *, markdown: bool) -> tuple[int, str] | None:
    s = line.strip()
    if not s or len(s) > 100:
        return None
    m = _MD_HEADING.match(s)
    if m:
        return len(m.group(1)), m.group(2).strip()
    if markdown:
        return None
    # Multi-level numbered headings such as "1.1 Overview" or "3.2.1 Valve Setup" (never "1. Step..." or "2) Step...")
    n = _NUMBERED.match(s)
    if n and not s.endswith((".", ",", ";", ":")) and len(s.split()) <= 12:
        return n.group(1).count(".") + 1, s
    # Top-level chapter headings without trailing page numbers (e.g. "6 Auto Guidance Setup", not TOC "7 Fields 122")
    ch = _CHAPTER_HEADING.match(s)
    if ch and not re.search(r"\b\d+\s*$", ch.group(2)) and len(s.split()) <= 9:
        return 1, s
    letters = [c for c in s if c.isalpha()]
    digits = [c for c in s if c.isdigit()]
    words = s.split()
    # Avoid treating short table cell codes (e.g. "TP-068A", "AGCO-3800120", "ECU-MAIN", "PRESS-SENS B15")
    # as standalone top-level document headings when scanning PDFs or plain text.
    is_explicit_section = bool(
        re.match(
            r"^(?:SECTION|CHAPTER|PART|APPENDIX|TABLE|FIG(?:URE)?|DIAGNOSTIC|MODULE|PROCEDURE)\b",
            s,
        )
    )
    if (
        6 <= len(s) <= 85
        and len(letters) >= 4
        and sum(c.isupper() for c in letters) == len(letters)
        and (is_explicit_section or (len(words) >= 2 and len(digits) <= len(letters)))
        and len(words) <= 12
        and not s.endswith((".", ",", ";", ":"))
    ):
        return 1, s
    return None


def split_text_into_sections(
    text: str,
    *,
    markdown: bool = False,
    min_headings: int = 3,
    base_path: tuple[str, ...] = (),
    page: int | None = None,
    stack: list[tuple[int, str]] | None = None,
) -> tuple[list[Section], int]:
    """Split ``text`` on detected headings. Returns ``(sections, heading_count)``."""
    lines = text.split("\n")
    stack = stack if stack is not None else []
    marks: list[tuple[int, int, str]] = []
    skip: set[int] = set()
    in_fence = False
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not s or i in skip:
            continue
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if len(s) <= 90 and re.fullmatch(r"=+|-+", nxt or "x") and len(nxt) >= 3 and not _MD_HEADING.match(s):
            marks.append((i, 1 if nxt[0] == "=" else 2, s))
            skip.add(i + 1)
            continue
        h = _heading_of(line, markdown=markdown)
        if h:
            marks.append((i, h[0], h[1]))
    minimum = 1 if markdown else min_headings
    if len(marks) < minimum:
        return [Section(base_path, text.strip(), page)], 0

    sections: list[Section] = []

    def path() -> tuple[str, ...]:
        return base_path + tuple(t for _, t in stack)

    first = marks[0][0]
    preamble = "\n".join(lines[:first]).strip()
    if preamble:
        sections.append(Section(path(), preamble, page))
    for idx, (line_no, level, title) in enumerate(marks):
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        end = marks[idx + 1][0] if idx + 1 < len(marks) else len(lines)
        body_lines = [ln for j, ln in enumerate(lines[line_no + 1 : end], start=line_no + 1) if j not in skip]
        body = "\n".join(body_lines).strip()
        sections.append(Section(path(), body or title, page))
    return sections, len(marks)


# ---------------------------------------------------------------- HTML
class _HtmlSections(HTMLParser):
    _SKIP = {"script", "style", "noscript"}
    _BREAK = {"p", "br", "div", "li", "tr", "table", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self.sections: list[Section] = []
        self.stack: list[tuple[int, str]] = []
        self.buf: list[str] = []
        self.heading_level: int | None = None
        self.heading_buf: list[str] = []
        self.skip = 0
        self.heading_count = 0

    def _flush(self) -> None:
        text = "".join(self.buf).strip()
        if text:
            self.sections.append(Section(tuple(t for _, t in self.stack), text))
        self.buf = []

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        if tag in self._SKIP:
            self.skip += 1
        elif re.fullmatch(r"h[1-6]", tag):
            self._flush()
            self.heading_level = int(tag[1])
            self.heading_buf = []
        elif tag in self._BREAK:
            self.buf.append("\n")
        elif tag in {"td", "th"}:
            self.buf.append(" | ")

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag in self._SKIP and self.skip:
            self.skip -= 1
        elif re.fullmatch(r"h[1-6]", tag) and self.heading_level is not None:
            title = re.sub(r"\s+", " ", "".join(self.heading_buf)).strip()
            if title:
                while self.stack and self.stack[-1][0] >= self.heading_level:
                    self.stack.pop()
                self.stack.append((self.heading_level, title))
                self.heading_count += 1
            self.heading_level = None

    def handle_data(self, data):  # noqa: ANN001
        if self.skip:
            return
        (self.heading_buf if self.heading_level is not None else self.buf).append(data)


def _parse_html(data: bytes) -> ParsedDocument:
    p = _HtmlSections()
    p.feed(_decode(data))
    p._flush()
    return ParsedDocument(p.sections, structured=p.heading_count > 0, source_format="html")


# ---------------------------------------------------------------- DOCX
def _docx_rels(zf: zipfile.ZipFile) -> dict[str, str]:
    name = "word/_rels/document.xml.rels"
    if name not in zf.namelist():
        return {}
    root = _xml_root(zf.read(name))
    return {r.get("Id", ""): r.get("Target", "") for r in root if _local(r.tag) == "Relationship"}


def _parse_docx(data: bytes) -> ParsedDocument:
    with _open_zip(data, "DOCX") as zf:
        try:
            body_root = _xml_root(zf.read("word/document.xml"))
        except KeyError as exc:
            raise UnsupportedDocumentError("Invalid DOCX file") from exc
        rels = _docx_rels(zf)
        images: list[ImageAsset] = []
        sections: list[Section] = []
        stack: list[tuple[int, str]] = []
        lines: list[str] = []
        cur_images: list[int] = []
        heading_count = 0

        def flush() -> None:
            text = "\n".join(lines).strip()
            if text or cur_images:
                sections.append(
                    Section(tuple(t for _, t in stack), text, image_indexes=list(cur_images))
                )
            lines.clear()
            cur_images.clear()

        body = next((c for c in body_root if _local(c.tag) == "body"), body_root)
        for child in body:
            tag = _local(child.tag)
            if tag == "p":
                style = ""
                for el in child.iter():
                    if _local(el.tag) == "pStyle":
                        style = next((v for k, v in el.attrib.items() if _local(k) == "val"), "")
                        break
                text = "".join(t.text or "" for t in child.iter() if _local(t.tag) == "t").strip()
                m = re.fullmatch(r"(?i)heading\s*(\d)", style or "")
                level = int(m.group(1)) if m else (1 if (style or "").lower() == "title" else None)
                if level is not None and text:
                    flush()
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, text))
                    heading_count += 1
                elif text:
                    lines.append(text)
                for el in child.iter():
                    if _local(el.tag) == "blip":
                        rid = el.attrib.get(f"{{{R_NS}}}embed", "")
                        target = rels.get(rid)
                        if target:
                            member = posixpath.normpath(posixpath.join("word", target))
                            if member in zf.namelist():
                                img_base = posixpath.basename(member)
                                images.append(
                                    ImageAsset(img_base, _mime_for(member), zf.read(member))
                                )
                                cur_images.append(len(images) - 1)
                                lines.append(f"[Figure: {img_base}]")
            elif tag == "tbl":
                tbl_rows: list[list[str]] = []
                for tr in child.iter():
                    if _local(tr.tag) == "tr":
                        cells = [
                            "".join(t.text or "" for t in tc.iter() if _local(t.tag) == "t").strip()
                            for tc in tr
                            if _local(tc.tag) == "tc"
                        ]
                        if any(cells):
                            tbl_rows.append(cells)
                if tbl_rows:
                    flush()
                    base_title = " > ".join(t for _, t in stack) or "DOCX Table"
                    tbl_header = tbl_rows[0] if len(tbl_rows) > 1 else [f"col{i + 1}" for i in range(len(tbl_rows[0]))]
                    tbl_body = tbl_rows[1:] if len(tbl_rows) > 1 else tbl_rows
                    sections.extend(_build_table_summary_and_entity_groups(base_title, tbl_header, tbl_body))
        flush()
    has_table = any(s.chunk_type in {"table_summary", "entity_group"} for s in sections)
    return ParsedDocument(
        sections,
        images,
        structured=heading_count > 0 or has_table,
        source_format="docx",
        is_tabular_or_entity=has_table,
    )


# ---------------------------------------------------------------- PPTX
def _parse_pptx(data: bytes) -> ParsedDocument:
    with _open_zip(data, "PPTX") as zf:
        names = zf.namelist()
        slides = sorted(
            (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.findall(r"\d+", n)[0]),
        )
        sections: list[Section] = []
        images: list[ImageAsset] = []
        for i, name in enumerate(slides, 1):
            root = _xml_root(zf.read(name))
            paras = []
            for p in root.iter():
                if _local(p.tag) == "p":
                    txt = "".join(t.text or "" for t in p.iter() if _local(t.tag) == "t").strip()
                    if txt:
                        paras.append(txt)
            title = paras[0] if paras else ""
            body = "\n".join(paras[1:]) if len(paras) > 1 else (paras[0] if paras else "")
            idxs: list[int] = []
            rels_name = f"ppt/slides/_rels/{posixpath.basename(name)}.rels"
            if rels_name in names:
                for rel in _xml_root(zf.read(rels_name)):
                    if "image" in rel.get("Type", ""):
                        member = posixpath.normpath(posixpath.join("ppt/slides", rel.get("Target", "")))
                        if member in names:
                            images.append(ImageAsset(posixpath.basename(member), _mime_for(member), zf.read(member)))
                            idxs.append(len(images) - 1)
            path = (f"Slide {i}", title) if title else (f"Slide {i}",)
            if body or idxs:
                sections.append(Section(path, body, image_indexes=idxs))
    return ParsedDocument(sections, images, structured=True, source_format="pptx")


# ---------------------------------------------------------------- XLSX / CSV / JSON / XML / EML
_ENTITY_KEY_CANDIDATES = (
    "entity_id",
    "sku",
    "model",
    "series",
    "brand",
    "product",
    "category",
    "account",
    "customer",
    "department",
    "team",
    "type",
    "id",
    "name",
)


def _row_text(header: list[str], row: list[str]) -> str:
    return " | ".join(f"{h.strip()}: {v.strip()}" for h, v in zip(header, row) if str(v).strip())


def _select_entity_column(header: list[str], rows: list[list[str]]) -> tuple[int, str] | None:
    """Pick the best entity/grouping column for Entity-Centric / Grouped Chunking."""
    if not header or not rows:
        return None
    norm_headers = [h.strip().lower() for h in header]
    for cand in _ENTITY_KEY_CANDIDATES:
        for idx, h in enumerate(norm_headers):
            if h == cand or cand in h:
                return idx, header[idx].strip() or f"col{idx + 1}"
    # Fallback: first non-empty string column
    return 0, header[0].strip() or "col1"


def _build_table_summary_and_entity_groups(
    title: str,
    header: list[str],
    rows: list[list[str]],
) -> list[Section]:
    """Build:
    1. **Table-Level Summary Index Chunk** (schema, column names, row count, distinct entity values, sample records)
    2. **Entity-Centric / Grouped Chunks** (rows grouped by primary entity key, or batched when an entity group exceeds ``ROW_BATCH``)
    """
    clean_cols = [h.strip() or f"col{i + 1}" for i, h in enumerate(header)]
    ent_info = _select_entity_column(clean_cols, rows)
    ent_idx = ent_info[0] if ent_info else 0
    ent_col_name = ent_info[1] if ent_info else clean_cols[0]

    # Group rows by entity value (preserving first-seen order)
    groups: dict[str, list[list[str]]] = {}
    for r in rows:
        raw_val = r[ent_idx].strip() if ent_idx < len(r) and str(r[ent_idx]).strip() else "ungrouped"
        groups.setdefault(raw_val, []).append(r)

    distinct_entities = list(groups.keys())
    sample_preview = "; ".join(
        _row_text(clean_cols, r) for r in rows[: min(3, len(rows))] if _row_text(clean_cols, r)
    )
    summary_text = (
        f"Table Summary for {title}: {len(rows)} total rows across {len(clean_cols)} columns "
        f"({', '.join(clean_cols)}). Grouped by entity column '{ent_col_name}' with "
        f"{len(distinct_entities)} distinct entities ({', '.join(distinct_entities[:15])}). "
        f"Sample records: {sample_preview}"
    ).strip()

    out: list[Section] = [
        Section(
            heading_path=(title, "Table Summary"),
            text=summary_text,
            chunk_type="table_summary",
            entity_key=ent_col_name,
            table_columns=clean_cols,
            row_count=len(rows),
            layout_type="tabular",
        )
    ]

    # If every row has a unique ID and there are many rows, group into entity batches so we don't emit 1000 1-row chunks;
    # otherwise emit one chunk per entity group (split by ROW_BATCH if huge).
    if len(groups) > 1 and len(groups) < len(rows):
        for entity_val, entity_rows in groups.items():
            for start in range(0, len(entity_rows), ROW_BATCH):
                batch = entity_rows[start : start + ROW_BATCH]
                body = "\n".join(t for t in (_row_text(clean_cols, r) for r in batch) if t)
                if body:
                    sub_label = (
                        f"Entity {ent_col_name}={entity_val}"
                        if len(entity_rows) <= ROW_BATCH
                        else f"Entity {ent_col_name}={entity_val} (rows {start + 1}-{start + len(batch)})"
                    )
                    out.append(
                        Section(
                            heading_path=(title, sub_label),
                            text=f"Entity Group [{ent_col_name}: {entity_val}]\n{body}",
                            chunk_type="entity_group",
                            entity_key=f"{ent_col_name}:{entity_val}",
                            table_columns=clean_cols,
                            row_count=len(batch),
                            layout_type="tabular",
                        )
                    )
    else:
        # Either each row is a distinct entity (e.g. SKU catalog) or all share 1 value:
        # If <= 10 rows, emit 1 entity-centric chunk per entity key so individual SKUs/models are directly addressable;
        # for larger tables, batch by ROW_BATCH while listing the entity keys in the group header.
        if len(rows) <= 10:
            for entity_val, entity_rows in groups.items():
                body = "\n".join(t for t in (_row_text(clean_cols, r) for r in entity_rows) if t)
                if body:
                    out.append(
                        Section(
                            heading_path=(title, f"Entity {ent_col_name}={entity_val}"),
                            text=f"Entity [{ent_col_name}: {entity_val}]\n{body}",
                            chunk_type="entity_group",
                            entity_key=f"{ent_col_name}:{entity_val}",
                            table_columns=clean_cols,
                            row_count=len(entity_rows),
                            layout_type="tabular",
                        )
                    )
        else:
            for start in range(0, len(rows), ROW_BATCH):
                batch = rows[start : start + ROW_BATCH]
                batch_entities = [
                    r[ent_idx].strip()
                    for r in batch
                    if ent_idx < len(r) and str(r[ent_idx]).strip()
                ]
                text = "\n".join(t for t in (_row_text(clean_cols, r) for r in batch) if t)
                if text:
                    ent_span = f"{batch_entities[0]}..{batch_entities[-1]}" if batch_entities else f"rows {start + 1}-{start + len(batch)}"
                    out.append(
                        Section(
                            heading_path=(title, f"Entity Group {ent_col_name} ({ent_span})"),
                            text=text,
                            chunk_type="entity_group",
                            entity_key=f"{ent_col_name}:{ent_span}",
                            table_columns=clean_cols,
                            row_count=len(batch),
                            layout_type="tabular",
                        )
                    )
    return out


def _parse_xlsx(data: bytes) -> ParsedDocument:
    with _open_zip(data, "XLSX") as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in _xml_root(zf.read("xl/sharedStrings.xml")):
                shared.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
        sheet_names: list[str] = []
        if "xl/workbook.xml" in names:
            sheet_names = [s.get("name", "") for s in _xml_root(zf.read("xl/workbook.xml")).iter() if _local(s.tag) == "sheet"]
        sheets = sorted(
            (n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
            key=lambda n: int(re.findall(r"\d+", n)[0]),
        )
        sections: list[Section] = []
        for idx, name in enumerate(sheets):
            title = sheet_names[idx] if idx < len(sheet_names) else f"Sheet{idx + 1}"
            rows: list[list[str]] = []
            for row in _xml_root(zf.read(name)).iter():
                if _local(row.tag) != "row":
                    continue
                cells: list[str] = []
                for c in row:
                    v = next((x for x in c if _local(x.tag) == "v"), None)
                    inline = "".join(t.text or "" for t in c.iter() if _local(t.tag) == "t")
                    if c.get("t") == "s" and v is not None and v.text:
                        cells.append(shared[int(v.text)] if int(v.text) < len(shared) else "")
                    elif inline:
                        cells.append(inline)
                    elif v is not None and v.text:
                        cells.append(v.text)
                    else:
                        cells.append("")
                if any(cells):
                    rows.append(cells)
            if rows:
                header = rows[0] if len(rows) > 1 else [f"col{i + 1}" for i in range(len(rows[0]))]
                sections.extend(
                    _build_table_summary_and_entity_groups(
                        title, header, rows[1:] if len(rows) > 1 else rows
                    )
                )
        images = [
            ImageAsset(posixpath.basename(n), _mime_for(n), zf.read(n))
            for n in names
            if n.startswith("xl/media/") and not n.endswith("/")
        ]
        if sections and images:
            sections[0].image_indexes = list(range(len(images)))
    return ParsedDocument(sections, images, structured=True, source_format="xlsx", is_tabular_or_entity=True)


def _parse_csv(data: bytes, filename: str, delimiter: str | None) -> ParsedDocument:
    text = _decode(data)
    csv.field_size_limit(1_000_000)
    if delimiter is None:
        try:
            delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
    if not rows:
        return ParsedDocument([], source_format="csv")
    if len(rows) == 1:
        return ParsedDocument(
            [Section((filename,), " | ".join(rows[0]), chunk_type="table_summary", table_columns=rows[0], row_count=1, layout_type="tabular")],
            structured=True,
            source_format="csv",
            is_tabular_or_entity=True,
        )
    return ParsedDocument(
        _build_table_summary_and_entity_groups(filename, rows[0], rows[1:]),
        structured=True,
        source_format="csv",
        is_tabular_or_entity=True,
    )


def _parse_json(data: bytes, filename: str) -> ParsedDocument:
    try:
        doc = json.loads(_decode(data))
    except ValueError as exc:
        raise UnsupportedDocumentError("Invalid JSON file") from exc
    sections: list[Section] = []
    if isinstance(doc, dict) and doc:
        top_keys = [str(k) for k in doc.keys()]
        sections.append(
            Section(
                (filename, "Table Summary"),
                f"Structured JSON Object Summary for {filename}: {len(top_keys)} top-level entity keys ({', '.join(top_keys[:20])}).",
                chunk_type="table_summary",
                table_columns=top_keys[:20],
                row_count=len(top_keys),
                layout_type="tabular",
            )
        )
        for key, value in doc.items():
            sections.append(
                Section(
                    (str(key),),
                    json.dumps(value, indent=2, ensure_ascii=False),
                    chunk_type="entity_group",
                    entity_key=str(key),
                    layout_type="tabular",
                )
            )
    elif isinstance(doc, list) and doc:
        sample_keys: list[str] = []
        if isinstance(doc[0], dict):
            sample_keys = [str(k) for k in doc[0].keys()]
        sections.append(
            Section(
                (filename, "Table Summary"),
                f"Structured JSON Array Summary for {filename}: {len(doc)} entity records"
                + (f" with fields ({', '.join(sample_keys)})" if sample_keys else "")
                + ".",
                chunk_type="table_summary",
                table_columns=sample_keys,
                row_count=len(doc),
                layout_type="tabular",
            )
        )
        for start in range(0, len(doc), 20):
            batch = doc[start : start + 20]
            sections.append(
                Section(
                    (filename, f"items {start + 1}-{start + len(batch)}"),
                    json.dumps(batch, indent=2, ensure_ascii=False),
                    chunk_type="entity_group",
                    entity_key=f"items:{start + 1}-{start + len(batch)}",
                    table_columns=sample_keys,
                    row_count=len(batch),
                    layout_type="tabular",
                )
            )
    else:
        sections.append(Section((), json.dumps(doc, ensure_ascii=False), chunk_type="entity_group"))
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="json", is_tabular_or_entity=True)


def _parse_jsonl(data: bytes, filename: str) -> ParsedDocument:
    lines = [ln for ln in _decode(data).splitlines() if ln.strip()]
    parsed_objs = []
    for ln in lines:
        try:
            parsed_objs.append(json.loads(ln))
        except ValueError as exc:
            raise UnsupportedDocumentError("Invalid JSONL file") from exc
    sample_keys = [str(k) for k in parsed_objs[0].keys()] if parsed_objs and isinstance(parsed_objs[0], dict) else []
    sections: list[Section] = []
    if lines:
        sections.append(
            Section(
                (filename, "Table Summary"),
                f"Structured JSONL Summary for {filename}: {len(lines)} entity records"
                + (f" with fields ({', '.join(sample_keys)})" if sample_keys else "")
                + ".",
                chunk_type="table_summary",
                table_columns=sample_keys,
                row_count=len(lines),
                layout_type="tabular",
            )
        )
    sections.extend(
        Section(
            (filename, f"lines {s + 1}-{min(s + 20, len(lines))}"),
            "\n".join(lines[s : s + 20]),
            chunk_type="entity_group",
            entity_key=f"lines:{s + 1}-{min(s + 20, len(lines))}",
            table_columns=sample_keys,
            row_count=min(20, len(lines) - s),
            layout_type="tabular",
        )
        for s in range(0, len(lines), 20)
    )
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="jsonl", is_tabular_or_entity=True)


def _parse_xml(data: bytes) -> ParsedDocument:
    try:
        root = _xml_root(data)
    except ET.ParseError as exc:
        raise UnsupportedDocumentError("Invalid XML file") from exc
    children = list(root)
    sections: list[Section] = []
    child_tags = [_local(c.tag) for c in children]
    if len(children) > 1:
        sections.append(
            Section(
                (_local(root.tag), "Table Summary"),
                f"XML Entity Summary for root <{_local(root.tag)}>: {len(children)} child entities ({', '.join(dict.fromkeys(child_tags))}).",
                chunk_type="table_summary",
                table_columns=list(dict.fromkeys(child_tags)),
                row_count=len(children),
                layout_type="tabular",
            )
        )
    for idx, child in enumerate(children, 1):
        text = "\n".join(t.strip() for t in child.itertext() if t.strip())
        if text:
            tag_name = _local(child.tag)
            ent_id = child.get("id") or child.get("name") or f"{tag_name}_{idx}"
            sections.append(
                Section(
                    (tag_name, str(ent_id)),
                    text,
                    chunk_type="entity_group",
                    entity_key=f"{tag_name}:{ent_id}",
                    layout_type="tabular",
                )
            )
    if not sections:
        text = "\n".join(t.strip() for t in root.itertext() if t.strip())
        sections = [Section((_local(root.tag),), text, chunk_type="entity_group")] if text else []
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="xml", is_tabular_or_entity=True)


def _parse_eml(data: bytes) -> ParsedDocument:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    head = "\n".join(f"{h}: {msg[h]}" for h in ("From", "To", "Cc", "Date", "Subject") if msg[h])
    body = msg.get_body(preferencelist=("plain", "html"))
    content = ""
    if body is not None:
        content = body.get_content()
        if body.get_content_type() == "text/html":
            content = "\n".join(s.text for s in _parse_html(content.encode("utf-8")).sections)
    sections = []
    if head:
        sections.append(Section(("Headers",), head))
    if content.strip():
        sections.append(Section(("Body",), content))
    return ParsedDocument(sections, structured=True, source_format="eml")


# ---------------------------------------------------------------- PDF
_PDF_IMG_TOKEN_RE = re.compile(r"\[\[__PDF_IMG_(\d+)__\]\]")


def _extract_pdf_page_image_y_positions(page: Any, reader: Any) -> dict[str, list[float]]:
    """Return a map of PDF XObject name (e.g. ``'img126'``) -> list of vertical ``y`` coordinates on ``page``."""
    from pypdf.generic import ContentStream  # type: ignore[import-not-found]

    positions: dict[str, list[float]] = {}
    try:
        contents = page.get_contents()
        if contents is None:
            return positions
        cs = ContentStream(contents, reader)
        last_cm_y: float | None = None
        for operands, op in cs.operations:
            if op == b"cm" and len(operands) == 6:
                try:
                    last_cm_y = float(operands[5])
                except (TypeError, ValueError):
                    pass
            elif op == b"Do" and operands:
                xname = str(operands[0]).lstrip("/")
                if last_cm_y is not None:
                    positions.setdefault(xname, []).append(last_cm_y)
    except Exception:
        logger.debug("Failed to parse PDF content stream image coordinates", exc_info=True)
    return positions


def _extract_pdf_page_text_with_markers(
    page: Any,
    reader: Any,
    page_img_global_idxs: list[tuple[str, int]],
) -> tuple[str, set[int]]:
    """Extract PDF page text with inline ``[[__PDF_IMG_<global_idx>__]]`` markers placed at their exact vertical Y position,
    and automatically promote larger-font title lines to Markdown ``## `` / ``### `` / ``#### `` sub-headings so section
    boundaries cleanly separate text and images across multi-section PDF pages.
    """
    xobj_y_map = _extract_pdf_page_image_y_positions(page, reader) if page_img_global_idxs else {}
    positioned_imgs: list[tuple[float, int]] = []
    used_counts: dict[str, int] = {}
    for raw_name, g_idx in page_img_global_idxs:
        base_xname = raw_name.rsplit(".", 1)[0].lstrip("/")
        y_list = xobj_y_map.get(base_xname) or xobj_y_map.get(raw_name.lstrip("/")) or []
        occ = used_counts.get(base_xname, 0)
        if occ < len(y_list):
            positioned_imgs.append((y_list[occ], g_idx))
            used_counts[base_xname] = occ + 1
        elif y_list:
            positioned_imgs.append((y_list[-1], g_idx))

    line_fragments: list[tuple[float, float, str]] = []
    try:
        def _visitor(text: str, cm: Any, tm: Any, font_dict: Any, font_size: float) -> None:
            if text and text.strip():
                try:
                    y_val = float(tm[5])
                except (TypeError, ValueError, IndexError):
                    y_val = 0.0
                line_fragments.append((y_val, float(font_size or 0.0), text))

        page.extract_text(visitor_text=_visitor)
    except Exception:
        return page.extract_text() or "", set()

    if not line_fragments:
        return page.extract_text() or "", set()

    # Group text fragments by rounded Y coordinate (in PDF top-to-bottom reading order)
    grouped_lines: list[tuple[float, float, str]] = []
    cur_y: float | None = None
    cur_max_fs: float = 0.0
    cur_parts: list[str] = []
    for y_val, fs_val, frag in line_fragments:
        if cur_y is None or abs(y_val - cur_y) <= 2.5:
            if cur_y is None:
                cur_y = y_val
            cur_max_fs = max(cur_max_fs, fs_val)
            cur_parts.append(frag.strip())
        else:
            line_str = re.sub(r"\s+", " ", " ".join(cur_parts)).strip()
            if line_str:
                grouped_lines.append((cur_y, cur_max_fs, line_str))
            cur_y = y_val
            cur_max_fs = fs_val
            cur_parts = [frag.strip()]
    if cur_y is not None and cur_parts:
        line_str = re.sub(r"\s+", " ", " ".join(cur_parts)).strip()
        if line_str:
            grouped_lines.append((cur_y, cur_max_fs, line_str))

    # Determine dominant body font size on the page so larger title lines (e.g. 22.7pt / 18.7pt / 17.3pt vs 14.7pt body)
    # are promoted to "##" / "###" / "####" section breaks
    fs_samples = sorted(fs for _, fs, txt in grouped_lines if len(txt) >= 15 and fs > 0)
    body_fs = fs_samples[len(fs_samples) // 2] if fs_samples else 14.7

    has_large_heading = False
    events: list[tuple[float, int, str]] = []  # (y_coord, sort_priority, line_text)
    for y_val, fs_val, l_txt in grouped_lines:
        out_line = l_txt
        if (
            body_fs > 0
            and fs_val >= body_fs + 1.8
            and 4 <= len(l_txt) <= 85
            and not l_txt.endswith((".", ",", ";", ":"))
            and not _heading_of(l_txt, markdown=False)
        ):
            has_large_heading = True
            if fs_val >= body_fs + 5.5:
                out_line = f"## {l_txt}"
            elif fs_val >= body_fs + 2.8:
                out_line = f"### {l_txt}"
            else:
                out_line = f"#### {l_txt}"
        events.append((y_val, 0, out_line))

    if not positioned_imgs and not has_large_heading:
        return page.extract_text() or "", set()

    placed_idxs: set[int] = set()
    for img_y, g_idx in positioned_imgs:
        events.append((img_y, 1, f"[[__PDF_IMG_{g_idx}__]]"))
        placed_idxs.add(g_idx)

    events.sort(key=lambda item: (-item[0], item[1]))
    combined_text = "\n".join(item[2] for item in events)
    return combined_text, placed_idxs


def _strip_pdf_image_markers(
    text: str,
    images: Sequence[ImageAsset] | None = None,
) -> tuple[str, list[int]]:
    """Extract ``[[__PDF_IMG_<idx>__]]`` markers from ``text`` and replace them with inline ``[Figure: <name>]`` anchors."""
    found: list[int] = []

    def _replace(m: re.Match[str]) -> str:
        idx = int(m.group(1))
        if idx not in found:
            found.append(idx)
        if images is not None and 0 <= idx < len(images):
            return f"[Figure: {images[idx].name}]"
        return ""

    cleaned = _PDF_IMG_TOKEN_RE.sub(_replace, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, found


def _parse_pdf(data: bytes, ocr: OcrProvider | None) -> ParsedDocument:
    pages: list[str] = []
    page_images: list[list[ImageAsset]] = []
    raw_pdf_pages: list[Any] = []
    pdf_reader: Any = None
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        pdf_reader = PdfReader(io.BytesIO(data))
        for page in pdf_reader.pages:
            raw_pdf_pages.append(page)
            pages.append(page.extract_text() or "")
            imgs: list[ImageAsset] = []
            try:
                # Identify XObject names referenced strictly as /SMask (alpha masks) so they are not indexed as visible images
                smask_xnames: set[str] = set()
                try:
                    res = page.get("/Resources")
                    if res and "/XObject" in res:
                        xobj_dict = res["/XObject"].get_object()
                        xobj_id_to_name = {
                             getattr(v, "indirect_reference", v): str(k).lstrip("/")
                            for k, v in xobj_dict.items()
                        }
                        for _, v in xobj_dict.items():
                            obj = v.get_object()
                            sm_ref = obj.get("/SMask")
                            if sm_ref is not None and sm_ref in xobj_id_to_name:
                                smask_xnames.add(xobj_id_to_name[sm_ref])
                except Exception:
                    pass
                for im in page.images:
                    im_name = getattr(im, "name", "image")
                    im_data = im.data
                    base_xname = im_name.rsplit(".", 1)[0].lstrip("/")
                    # Skip 1-bit grayscale alpha masks (soft masks paired with RGB icons)
                    if base_xname in smask_xnames or (im_name.lower().endswith(".png") and len(im_data) < 400):
                        continue
                    imgs.append(ImageAsset(im_name, _mime_for(im_name), im_data))
            except Exception:  # image extraction is best-effort; never fail the document
                logger.warning("PDF image extraction failed on a page", exc_info=True)
            page_images.append(imgs)
    except ImportError:
        if ocr is None:
            raise UnsupportedDocumentError("PDF parsing requires the 'pypdf' package") from None
    except Exception as exc:
        if ocr is None:
            raise UnsupportedDocumentError("Invalid PDF file") from exc

    total = sum(len(p.strip()) for p in pages)
    if total < 20 and ocr is not None:  # scanned PDF -> OCR the original file, keep it unstructured
        text = normalise_whitespace(ocr.extract_text(data, "application/pdf"))
        return ParsedDocument([Section((), text)] if text else [], source_format="pdf-ocr")

    images: list[ImageAsset] = []
    per_page: list[tuple[list[Section], int, list[int]]] = []
    heading_total = 0
    from app.services.ingestion.schematic_svg import build_schematic_image_asset

    for pno, text in enumerate(pages, 1):
        text = normalise_whitespace(text)
        idxs: list[int] = []
        page_named_idxs: list[tuple[str, int]] = []
        for im in page_images[pno - 1]:
            images.append(im)
            g_idx = len(images) - 1
            idxs.append(g_idx)
            page_named_idxs.append((im.name, g_idx))
        # If the PDF page draws a circuit/hydraulic schematic with native PDF vector paths (no raster bitmap),
        # synthesize an exact SVG diagram asset so the figure is preserved and displayed in retrieval.
        if not idxs and text:
            svg_asset = build_schematic_image_asset(text, page=pno)
            if svg_asset is not None:
                images.append(svg_asset)
                idxs.append(len(images) - 1)

        # Position-aware PDF text + inline image marker extraction so images above a section heading
        # are assigned only to the preceding section and never bleed into the section below.
        placed_idxs: set[int] = set()
        section_input_text = text
        has_md_headings = False
        if pdf_reader is not None and pno - 1 < len(raw_pdf_pages):
            marked_text, placed_idxs = _extract_pdf_page_text_with_markers(
                raw_pdf_pages[pno - 1],
                pdf_reader,
                page_named_idxs,
            )
            if placed_idxs or any(h in marked_text for h in ("## ", "### ", "#### ")):
                section_input_text = normalise_whitespace(marked_text)
                has_md_headings = any(h in section_input_text for h in ("## ", "### ", "#### "))

        page_stack: list[tuple[int, str]] = []
        secs, n = (
            split_text_into_sections(
                section_input_text,
                markdown=False,
                min_headings=1,
                page=pno,
                stack=page_stack,
            )
            if section_input_text
            else ([], 0)
        )
        if placed_idxs:
            unplaced = [i for i in idxs if i not in placed_idxs]
            cleaned_secs: list[Section] = []
            for s in secs:
                clean_txt, sec_imgs = _strip_pdf_image_markers(s.text, images)
                s.text = clean_txt
                s.image_indexes = sec_imgs + [i for i in unplaced if i not in sec_imgs]
                if s.text or s.image_indexes:
                    cleaned_secs.append(s)
            secs = cleaned_secs
            idxs = unplaced  # already scoped per section
        heading_total += n + (1 if has_md_headings else 0)
        per_page.append((secs, n, idxs))
    if heading_total >= 3:
        sections: list[Section] = []
        for secs, _, idxs in per_page:
            if secs and idxs:
                for s in secs:
                    if not s.image_indexes:
                        s.image_indexes = list(idxs)
            sections.extend(secs)
        return ParsedDocument(sections, images, structured=True, source_format="pdf")
    # Unstructured PDF -> Layout-Aware and Page-Level sections (1 Section per page with page number and page-scoped images)
    page_sections: list[Section] = []
    for pno, (_, _, idxs) in enumerate(per_page, 1):
        page_text = normalise_whitespace(pages[pno - 1])
        if page_text or idxs:
            page_sections.append(
                Section(
                    heading_path=(f"Page {pno}",),
                    text=page_text,
                    page=pno,
                    image_indexes=idxs,
                    chunk_type="page_layout",
                    layout_type="page_block",
                )
            )
    return ParsedDocument(page_sections, images, structured=False, source_format="pdf")


# ---------------------------------------------------------------- entry point
def _is_image(ext: str) -> bool:
    return ext in IMAGE_MIME


def parse_structured(
    data: bytes,
    filename: str,
    ocr: OcrProvider | None = None,
    *,
    caption_images: bool = False,
    max_caption_images: int = 20,
) -> ParsedDocument:
    """Parse ``data`` into sections (+ untouched images) using the best strategy for the format."""
    name = filename.lower()
    ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    base = filename.rsplit("/", 1)[-1]

    if _is_image(ext):
        caption = ""
        if ocr is not None:
            try:
                caption = normalise_whitespace(ocr.extract_text(data, IMAGE_MIME[ext]))
            except Exception:
                logger.warning("OCR failed for image %s; indexing filename only", filename, exc_info=True)
        text = caption or f"Image file: {base}"
        image = ImageAsset(base, IMAGE_MIME[ext], data)
        return ParsedDocument(
            [Section((base,), text, image_indexes=[0])], [image], structured=False, source_format="image"
        )

    if ext == ".docx":
        doc = _parse_docx(data)
    elif ext == ".pptx":
        doc = _parse_pptx(data)
    elif ext == ".xlsx":
        doc = _parse_xlsx(data)
    elif ext == ".pdf":
        doc = _parse_pdf(data, ocr)
    elif ext in {".html", ".htm"}:
        doc = _parse_html(data)
    elif ext == ".csv":
        doc = _parse_csv(data, base, None)
    elif ext == ".tsv":
        doc = _parse_csv(data, base, "\t")
    elif ext == ".json":
        doc = _parse_json(data, base)
    elif ext in {".jsonl", ".ndjson"}:
        doc = _parse_jsonl(data, base)
    elif ext == ".xml":
        doc = _parse_xml(data)
    elif ext == ".eml":
        doc = _parse_eml(data)
    elif ext in {".md", ".markdown"}:
        secs, n = split_text_into_sections(normalise_whitespace(_decode(data)), markdown=True)
        doc = ParsedDocument(secs, structured=n > 0, source_format="markdown")
    else:
        text = parse_document(data, filename, ocr)  # txt/rtf/log/...; raises for unsupported types
        secs, n = split_text_into_sections(text, min_headings=3)
        doc = ParsedDocument(secs, structured=n >= 3, source_format=ext.lstrip(".") or "text")

    cleaned: list[Section] = []
    for s in doc.sections:
        text = normalise_whitespace(s.text)
        if text or s.image_indexes:
            s.text = text
            cleaned.append(s)
    doc.sections = cleaned
    if not doc.sections:
        raise UnsupportedDocumentError("Document contains no extractable text")

    if caption_images and ocr is not None and doc.images:
        for idx, img in enumerate(doc.images[:max_caption_images]):
            if not img.mime_type.startswith("image/") or img.mime_type in {"image/x-emf", "image/x-wmf", "image/svg+xml"}:
                continue
            try:
                caption = normalise_whitespace(ocr.extract_text(img.data, img.mime_type))
            except Exception:
                logger.warning("Caption failed for embedded image %s", img.name, exc_info=True)
                continue
            if caption:
                for s in doc.sections:
                    if idx in s.image_indexes:
                        s.text = f"{s.text}\n[Image: {caption}]".strip()
                        break
    return doc
