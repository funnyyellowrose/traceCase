"""Deterministic material extraction. CLI runs without application settings or credentials."""
from datetime import date, datetime, time
import hashlib
import io
import json
from pathlib import PurePath
import re
from xml.etree import ElementTree
import zipfile

VERSION = "structured-materials-v1"
MAX_BYTES = 16 * 1024 * 1024
MAX_TEXT = 100_000
MAX_CHUNKS = 512
CHUNK_CHARS = 1200


class ParseError(ValueError):
    pass


def ensure(condition, code):
    if not condition:
        raise ParseError(code)


class Output:
    def __init__(self):
        self.blocks, self.warnings, self.length = [], [], 0

    def warn(self, code, location=None, *, blocking=False):
        value = {"code": code, "location": location or {}, "blocking": blocking}
        if value not in self.warnings:
            self.warnings.append(value)

    def add(self, text, kind, location, headings=None, **metadata):
        if not text.strip():
            return
        ensure("\x00" not in text, "MATERIAL_TEXT_INVALID")
        self.length += len(text) + 2
        ensure(self.length <= MAX_TEXT, "MATERIAL_TEXT_LIMIT")
        self.blocks.append({"text": text, "kind": kind, "location": location,
                            "headings": list(headings or []), "metadata": metadata})

    def finish(self):
        ensure(self.blocks, "MATERIAL_EMPTY_OR_SCANNED")
        text, chunks = "", []
        for block in self.blocks:
            start = len(text) + (2 if text else 0)
            text += ("\n\n" if text else "") + block["text"]
            for offset in range(0, len(block["text"]), CHUNK_CHARS):
                part = block["text"][offset:offset + CHUNK_CHARS]
                chunks.append({**block, "text": part, "ordinal": len(chunks), "start": start + offset,
                    "end": start + offset + len(part), "sha256": hashlib.sha256(part.encode()).hexdigest(),
                    "block_part": offset // CHUNK_CHARS + 1, "block_chars": len(block["text"])})
                ensure(len(chunks) <= MAX_CHUNKS, "MATERIAL_CHUNK_LIMIT")
        return {"parser_version": VERSION, "text": text, "chunks": chunks, "warnings": self.warnings,
                "complete": not any(w["blocking"] for w in self.warnings)}


def check_package(data, kind):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            entries = package.infolist()
            ensure(len(entries) <= 1000, "MATERIAL_PACKAGE_LIMIT")
            ensure(sum(e.file_size for e in entries) <= 32 * 1024 * 1024, "MATERIAL_PACKAGE_LIMIT")
            ensure(all(e.file_size <= 8 * 1024 * 1024 and e.file_size <= max(1000, e.compress_size) * 200
                       and not e.flag_bits & 1 for e in entries), "MATERIAL_PACKAGE_LIMIT")
            names = set(package.namelist())
            ensure(("word/document.xml" if kind == ".docx" else "xl/workbook.xml") in names,
                   "MATERIAL_FORMAT_MISMATCH")
            ensure(not any("vbaProject" in name for name in names), "MATERIAL_MACROS_UNSUPPORTED")
            for entry in entries:
                if entry.filename.endswith((".xml", ".rels")):
                    value = package.read(entry)
                    ensure(b"<!DOCTYPE" not in value.upper() and b"<!ENTITY" not in value.upper(),
                           "MATERIAL_XML_DECLARATION_UNSUPPORTED")
            return names
    except zipfile.BadZipFile:
        raise ParseError("MATERIAL_PACKAGE_INVALID") from None


def markdown(data, output):
    from markdown_it import MarkdownIt
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ParseError("MATERIAL_UTF8_REQUIRED") from None
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    headings, table, headers, cells, row, row_number = [], None, [], [], None, 0
    kind = "paragraph"
    for token in tokens:
        if token.type == "heading_open":
            kind = "heading"
            headings = headings[:int(token.tag[1:]) - 1]
        elif token.type == "table_open":
            table, row_number, headers = token.map, 0, []
        elif token.type == "tr_open":
            cells, row = [], token.map
        elif token.type == "tr_close":
            location = {"line_start": (row[0] if row else table[0] + row_number + (1 if row_number else 0)) + 1,
                        "line_end": row[1] if row else table[0] + row_number + (2 if row_number else 1),
                        "table_line": table[0] + 1, "row": row_number + 1}
            if not row_number:
                headers = list(cells)
                value = " | ".join(cells)
            else:
                value = " | ".join(f"{headers[i] if i < len(headers) else str(i + 1)}: {v}" for i, v in enumerate(cells))
            output.add(value, "table_header" if not row_number else "table_row", location, headings,
                       headers=headers, cells=cells)
            row_number += 1
        elif token.type == "table_close":
            table = None
        elif token.type == "inline":
            value = token.content
            if table is not None:
                cells.append(value)
            else:
                if kind == "heading":
                    headings.append(value)
                output.add(value, kind, {"line_start": token.map[0] + 1, "line_end": token.map[1]}, headings)
                kind = "paragraph"
            if any(child.type == "image" for child in token.children or []):
                output.warn("EMBEDDED_IMAGE_NOT_EXTRACTED", {"line_start": token.map[0] + 1} if token.map else {})
        elif token.type in {"fence", "code_block", "html_block"}:
            output.add(token.content, "code" if token.type != "html_block" else "html",
                       {"line_start": token.map[0] + 1, "line_end": token.map[1]}, headings)
            if token.type == "html_block":
                output.warn("HTML_RENDERING_NOT_INTERPRETED", {"line_start": token.map[0] + 1})
    # Markdown source is never rendered as HTML or fetched for linked resources.


def docx(data, output, names):
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    document = Document(io.BytesIO(data))
    headings, paragraph_number, table_number = [], 0, 0
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            paragraph_number += 1
            style = item.style.name if item.style else ""
            match = re.fullmatch(r"Heading (\d+)", style)
            if match:
                headings = headings[:int(match[1]) - 1] + [item.text]
            output.add(item.text, "heading" if match else "paragraph", {"paragraph": paragraph_number}, headings, style=style)
            if item._p.xpath(".//w:numPr"):
                output.warn("DOCX_AUTOMATIC_NUMBERING_NOT_RENDERED", {"paragraph": paragraph_number})
        elif isinstance(item, Table):
            table_number += 1
            headers = []
            for number, row in enumerate(item.rows, 1):
                seen, values, merged = set(), [], []
                for column, cell in enumerate(row.cells, 1):
                    if cell._tc in seen:
                        merged.append(column)
                        values.append("")
                    else:
                        seen.add(cell._tc)
                        values.append(cell.text)
                    if cell.tables:
                        output.warn("DOCX_NESTED_TABLE_REQUIRES_MANUAL_MATERIAL", {"table": table_number, "row": number}, blocking=True)
                if number == 1:
                    headers = list(values)
                value = " | ".join(values) if number == 1 else " | ".join(
                    f"{headers[i] if i < len(headers) and headers[i] else str(i + 1)}: {v}" for i, v in enumerate(values))
                output.add(value, "table_header" if number == 1 else "table_row",
                    {"table": table_number, "row": number, "column_start": 1, "column_end": len(values)}, headings,
                    headers=headers, cells=values, merged_columns=merged)
    if any(name.startswith(("word/media/", "word/embeddings/", "word/charts/")) for name in names):
        output.warn("EMBEDDED_OBJECT_NOT_EXTRACTED")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        for name in sorted(names):
            if re.match(r"word/(header|footer|footnotes|endnotes|comments)\d*\.xml$", name):
                root = ElementTree.fromstring(package.read(name))
                extracted = False
                for number, paragraph in enumerate(root.iter(namespace + "p"), 1):
                    content = "".join(node.text or "" if node.tag == namespace + "t" else
                        "\t" if node.tag == namespace + "tab" else "\n" if node.tag in {namespace + "br", namespace + "cr"} else ""
                        for node in paragraph.iter())
                    if content.strip():
                        output.add(content, "auxiliary", {"part": name, "paragraph": number})
                        extracted = True
                if extracted:
                    output.warn("DOCX_AUXILIARY_LAYOUT_REQUIRES_REVIEW", {"part": name})
        complex_tags = {namespace + name for name in
                        ("ins", "del", "altChunk", "txbxContent", "sdt", "fldSimple", "fldChar", "sym")}
        root = ElementTree.fromstring(package.read("word/document.xml"))
        if any(node.tag in complex_tags or node.tag == "{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath"
               for node in root.iter()):
            output.warn("DOCX_TRACKED_OR_COMPLEX_CONTENT", blocking=True)


def scalar(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value) if value is not None else ""


def xlsx(data, output, names):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    workbook = load_workbook(io.BytesIO(data), read_only=False, data_only=False, keep_links=False)
    cached = load_workbook(io.BytesIO(data), read_only=False, data_only=True, keep_links=False)
    try:
        ensure(len(workbook.worksheets) <= 32, "MATERIAL_SHEET_LIMIT")
        ensure(sum(s.max_row * s.max_column for s in workbook) <= 100_000, "MATERIAL_CELL_LIMIT")
        for sheet in workbook:
            headers = []
            if sheet.sheet_state != "visible":
                output.warn("HIDDEN_SHEET_INCLUDED", {"sheet": sheet.title})
            for row in sheet.iter_rows():
                if not any(cell.value is not None or cell.comment for cell in row):
                    continue
                values, notes, formulas, formats = [], [], {}, {}
                for cell in row:
                    value = cell.value
                    if cell.data_type == "f":
                        formulas[cell.coordinate] = {"formula": value, "cached": scalar(cached[sheet.title][cell.coordinate].value)}
                        output.warn("FORMULA_NOT_EVALUATED", {"sheet": sheet.title, "cell": cell.coordinate})
                    if cell.comment:
                        notes.append(f"{cell.coordinate}: {cell.comment.text}")
                    if cell.number_format != "General":
                        formats[cell.coordinate] = cell.number_format
                    values.append(scalar(value))
                number = row[0].row
                first = not headers
                if first:
                    headers = list(values)
                value = " | ".join(values) if first else " | ".join(
                    f"{headers[i] if i < len(headers) and headers[i] else get_column_letter(i + 1)}: {v}" for i, v in enumerate(values))
                if notes:
                    value += "\n" + "\n".join(notes)
                output.add(value, "table_header" if first else "table_row",
                    {"sheet": sheet.title, "range": f"A{number}:{get_column_letter(len(row))}{number}", "row": number},
                    [sheet.title], headers=headers, cells=values, notes=notes, formulas=formulas, number_formats=formats,
                    merged_ranges=[str(r) for r in sheet.merged_cells.ranges if r.min_row <= number <= r.max_row],
                    hidden_row=bool(sheet.row_dimensions[number].hidden),
                    hidden_columns=[c for c, dimension in sheet.column_dimensions.items() if dimension.hidden])
        if any(name.startswith(("xl/drawings/", "xl/charts/", "xl/pivotTables/", "xl/externalLinks/")) for name in names):
            output.warn("SPREADSHEET_COMPLEX_OBJECT_NOT_EXTRACTED")
    finally:
        workbook.close()
        cached.close()


def pdf(data, output):
    from pypdf import PdfReader
    ensure(data.startswith(b"%PDF-"), "MATERIAL_FORMAT_MISMATCH")
    reader = PdfReader(io.BytesIO(data), strict=True)
    ensure(not reader.is_encrypted, "MATERIAL_ENCRYPTED_UNSUPPORTED")
    ensure(1 <= len(reader.pages) <= 50, "MATERIAL_PAGE_LIMIT")
    output.warn("PDF_LAYOUT_REQUIRES_REVIEW")
    for number, page in enumerate(reader.pages, 1):
        text = page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=False) or ""
        images = len(page.images)
        if not text.strip():
            output.warn("PDF_SCANNED_PAGE" if images else "PDF_EMPTY_PAGE", {"page": number}, blocking=bool(images))
        elif images:
            output.warn("EMBEDDED_IMAGE_NOT_EXTRACTED", {"page": number})
        for start, line in enumerate(text.splitlines(), 1):
            output.add(line.rstrip(), "page_line", {"page": number, "line_start": start, "line_end": start})
    if reader.trailer["/Root"].get("/AcroForm"):
        output.warn("PDF_FORM_VALUES_REQUIRE_REVIEW")


def parse(filename, data):
    ensure(0 < len(data) <= MAX_BYTES, "MATERIAL_SIZE_INVALID")
    kind = PurePath(filename).suffix.lower()
    output = Output()
    if kind == ".md":
        markdown(data, output)
    elif kind in {".docx", ".xlsx"}:
        names = check_package(data, kind)
        (docx if kind == ".docx" else xlsx)(data, output, names)
    elif kind == ".pdf":
        pdf(data, output)
    else:
        raise ParseError("MATERIAL_FORMAT_UNSUPPORTED")
    result = output.finish()
    result["source_sha256"] = hashlib.sha256(data).hexdigest()
    return result


def main():
    import ctypes
    import os
    import resource
    import signal
    import sys
    # The parser dies with its worker and cannot inherit application secrets or file handles.
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
        if os.getppid() == 1:
            raise SystemExit(1)
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    try:
        result = parse(sys.argv[1], sys.stdin.buffer.read(MAX_BYTES + 1))
        sys.stdout.write(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except ParseError as error:
        sys.stdout.write(json.dumps({"ok": False, "code": str(error)}))
    except Exception:
        sys.stdout.write(json.dumps({"ok": False, "code": "MATERIAL_PARSE_FAILED"}))


if __name__ == "__main__":
    main()
