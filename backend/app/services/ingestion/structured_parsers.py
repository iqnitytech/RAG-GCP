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
_NUMBERED = re.compile(r"^(\d+(?:\.\d+){0,4})[.)]?\s+(\S.{2,90})$")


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
    n = _NUMBERED.match(s)
    if n and not s.endswith((".", ",", ";")) and len(s.split()) <= 14:
        return n.group(1).count(".") + 1, s
    letters = [c for c in s if c.isalpha()]
    if (
        3 <= len(s) <= 80
        and len(letters) >= 3
        and sum(c.isupper() for c in letters) == len(letters)
        and len(s.split()) <= 10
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
                                images.append(
                                    ImageAsset(posixpath.basename(member), _mime_for(member), zf.read(member))
                                )
                                cur_images.append(len(images) - 1)
            elif tag == "tbl":
                for tr in child.iter():
                    if _local(tr.tag) == "tr":
                        cells = [
                            "".join(t.text or "" for t in tc.iter() if _local(t.tag) == "t").strip()
                            for tc in tr
                            if _local(tc.tag) == "tc"
                        ]
                        if any(cells):
                            lines.append(" | ".join(cells))
        flush()
    return ParsedDocument(sections, images, structured=heading_count > 0, source_format="docx")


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
def _row_text(header: list[str], row: list[str]) -> str:
    return " | ".join(f"{h.strip()}: {v.strip()}" for h, v in zip(header, row) if str(v).strip())


def _batched_rows(title: str, header: list[str], rows: list[list[str]]) -> list[Section]:
    out = []
    for start in range(0, len(rows), ROW_BATCH):
        batch = rows[start : start + ROW_BATCH]
        text = "\n".join(t for t in (_row_text(header, r) for r in batch) if t)
        if text:
            out.append(Section((title, f"rows {start + 1}-{start + len(batch)}"), text))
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
                sections.extend(_batched_rows(title, header, rows[1:] if len(rows) > 1 else rows))
        images = [
            ImageAsset(posixpath.basename(n), _mime_for(n), zf.read(n))
            for n in names
            if n.startswith("xl/media/") and not n.endswith("/")
        ]
        if sections and images:
            sections[0].image_indexes = list(range(len(images)))
    return ParsedDocument(sections, images, structured=True, source_format="xlsx")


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
        return ParsedDocument([Section((filename,), " | ".join(rows[0]))], structured=True, source_format="csv")
    return ParsedDocument(_batched_rows(filename, rows[0], rows[1:]), structured=True, source_format="csv")


def _parse_json(data: bytes, filename: str) -> ParsedDocument:
    try:
        doc = json.loads(_decode(data))
    except ValueError as exc:
        raise UnsupportedDocumentError("Invalid JSON file") from exc
    sections: list[Section] = []
    if isinstance(doc, dict) and doc:
        for key, value in doc.items():
            sections.append(Section((str(key),), json.dumps(value, indent=2, ensure_ascii=False)))
    elif isinstance(doc, list) and doc:
        for start in range(0, len(doc), 20):
            batch = doc[start : start + 20]
            sections.append(
                Section((filename, f"items {start + 1}-{start + len(batch)}"), json.dumps(batch, indent=2, ensure_ascii=False))
            )
    else:
        sections.append(Section((), json.dumps(doc, ensure_ascii=False)))
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="json")


def _parse_jsonl(data: bytes, filename: str) -> ParsedDocument:
    lines = [ln for ln in _decode(data).splitlines() if ln.strip()]
    for ln in lines:
        try:
            json.loads(ln)
        except ValueError as exc:
            raise UnsupportedDocumentError("Invalid JSONL file") from exc
    sections = [
        Section((filename, f"lines {s + 1}-{min(s + 20, len(lines))}"), "\n".join(lines[s : s + 20]))
        for s in range(0, len(lines), 20)
    ]
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="jsonl")


def _parse_xml(data: bytes) -> ParsedDocument:
    try:
        root = _xml_root(data)
    except ET.ParseError as exc:
        raise UnsupportedDocumentError("Invalid XML file") from exc
    children = list(root)
    sections = []
    for child in children:
        text = "\n".join(t.strip() for t in child.itertext() if t.strip())
        if text:
            sections.append(Section((_local(child.tag),), text))
    if not sections:
        text = "\n".join(t.strip() for t in root.itertext() if t.strip())
        sections = [Section((_local(root.tag),), text)] if text else []
    return ParsedDocument(sections, structured=len(sections) > 1, source_format="xml")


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
def _parse_pdf(data: bytes, ocr: OcrProvider | None) -> ParsedDocument:
    pages: list[str] = []
    page_images: list[list[ImageAsset]] = []
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(io.BytesIO(data))
        for page in reader.pages:
            pages.append(page.extract_text() or "")
            imgs: list[ImageAsset] = []
            try:
                for im in page.images:
                    imgs.append(ImageAsset(getattr(im, "name", "image"), _mime_for(getattr(im, "name", "")), im.data))
            except Exception:  # image extraction is best-effort; never fail the document
                logger.debug("PDF image extraction failed on a page", exc_info=True)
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
    stack: list[tuple[int, str]] = []
    heading_total = 0
    for pno, text in enumerate(pages, 1):
        text = normalise_whitespace(text)
        idxs = []
        for im in page_images[pno - 1]:
            images.append(im)
            idxs.append(len(images) - 1)
        secs, n = split_text_into_sections(text, min_headings=1, page=pno, stack=stack) if text else ([], 0)
        heading_total += n
        per_page.append((secs, n, idxs))
    if heading_total >= 3:
        sections: list[Section] = []
        for secs, _, idxs in per_page:
            if secs and idxs:
                secs[0].image_indexes = idxs
            sections.extend(secs)
        return ParsedDocument(sections, images, structured=True, source_format="pdf")
    # no usable structure: one block so overlap windows can span page boundaries
    joined = "\n\n".join(normalise_whitespace(p) for p in pages if p.strip())
    sec = Section((), joined, image_indexes=list(range(len(images))))
    return ParsedDocument([sec] if joined else [], images, structured=False, source_format="pdf")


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
