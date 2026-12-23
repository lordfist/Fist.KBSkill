#!/usr/bin/env python3
"""Prepare immutable experiment evidence into bounded, searchable JSONL.

The preparer performs static, read-only parsing.  It never executes source
code, Office macros, PDF actions, HTML scripts, formulas, or external links.
Generated material is written only below the exact KnowledgeBase root and is
bound to the source's registered SHA-256 before and after parsing.
"""

from __future__ import annotations

import argparse
import ast
import codecs
import collections
import csv
import datetime as dt
import hashlib
import html.parser
import io
import json
import locale
import logging
import math
import os
import re
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from xml.etree import ElementTree as ET
from xml.parsers import expat


from . import kb_store as store  # v08 state, validation and commit protocol; configured root.


KB_ROOT = store.KB_ROOT
EXPERIMENT_ROOT = store.BINDING_ROOT
PREPARED_ROOT = KB_ROOT / "prepared"

PREPARER_VERSION = store.PREPARER_VERSION
MAX_ARCHIVE_ENTRIES = 20_000
MAX_MEMBER_SIZE = 128 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED = 768 * 1024 * 1024
MAX_COMPRESSION_RATIO = 2_000
TARGET_CHARS = 1_200
HARD_CHARS = 1_800
MAX_HEADING_CHARS = 200
# Leave room for the reader's source metadata and continuation envelope.
MAX_PREPARED_ITEM_TOKENS = 4_000
MAX_FRAGMENT_TOKENS = 2_500
MAX_TEXT_FILE_BYTES = 32 * 1024 * 1024
MAX_ODS_ROW_CELLS = 100_000
MAX_ODS_MATERIAL_CELLS = 1_000_000
# What zipfile raises for a damaged container or member, or for a compression method it does not support.
ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, ValueError)

CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# Bytes that a text in a single-byte encoding or UTF-8 hardly has: controls other than tab, line ends and escape.
CONTROL_BYTES = bytes(code for code in range(32) if code not in b"\t\n\f\r\x1b")
# A name in any alphabet, from its start (which keeps the time linear); addresses joined to each other count as one.
EMAIL_RE = re.compile(r"(?<![\w.%+\u0300-\u036f-])(?:[\w.%+\u0300-\u036f-]++@[A-Z0-9.-]+\.[A-Z]{2,}\b)+", re.I)
IPV4_RE = re.compile(r"(?<![\w.])(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?!\.?\w)")
UUID_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9A-Za-z])", re.I)
LONG_SECRET_RE = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{40,}(?![0-9A-Za-z])")
# A key may follow a prefix joined by "_" (DB_PASSWORD) and may be quoted: "password": or config['password'] =.
ASSIGN_SECRET_RE = re.compile(
    r"(?i)(?<![^\W_])(password|passwd|pwd|api[_-]?key|access[_-]?key|secret(?:[_-]?key)?|token|session[_-]?id)\b"
    r"((?:[\"']\]?)?\s*[:=]\s*)([\"']?)([^\s,;\"']{6,})([\"']?)"
)
URL_QUERY_RE = re.compile(r"([?&](?:token|key|secret|password|session)\s*=)[^&#\s]+", re.I)
SENSITIVE_COLUMN_RE = re.compile(
    r"(?:^|_)(?:id|guid|uuid|cookie|clientkey|device|user|panel|fingerprint|hash|email|ip|token|secret|session)(?:_|$)",
    re.I,
)


class PrepareError(RuntimeError):
    pass


def describe(exc: BaseException) -> str:
    """The message of an expected failure; an unforeseen one also names its type."""
    return str(exc) if isinstance(exc, (PrepareError, OSError)) else f"{type(exc).__name__}: {exc}".rstrip(": ")


def failure(exc: Exception) -> dict[str, Any]:
    """The error payload of any failure, so that none escapes as a traceback instead of one JSON result."""
    return exc.payload() if isinstance(exc, store.KBError) else {"code": "prepare_failed", "message": describe(exc)}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def emit(value: Any, *, compact: bool = False) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=None if compact else 2,
                                separators=(",", ":") if compact else None) + "\n")


def clean_text(value: str) -> str:
    value = CONTROL_CHAR_RE.sub(" ", value)
    return re.sub(r"[ \t\r\f\v]+", " ", value).strip()


def redact_text(value: str, counts: collections.Counter[str]) -> str:
    def replace(pattern: re.Pattern[str], replacement: str, name: str, text: str) -> str:
        def repl(_match: re.Match[str]) -> str:
            counts[name] += 1
            return replacement

        return pattern.sub(repl, text)

    value = replace(EMAIL_RE, "[REDACTED_EMAIL]", "email", value)
    value = replace(IPV4_RE, "[REDACTED_IP]", "ip", value)
    value = replace(UUID_RE, "[REDACTED_UUID]", "uuid", value)
    value = replace(LONG_SECRET_RE, "[REDACTED_LONG_VALUE]", "long_value", value)

    def secret_repl(match: re.Match[str]) -> str:
        counts["credential"] += 1
        return f"{match.group(1)}{match.group(2)}[REDACTED_CREDENTIAL]"

    value = ASSIGN_SECRET_RE.sub(secret_repl, value)

    def url_repl(match: re.Match[str]) -> str:
        counts["url_credential"] += 1
        return match.group(1) + "[REDACTED_URL_VALUE]"

    return URL_QUERY_RE.sub(url_repl, value)


def bounded_text(value: str) -> list[str]:
    """Flowing text: its spacing carries no meaning, so it is collapsed and chunks end at a space."""
    value = clean_text(value)
    if not value:
        return []
    chunks: list[str] = []
    start = 0
    while len(value) - start > HARD_CHARS:
        split = value.rfind(" ", start, start + TARGET_CHARS)
        if split < start + TARGET_CHARS // 2:
            split = start + TARGET_CHARS
        chunks.append(value[start:split].strip())
        start = split
        while value[start].isspace():  # the text ends with another character
            start += 1
    chunks.append(value[start:])
    return chunks


def bounded_lines(value: str) -> list[str]:
    """Code and plain text: indentation and spacing carry meaning, so chunks keep every character (a control
    character becomes a space) and end after a line, else after a space. Joined together they give the text back,
    except that blank chunks are left out."""
    value = CONTROL_CHAR_RE.sub(" ", value)
    if not value.strip():
        return []
    chunks: list[str] = []
    start = 0
    while len(value) - start > HARD_CHARS:
        end = limit = start + TARGET_CHARS
        for mark in ("\n", " "):
            cut = value.rfind(mark, start, limit) + 1
            if cut >= start + TARGET_CHARS // 2:
                end = cut
                break
        chunks.append(value[start:end])
        start = end
    chunks.append(value[start:])
    return [chunk for chunk in chunks if chunk.strip()]


def heading_label(text: str) -> str:
    """A heading is repeated on every row below it, so a long one is cut there; its full text has a row of its own."""
    return text if len(text) <= MAX_HEADING_CHARS else text[:MAX_HEADING_CHARS - 1] + "\u2026"


def add_unread(coverage: dict[str, Any], *notes: str) -> None:
    """Say what was not read; the words "not read" make the preparation partial."""
    if joined := "; ".join(filter(None, (coverage.get("unread"), *notes))):
        coverage["unread"] = joined


def archive_preflight(path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise PrepareError(f"archive has too many entries: {len(infos)}")
            total = 0
            normalized: set[str] = set()
            for info in infos:
                name = info.filename.replace("\\", "/")
                pure = PurePosixPath(name)
                if pure.is_absolute() or ".." in pure.parts:
                    raise PrepareError(f"unsafe archive member path: {name!r}")
                folded = str(pure).casefold()
                if folded in normalized:
                    raise PrepareError(f"duplicate normalized archive member: {name!r}")
                normalized.add(folded)
                if info.flag_bits & 0x1:
                    raise PrepareError(f"encrypted archive member is unsupported: {name!r}")
                if info.file_size > MAX_MEMBER_SIZE:
                    raise PrepareError(f"archive member is too large: {name!r}")
                total += info.file_size
                if total > MAX_ARCHIVE_UNCOMPRESSED:
                    raise PrepareError("archive expands beyond the configured safety ceiling")
                if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                    raise PrepareError(f"suspicious compression ratio: {name!r}")
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if unix_mode and (unix_mode & 0o170000) not in {0, 0o100000, 0o040000}:
                    raise PrepareError(f"archive contains a link or special member: {name!r}")
            return {
                "entry_count": len(infos),
                "uncompressed_bytes": total,
                "compressed_bytes": path.stat().st_size,
            }
    except ARCHIVE_ERRORS as exc:
        raise PrepareError(f"invalid ZIP container: {path}: {describe(exc)}") from exc


def safe_xml_bytes(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        return archive.read(name)
    except KeyError as exc:
        raise PrepareError(f"required XML member is missing: {name}") from exc
    except ARCHIVE_ERRORS as exc:
        raise PrepareError(f"archive member {name!r} is damaged or uses unsupported compression: {describe(exc)}") from exc


def refuse_doctype(payload: bytes, label: str) -> None:
    """Refuse a document type declaration, the only place that can define entities, before the real parse.

    The XML parser itself finds it, so encodings, comments and CDATA cannot hide or imitate one. It can only stand
    before the first element, where this stops. Expat finishes a block it was given even after the declaration was
    reported, so blocks are small enough that entities defined and used within one cannot expand to anything large.
    """
    seen: list[str] = []
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = lambda *_: seen.append("doctype")
    parser.StartElementHandler = lambda *_: seen.append("element")
    try:
        for start in range(0, len(payload), 256):
            parser.Parse(payload[start:start + 256], False)
            if seen:
                break
        else:
            parser.Parse(b"", True)
    except (expat.ExpatError, LookupError, ValueError) as exc:  # the last two: an unknown or unsupported encoding
        if not seen:
            raise PrepareError(f"malformed XML in {label}: {exc}") from exc
    if seen[:1] == ["doctype"]:
        raise PrepareError(f"DTD/entity declarations are unsupported in {label}")


def parse_xml(payload: bytes, label: str) -> ET.Element:
    refuse_doctype(payload, label)
    try:
        return ET.fromstring(payload)
    except ET.ParseError as exc:
        raise PrepareError(f"malformed XML in {label}: {exc}") from exc


def add_text_records(
    output: list[dict[str, Any]],
    record_type: str,
    locator_prefix: str,
    indexed_values: list[tuple[int, str, str | None]],
    redactions: collections.Counter[str],
) -> None:
    pending: list[str] = []
    start_index: int | None = None
    end_index: int | None = None
    heading: str | None = None

    def flush() -> None:
        nonlocal pending, start_index, end_index, heading
        if not pending or start_index is None or end_index is None:
            pending = []
            return
        joined = redact_text("\n".join(pending), redactions)
        for part_index, part in enumerate(bounded_text(joined), 1):
            row: dict[str, Any] = {
                "type": record_type,
                "locator": f"{locator_prefix}:{start_index}-{end_index}/chunk:{part_index}",
                "text": part,
            }
            if heading:
                row["heading"] = heading
            output.append(row)
        pending = []
        start_index = None
        end_index = None

    for index, text, row_heading in indexed_values:
        text = clean_text(text)
        if not text:
            continue
        projected = len("\n".join(pending)) + len(text) + 1
        if pending and (row_heading != heading or projected > TARGET_CHARS):
            flush()
        if start_index is None:
            start_index = index
            heading = row_heading
        end_index = index
        pending.append(text)
    flush()


def qname(namespace: str, local: str) -> str:
    return f"{{{namespace}}}{local}"


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
MATH_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
# Word's "Strict Open XML" format has the same elements in other namespaces.
STRICT_NS = {
    "http://purl.oclc.org/ooxml/wordprocessingml/main": W_NS,
    "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing": WP_NS,
    "http://purl.oclc.org/ooxml/officeDocument/math": MATH_NS,
}
# Content controls, custom XML and tracked insertions only wrap content, at any level. What was deleted or moved away
# is no longer content, and the properties of a wrapper never were.
WORD_WRAPPERS = {qname(W_NS, name) for name in ("sdt", "sdtContent", "customXml", "ins", "moveTo")}
WORD_DROPPED = {qname(W_NS, name) for name in ("del", "moveFrom", "sdtPr", "sdtEndPr", "customXmlPr")}
WORD_DELETED = {  # rows and cells that carry this mark are deleted as a whole
    qname(W_NS, "tr"): f"{qname(W_NS, 'trPr')}/{qname(W_NS, 'del')}",
    qname(W_NS, "tc"): f"{qname(W_NS, 'tcPr')}/{qname(W_NS, 'cellDel')}",
}
WORD_VISUALS = {qname(W_NS, name) for name in ("drawing", "pict", "object")}
WORD_IMPORTS = {qname(W_NS, name) for name in ("altChunk", "subDoc")}
WORD_VALUES = {qname(W_NS, name) for name in ("sym", "ddList", "checkBox")}
# Characters of the old symbol fonts: Greek letters, common signs, boxes, ticks and the arrows and faces of AutoCorrect.
WORD_SYMBOLS = {
    "symbol": {**dict(zip(range(0x41, 0x5b), "\u0391\u0392\u03a7\u0394\u0395\u03a6\u0393\u0397\u0399\u03d1\u039a\u039b\u039c\u039d\u039f\u03a0\u0398\u03a1\u03a3\u03a4\u03a5\u03c2\u03a9\u039e\u03a8\u0396")),
               **dict(zip(range(0x61, 0x7b), "\u03b1\u03b2\u03c7\u03b4\u03b5\u03c6\u03b3\u03b7\u03b9\u03d5\u03ba\u03bb\u03bc\u03bd\u03bf\u03c0\u03b8\u03c1\u03c3\u03c4\u03c5\u03d6\u03c9\u03be\u03c8\u03b6")),
               0xa3: "\u2264", 0xb3: "\u2265", 0xb9: "\u2260", 0xbb: "\u2248", 0xb1: "\u00b1", 0xb4: "\u00d7", 0xb8: "\u00f7",
               0xa5: "\u221e", 0xb0: "\u00b0", 0xb7: "\u2022", 0xac: "\u2190", 0xae: "\u2192"},
    "wingdings": {0xa8: "\u2610", 0x6f: "\u2610", 0xfe: "\u2611", 0xfd: "\u2612", 0xfc: "\u2713", 0xfb: "\u2717",
                  0xdf: "\u2190", 0xe0: "\u2192", 0x4a: "\u263a", 0x4c: "\u2639"},
}


def word_value(element: ET.Element) -> str:
    """The character of a symbol, or the chosen value of an old-style form field; empty when it is not certain."""
    def value(item: ET.Element | None, default: str = "") -> str:
        return default if item is None else item.attrib.get(qname(W_NS, "val"), default)

    if element.tag == qname(W_NS, "checkBox"):
        state = element.find(qname(W_NS, "checked"))
        state = element.find(qname(W_NS, "default")) if state is None else state
        return "\u2610" if state is None or value(state, "1") in {"0", "false", "off"} else "\u2611"
    try:
        if element.tag == qname(W_NS, "ddList"):
            chosen = element.find(qname(W_NS, "result"))
            chosen = element.find(qname(W_NS, "default")) if chosen is None else chosen
            entries = element.findall(qname(W_NS, "listEntry"))
            index = int(value(chosen, "0"))
            return value(entries[index]) if index >= 0 else ""
        code = int(element.attrib.get(qname(W_NS, "char"), ""), 16)
    except (ValueError, IndexError):
        return ""
    font = element.attrib.get(qname(W_NS, "font"), "").casefold()
    if font in WORD_SYMBOLS and (code < 0x100 or 0xf000 <= code < 0xf100):
        return WORD_SYMBOLS[font].get(code & 0xff, "")
    # Any other code names the character itself, unless it is private to the font.
    return chr(code) if 0xff < code < 0xd800 or 0xf900 <= code <= 0xffff else ""


def word_part(archive: zipfile.ZipFile, name: str) -> ET.Element:
    """One part as its current content in the transitional namespaces, without wrappers around blocks, rows or runs.
    Of the alternative versions of one content, the first with text counts, else the first."""
    def transitional(tag: str) -> str:
        namespace, _, local = tag[1:].partition("}")
        return qname(STRICT_NS[namespace], local) if namespace in STRICT_NS else tag

    root = parse_xml(safe_xml_bytes(archive, name), name)
    strict = root.tag != transitional(root.tag)
    with_text: set[ET.Element] = set()
    for element in reversed(list(root.iter())):  # children before their parents
        if strict:
            element.tag = transitional(element.tag)
            for key in list(element.attrib):
                element.attrib[transitional(key)] = element.attrib.pop(key)
        if element.tag in WORD_VALUES and (text := word_value(element)):
            element.tag, element.text = qname(W_NS, "t"), text
        if element.tag not in WORD_DROPPED and (
                (element.tag == qname(W_NS, "t") and element.text) or not with_text.isdisjoint(element)):
            with_text.add(element)
    parents = [root]
    while parents:
        parent = parents.pop()
        children: list[ET.Element] = []
        pending = list(reversed(parent))
        while pending:
            child = pending.pop()
            if child.tag in WORD_WRAPPERS:
                pending.extend(reversed(child))
            elif child.tag == qname(MC_NS, "AlternateContent") and len(child):
                pending.extend(reversed(next((version for version in child if version in with_text), child[0])))
            elif child.tag not in WORD_DROPPED and not (
                    child.tag in WORD_DELETED and child.find(WORD_DELETED[child.tag]) is not None):
                children.append(child)
        parent[:] = children
        parents.extend(children)
    return root


def word_text(element: ET.Element) -> str:
    """The text of a paragraph, or of a cell; paragraphs inside it, as in a cell or text box, are separate lines."""
    pieces: list[str] = []
    edge = "\x1e"  # cannot occur in XML text, so only these are merged below
    pending: list[ET.Element | str] = [element]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            pieces.append(node)
            continue
        if node.tag == qname(W_NS, "t") and node.text:
            pieces.append(node.text)
        elif node.tag == qname(W_NS, "sym"):
            pieces.append("\ufffd")  # not certain, and counted as unread
        elif node.tag in {qname(W_NS, "tab"), qname(W_NS, "ptab")}:
            pieces.append("\t")
        elif node.tag in {qname(W_NS, "br"), qname(W_NS, "cr")}:
            pieces.append("\n")
        elif node.tag == qname(W_NS, "noBreakHyphen"):
            pieces.append("-")
        elif node.tag == qname(W_NS, "p") and node is not element:
            pieces.append(edge)
            pending.append(edge)
        pending.extend(reversed(node))
    return clean_text(re.sub(edge + "+", "\n", "".join(pieces)))


def word_paragraphs(part: ET.Element) -> Iterable[ET.Element]:
    """Paragraphs in document order. One inside another, as in a text box, belongs to the outer one's text."""
    pending = [part]
    while pending:
        element = pending.pop()
        if element.tag == qname(W_NS, "p"):
            yield element
        else:
            pending.extend(reversed(element))


def word_paragraph_style(element: ET.Element) -> str | None:
    ppr = element.find(qname(W_NS, "pPr"))
    if ppr is None:
        return None
    style = ppr.find(qname(W_NS, "pStyle"))
    if style is None:
        return None
    return style.attrib.get(qname(W_NS, "val"))


def visual_references(element: ET.Element, locator: str, redactions: collections.Counter[str]) -> list[dict[str, Any]]:
    return [
        {
            "type": "visual_reference",
            "locator": f"{locator}/visual:{drawing_index}",
            "data": {
                "name": redact_text(docpr.attrib.get("name", ""), redactions),
                "alternative_text": redact_text(docpr.attrib.get("descr") or docpr.attrib.get("title") or "", redactions),
                "inspection": "not rendered by preparer",
            },
        }
        for drawing_index, docpr in enumerate(element.iter(qname(WP_NS, "docPr")), 1)
    ]


def prepare_docx(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    archive_info = archive_preflight(path)
    rows: list[dict[str, Any]] = []
    coverage: dict[str, Any] = {
        "text": "document body plus available headers, footers, footnotes and endnotes",
        "tables": "structural cell text",
        "visuals": "inventory and embedded alternative text only; no rendering or OCR",
        "macros": "not executed",
        "external_relationships": "inventoried only; not followed",
    }
    with zipfile.ZipFile(path, "r") as archive:
        names = {info.filename for info in archive.infolist()}
        root = word_part(archive, "word/document.xml")
        body = root.find(qname(W_NS, "body"))
        elements = collections.Counter(element.tag for element in root.iter())
        paragraph_index = 0
        table_index = 0
        pending_paragraphs: list[tuple[int, str, str | None]] = []
        current_heading: str | None = None
        if body is not None:
            for child in list(body):
                text = "" if child.tag == qname(W_NS, "tbl") else word_text(child)
                # Any other block that has text is read like a paragraph, so no unknown wrapper can hide it.
                if child.tag == qname(W_NS, "p") or text:
                    paragraph_index += 1
                    style = word_paragraph_style(child)
                    if style and "heading" in style.casefold() and text:
                        # A label repeated on later rows: redacted, but counted only as the body text it also is.
                        current_heading = heading_label(redact_text(text, collections.Counter()))
                    pending_paragraphs.append((paragraph_index, text, current_heading))
                    rows.extend(visual_references(child, f"paragraph:{paragraph_index}", redactions))
                elif child.tag == qname(W_NS, "tbl"):
                    add_text_records(rows, "paragraph", "paragraph", pending_paragraphs, redactions)
                    pending_paragraphs = []
                    table_index += 1
                    for row_index, tr in enumerate(child.findall(qname(W_NS, "tr")), 1):
                        cells = [
                            redact_text(word_text(cell), redactions)
                            for cell in tr.findall(qname(W_NS, "tc"))
                        ]
                        if any(cells):
                            rows.append(
                                {
                                    "type": "table_row",
                                    "locator": f"table:{table_index}/row:{row_index}",
                                    "data": {"cells": cells, "heading": current_heading},
                                }
                            )
                        rows.extend(visual_references(tr, f"table:{table_index}/row:{row_index}", redactions))
            add_text_records(rows, "paragraph", "paragraph", pending_paragraphs, redactions)

        for prefix, kind in (
            ("word/header", "header"),
            ("word/footer", "footer"),
            ("word/footnotes", "footnote"),
            ("word/endnotes", "endnote"),
        ):
            for name in sorted(item for item in names if item.startswith(prefix) and item.endswith(".xml")):
                part = word_part(archive, name)
                elements.update(element.tag for element in part.iter())
                values: list[tuple[int, str, str | None]] = []
                for index, paragraph in enumerate(word_paragraphs(part), 1):
                    values.append((index, word_text(paragraph), None))
                add_text_records(rows, kind, name, values, redactions)
                rows.extend(visual_references(part, name, redactions))

        media = sorted(name for name in names if name.startswith("word/media/") and not name.endswith("/"))
        if media:
            rows.append(
                {
                    "type": "media_inventory",
                    "locator": "package:word/media",
                    "data": {
                        "count": len(media),
                        "members": media,
                        "coverage": "bytes left inside original source; no extraction or rendering",
                    },
                }
            )
        # Media that none of these parts shows (a picture bullet, for example) is still content that was not read.
        embedded = [name for name in names if name.startswith("word/embeddings/") and not name.endswith("/")]
        visuals = sum(elements[tag] for tag in WORD_VISUALS) or len(media) + len(embedded)
        if visuals:
            coverage["visuals"] = (f"pictures, drawings or embedded objects not rendered or inspected: {visuals}; "
                                   "inventory and embedded alternative text only")
        if imports := sum(elements[tag] for tag in WORD_IMPORTS):
            add_unread(coverage, f"imported or linked documents not read: {imports}")
        if equations := elements[qname(MATH_NS, "oMath")]:
            add_unread(coverage, f"equations not read: {equations}")
        if values := sum(elements[tag] for tag in WORD_VALUES):
            add_unread(coverage, f"symbols or form fields not read: {values}")
        if "word/comments.xml" in names:
            if comments := word_part(archive, "word/comments.xml").findall(qname(W_NS, "comment")):
                add_unread(coverage, f"comments not read: {len(comments)}")

        external: list[dict[str, str]] = []
        for name in sorted(item for item in names if item.endswith(".rels")):
            rel_root = parse_xml(safe_xml_bytes(archive, name), name)
            for rel in rel_root.iter(qname(PKG_REL_NS, "Relationship")):
                if rel.attrib.get("TargetMode") == "External":
                    external.append(
                        {
                            "part": name,
                            "type": rel.attrib.get("Type", ""),
                            "target": redact_text(rel.attrib.get("Target", ""), redactions),
                        }
                    )
        if external:
            rows.append(
                {
                    "type": "external_relationship_inventory",
                    "locator": "package:relationships",
                    "data": external,
                }
            )

        if "docProps/core.xml" in names:
            props = parse_xml(safe_xml_bytes(archive, "docProps/core.xml"), "docProps/core.xml")
            metadata = {
                child.tag.rsplit("}", 1)[-1]: redact_text(clean_text(child.text or ""), redactions)
                for child in list(props)
                if child.text
            }
            rows.insert(0, {"type": "document_metadata", "locator": "package:core-properties", "data": metadata})

    coverage["archive"] = archive_info
    coverage["body_paragraphs"] = paragraph_index
    coverage["body_tables"] = table_index
    return rows, coverage


def prepare_pdf(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise PrepareError("pypdf is unavailable; PDF preparation cannot proceed") from exc
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(str(path), strict=False)
    except Exception as exc:
        raise PrepareError(f"PDF reader could not open {path.name}: {type(exc).__name__}") from exc
    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception:
            unlocked = 0
        if not unlocked:
            raise PrepareError("encrypted PDF cannot be read without a password")
    rows: list[dict[str, Any]] = []
    metadata = {}
    if reader.metadata:
        metadata = {
            str(key): redact_text(clean_text(str(value)), redactions)
            for key, value in reader.metadata.items()
            if value is not None
        }
    if metadata:
        rows.append({"type": "document_metadata", "locator": "pdf:metadata", "data": metadata})
    empty_pages: list[int] = []
    for page_number, page in enumerate(reader.pages, 1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        text = redact_text(text, redactions)
        parts = bounded_text(text)
        if not parts:
            empty_pages.append(page_number)
        for part_index, part in enumerate(parts, 1):
            rows.append(
                {
                    "type": "page_text",
                    "locator": f"page:{page_number}/chunk:{part_index}",
                    "text": part,
                }
            )
    coverage = {
        "pages": len(reader.pages),
        "text": "pypdf page-text extraction; reading order and tables may be imperfect",
        "textless_pages": empty_pages,
        "visuals": "not rendered or inspected by preparer",
        "ocr": "not performed",
        "attachments_and_actions": "not executed or extracted",
    }
    return rows, coverage


class StaticHTMLCollector(html.parser.HTMLParser):
    BLOCKS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre", "td", "th", "caption",
              "div", "section", "article", "main", "header", "footer", "aside", "nav", "body",
              "ul", "ol", "table", "tr", "blockquote", "dl", "dt", "dd", "figure", "figcaption"}
    HIDDEN = {"head", "script", "style", "noscript", "template"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    # End tags that HTML lets authors omit: other content ends the head, and these end an open <p> in the same scope.
    HEAD_CONTENT = {"base", "link", "meta", "noscript", "script", "style", "template", "title"}
    ENDS_P = (BLOCKS - {"body", "caption", "td", "th", "tr"}) | {"address", "center", "details", "fieldset", "form", "hr", "menu"}
    P_SCOPE = {"button", "caption", "object", "table", "td", "template", "th"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str]] = []
        self.current_tag: str | None = None
        self.current: list[str] = []
        # Per open element: tag, whether hidden, the nearest block, and the position of the <p> that a block would end.
        self.stack: list[tuple[str, bool, str, int | None]] = []
        self.open: collections.Counter[str] = collections.Counter()
        self.hiding: int | None = None  # position of the element that hides, and whether it hid text
        self.hid_text = False
        self.unclosed = 0  # hiding elements ended only by another one or the file, so they may have hidden too much
        self.references: list[dict[str, str]] = []

    def flush(self) -> None:
        if self.current_tag and self.current:
            text = clean_text("".join(self.current))
            if text:
                self.blocks.append((self.current_tag, text))
        self.current_tag = None
        self.current = []

    def end(self, position: int) -> None:
        """End the element at this position, and with it everything still open inside."""
        if any(tag in self.BLOCKS and not hidden for tag, hidden, *_ in self.stack[position:]):
            self.flush()
        if self.hiding is not None and self.hiding >= position:
            self.unclosed += self.hid_text and self.hiding > position
            self.hiding = None
        self.open.subtract(tag for tag, *_ in self.stack[position:])
        del self.stack[position:]

    def finish(self) -> None:
        self.close()
        self.flush()
        self.unclosed += self.hid_text and self.hiding is not None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        if self.stack and self.stack[-1][0] == "head" and tag not in self.HEAD_CONTENT:
            self.end(len(self.stack) - 1)
        if self.stack and tag in self.ENDS_P and self.stack[-1][3] is not None:
            self.end(self.stack[-1][3])
        attr = {key.casefold(): value or "" for key, value in attrs}
        if tag in {"a", "img", "iframe", "link", "script"}:
            key = "href" if "href" in attr else "src" if "src" in attr else None
            if key and attr[key]:
                target = attr[key]
                if target.startswith("data:"):
                    target = "[DATA_URI_OMITTED]"
                self.references.append({"tag": tag, "attribute": key, "target": target})
        hidden = ((bool(self.stack) and self.stack[-1][1]) or tag in self.HIDDEN
                  or "hidden" in attr or bool(re.search(
                      r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)",
                      attr.get("style", ""), re.I)))
        if tag in self.BLOCKS and not hidden:
            self.flush()
        if tag not in self.VOID:
            position = len(self.stack)
            _, _, block, paragraph = self.stack[-1] if self.stack else ("", False, "text", None)
            self.stack.append((tag, hidden, tag if tag in self.BLOCKS else block,
                               position if tag == "p" else None if tag in self.P_SCOPE else paragraph))
            self.open[tag] += 1
            if hidden and self.hiding is None:
                self.hiding, self.hid_text = position, False
        elif tag in {"br", "hr"} and not hidden:
            self.handle_data("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.casefold() not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self.open[tag]:  # so the search always ends what it passes, and the time stays linear
            position = len(self.stack) - 1
            while self.stack[position][0] != tag:
                position -= 1
            self.end(position)
        elif tag == "p" and not (self.stack and self.stack[-1][1]):
            self.flush()  # its <p> was ended by a block, but the text before and after it is still apart

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1][0] == "head" and data.strip():
            self.end(len(self.stack) - 1)
        if self.stack and self.stack[-1][1]:
            self.hid_text = self.hid_text or bool(data.strip())
            return
        if self.current_tag is None:
            self.current_tag = self.stack[-1][2] if self.stack else "text"
        self.current.append(data)


def legacy_code_page() -> str:
    """This computer's own Windows code page when it is a single-byte cp125x one, else cp1252. Unlike most locale
    functions, getencoding() reports the real one even under -X utf8."""
    page = locale.getencoding().casefold()
    return page if re.fullmatch(r"cp125\d", page) else "cp1252"


def control_count(payload: bytes) -> int:
    return len(payload) - len(payload.translate(None, CONTROL_BYTES))


def utf16_alphabet(payload: bytes) -> str | None:
    """UTF-16 without a byte-order mark needs strong evidence, because almost any bytes decode as UTF-16. In text of
    an alphabet more than half of the high bytes are controls (0 for Latin, 4 for Cyrillic), and hardly a low byte is 0."""
    if len(payload) % 2:
        return None
    halves = payload[0::2], payload[1::2]
    controls = [control_count(half) for half in halves]
    high = int(controls[1] >= controls[0])
    if controls[high] * 4 > len(payload) and halves[1 - high].count(0) * 50 <= controls[high]:
        return "utf-16-le" if high else "utf-16-be"
    return None


def utf16_cjk(payload: bytes) -> str | None:
    """The same for Chinese, Japanese and Korean, when the bytes are no other text: they include controls as well as
    bytes above 127, and nearly every character is a common one. (Other text read as UTF-16 looks Chinese too, except
    at its spaces.)"""
    above = len(payload.translate(None, bytes(range(128))))
    if control_count(payload) * 100 >= len(payload) and above * 20 >= len(payload):
        for encoding in ("utf-16-le", "utf-16-be"):
            try:
                text = payload.decode(encoding)
            except UnicodeDecodeError:
                continue
            others = re.sub(r"[\t\n\r -~\u2010-\u2027\u3000-\u30ff\u4e00-\u9fff\uac00-\ud7a3\uff00-\uffef]+", "", text)
            if len(others) * 20 <= len(text):
                return encoding
    return None


def decode_text_file(path: Path) -> tuple[str, dict[str, str]]:
    """The text, and the coverage entries that say how it was decoded. Zero characters show that a file is not what it
    was read as, so redaction could miss anything in it: it is refused, unless they are only padding."""
    size = path.stat().st_size
    if size > MAX_TEXT_FILE_BYTES:
        raise PrepareError(f"text file exceeds {MAX_TEXT_FILE_BYTES} byte safety ceiling")
    text, coverage = decode_text(path.read_bytes(), path.name)
    unpadded = re.sub("\0{4,}", " ", text)
    if "\0" in unpadded:
        raise PrepareError(f"text contains zero bytes, so its encoding is unknown or mixed: {path.name}")
    if unpadded != text:
        add_unread(coverage, f"zero characters (padding) not read: {text.count(chr(0))}")
    return unpadded, coverage


def decode_text(payload: bytes, name: str) -> tuple[str, dict[str, str]]:
    """Bytes that are not Unicode text do not name their code page, so that one is assumed, and the coverage says so."""
    if payload.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):  # first: one of them begins like UTF-16
        wide = "utf-32"
    elif payload.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        wide = "utf-16"
    else:
        wide = utf16_alphabet(payload)
    if wide:
        try:
            return payload.decode(wide), {"encoding": wide}
        except UnicodeDecodeError as exc:
            raise PrepareError(f"{wide[:6].upper()} text is damaged or mixed with another encoding: {name}") from exc
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if (text is None or "\0" in text) and (wide := utf16_cjk(payload)):
        return payload.decode(wide), {"encoding": wide}
    if text is not None:
        return text, {"encoding": "utf-8-sig"}
    if payload.startswith(codecs.BOM_UTF8):
        text = payload.decode("utf-8-sig", errors="replace")
        replaced = text.count("\ufffd") - payload.count("\ufffd".encode())
        return text, {"encoding": "utf-8-sig",
                      "encoding_basis": f"byte-order mark; imperfect, invalid bytes replaced: {replaced}"}
    basis = "assumed; the file has no byte-order mark and is not valid UTF-8"
    page = legacy_code_page()
    for encoding in dict.fromkeys((page, "cp1252")):
        try:
            return payload.decode(encoding), {"encoding": encoding, "encoding_basis": basis}
        except UnicodeDecodeError:
            continue
    text = payload.decode(page, errors="replace")
    replaced = text.count("\ufffd")
    return text, {"encoding": page, "encoding_basis": f"{basis}; imperfect, undefined bytes replaced: {replaced}"}


def prepare_html(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = decode_text_file(path)
    collector = StaticHTMLCollector()
    try:
        collector.feed(text)
        collector.finish()
    except Exception as exc:
        raise PrepareError(f"HTML parsing failed: {type(exc).__name__}") from exc
    rows: list[dict[str, Any]] = []
    current_heading: str | None = None
    for index, (tag, value) in enumerate(collector.blocks, 1):
        value = redact_text(value, redactions)
        if tag.startswith("h") and len(tag) == 2:
            current_heading = heading_label(clean_text(value))
        for part_index, part in enumerate(bounded_text(value), 1):
            row: dict[str, Any] = {
                "type": "html_block",
                "locator": f"html:block:{index}/chunk:{part_index}",
                "text": part,
                "html_tag": tag,
            }
            if current_heading:
                row["heading"] = current_heading
            rows.append(row)
    if collector.references:
        rows.append(
            {
                "type": "reference_inventory",
                "locator": "html:references",
                "data": [
                    {**item, "target": redact_text(item["target"], redactions)}
                    for item in collector.references
                ],
            }
        )
    coverage = {
        **encoding,
        "visible_and_inline_code_blocks": len(collector.blocks),
        "references": len(collector.references),
        "scripts": "script/style/template/noscript/head content omitted; no execution or fetching",
        "visibility": "static text in document order; hidden attributes and inline display:none/visibility:hidden omitted; external CSS and rendering not evaluated",
        "external_resources": "not fetched",
    }
    if collector.unclosed:
        add_unread(coverage, f"text after hidden elements without an end tag not read: {collector.unclosed}")
    return rows, coverage


def infer_delimiter(sample: str) -> str:
    # Parse complete records: cutting inside a quoted field changes its meaning.
    # Ragged data rows remain supported; widths cannot resolve two plausible headers.
    viable: list[str] = []
    for delimiter in (",", ";", "\t", "|"):
        reader = csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter, strict=True)
        try:
            header = next(reader, [])
            if len(header) < 2:
                continue
            for index, _row in enumerate(reader):
                if index >= 99:
                    break
        except csv.Error:
            continue
        viable.append(delimiter)
    if not viable:
        raise PrepareError("CSV delimiter could not be inferred")
    if len(viable) > 1:
        raise PrepareError("CSV delimiter is ambiguous among " + repr(viable))
    return viable[0]


def numeric(value: str) -> float | None:
    candidate = value.strip().replace("%", "")
    if not candidate:
        return None
    try:
        number = float(candidate)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def summarize_table_rows(
    headers: list[str],
    rows: Iterable[tuple[list[tuple[str, float | None]], int]],
    redactions: collections.Counter[str],
) -> tuple[dict[str, Any], int]:
    """Aggregate (row, repetition) pairs; a cell is its text and the number it counts as, if any. A repeated row
    weighs as if it were written out, but is never expanded."""
    column_count = len(headers)
    nonempty = [0] * column_count
    numeric_count = [0] * column_count
    products: list[list[float]] = [[] for _ in range(column_count)]
    lowest = [math.inf] * column_count
    highest = [-math.inf] * column_count
    row_count = 0
    for row, repeat in rows:
        row_count += repeat
        found: collections.Counter[str] = collections.Counter()
        # Only cells that exist take time; many short rows under a wide header do not multiply.
        for index, (value, number) in zip(range(column_count), row):
            if not value.strip():
                continue
            nonempty[index] += repeat
            if number is not None:
                numeric_count[index] += repeat
                products[index].append(number * repeat)
                lowest[index] = min(lowest[index], number)
                highest[index] = max(highest[index], number)
            # Count redactions without persisting the raw value.
            redact_text(value, found)
        for name, count in found.items():
            redactions[name] += count * repeat
    # A header is a label: redacted like any text, while the original decides whether its column is sensitive.
    labels = [redact_text(clean_text(header), redactions) for header in headers]
    columns: list[dict[str, Any]] = []
    for index, header in enumerate(headers):
        column: dict[str, Any] = {
            "name": labels[index] or f"column_{index + 1}",
            "sensitive_name": bool(SENSITIVE_COLUMN_RE.search(clean_text(header))),
            "nonempty": nonempty[index],
            "missing": row_count - nonempty[index],
            "numeric_count": numeric_count[index],
        }
        if numeric_count[index] and not column["sensitive_name"]:
            column["numeric_summary"] = {"min": lowest[index], "max": highest[index]}
            try:
                total = math.fsum(products[index])
            except (OverflowError, ValueError):  # beyond the largest number there is no sum or mean to give
                total = math.inf
            if math.isfinite(total):
                column["numeric_summary"].update({"sum": total, "mean": total / numeric_count[index]})
        columns.append(column)
    return {"columns": columns, "headers": labels}, row_count


def prepare_csv(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = decode_text_file(path)
    delimiter = infer_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        headers = next(reader)
    except StopIteration:
        headers = []
    try:
        rows = (([(value, numeric(value)) for value in row], 1) for row in reader)
        summary, count = summarize_table_rows(headers, rows, redactions)
    except csv.Error as exc:
        raise PrepareError(f"CSV record parsing failed near physical line {reader.line_num}") from exc
    summary.update({"delimiter": delimiter, "row_count": count})
    return [
        {
            "type": "table_summary",
            "locator": "csv:table",
            "data": summary,
        }
    ], {
        **encoding,
        "rows": count,
        "columns": len(headers),
        "raw_rows": "not retained, except the first row, which is kept as the column names",
        "formulas": "not evaluated",
    }


ODS_TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
ODS_TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
ODS_OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"


def ods_cell(cell: ET.Element) -> tuple[str, float | None]:
    """The text of a cell and the number it counts as. How a number is displayed depends on the format and language of
    the sheet (1.234 is 1234 in Croatian), so its stored value counts. A date, time or boolean is not a number."""
    parts: list[str] = []
    for paragraph in cell.iter(qname(ODS_TEXT_NS, "p")):
        parts.append("".join(paragraph.itertext()))
    text = clean_text(" ".join(parts))
    kind = cell.attrib.get(qname(ODS_OFFICE_NS, "value-type"))
    stored = cell.attrib.get(qname(ODS_OFFICE_NS, "value"), "") if kind in {"float", "currency", "percentage"} else ""
    number = numeric(stored)
    if number is not None and (re.fullmatch(r"#[^\W\d_]\S*", text) or
                               number == 0 and re.fullmatch(r"[^\W\d_]+ ?: ?5\d\d", text)):
        return text, None  # an error such as #DIV/0! or Err:502, stored as 0
    if number is None:
        return text, None if kind in {"date", "time", "boolean"} else numeric(text)
    # A number that is stored but not displayed is content too. One long enough for a secret pattern (40 digits) is
    # checked as stored, because its display may be rounded.
    return stored if not text or len(stored) >= 40 else text, number


ODS_ROW_GROUPS = {qname(ODS_TABLE_NS, name) for name in ("table-header-rows", "table-row-group", "table-rows")}


def ods_rows(sheet: ET.Element) -> Iterable[ET.Element]:
    """The rows of one sheet in order, also inside print-title and outline groups. Cells are not searched, so a table
    nested in one adds no rows. (Column groups hold only column definitions; cells are always in rows.)"""
    pending = list(reversed(sheet))
    while pending:
        element = pending.pop()
        if element.tag == qname(ODS_TABLE_NS, "table-row"):
            yield element
        elif element.tag in ODS_ROW_GROUPS:
            pending.extend(reversed(element))


def ods_repetition(element: ET.Element, attribute: str, limit: int, sheet: str) -> int:
    value = element.attrib.get(qname(ODS_TABLE_NS, attribute), "1")
    try:
        repeat = int(value)
    except ValueError as exc:
        raise PrepareError(f"ODS {attribute} is not a whole number in sheet {sheet!r}: {value[:40]!r}") from exc
    if repeat < 1:
        raise PrepareError(f"ODS {attribute} must be positive in sheet {sheet!r}")
    if repeat > limit:
        raise PrepareError(f"ODS {attribute} is excessive in sheet {sheet!r}")
    return repeat


def prepare_ods(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    archive_info = archive_preflight(path)
    with zipfile.ZipFile(path, "r") as archive:
        root = parse_xml(safe_xml_bytes(archive, "content.xml"), "content.xml")
    comments = list(root.iter(qname(ODS_OFFICE_NS, "annotation")))
    for comment in comments:  # inside a cell, but not part of its content; what follows one in a text is
        tail = comment.tail
        comment.clear()
        comment.tail = tail
    rows: list[dict[str, Any]] = []
    sheet_count = 0
    total_logical_rows = 0
    material_cells = 0
    for sheet in root.iter(qname(ODS_TABLE_NS, "table")):
        sheet_count += 1
        name = sheet.attrib.get(qname(ODS_TABLE_NS, "name"), f"Sheet{sheet_count}")
        hidden = sheet.attrib.get(qname(ODS_TABLE_NS, "display")) == "false"
        material_rows: list[tuple[list[tuple[str, float | None]], int]] = []
        logical_rows = 0
        formula_count = 0
        for row in ods_rows(sheet):
            # ODS producers write equal neighbouring rows, and the unused tail of a
            # spreadsheet, as one repeated row. Count it arithmetically; never expand it.
            row_repeat = ods_repetition(row, "number-rows-repeated", 10_000_000, name)
            logical_rows += row_repeat
            values: list[tuple[str, float | None]] = []
            pending_blanks = 0
            for cell in list(row):
                if cell.tag not in {qname(ODS_TABLE_NS, "table-cell"), qname(ODS_TABLE_NS, "covered-table-cell")}:
                    continue
                col_repeat = ods_repetition(cell, "number-columns-repeated", 100_000, name)
                value = ods_cell(cell)
                if qname(ODS_TABLE_NS, "formula") in cell.attrib:
                    formula_count += col_repeat * row_repeat
                if value[0]:
                    extent = len(values) + pending_blanks + col_repeat
                    if extent > MAX_ODS_ROW_CELLS or material_cells + extent > MAX_ODS_MATERIAL_CELLS:
                        raise PrepareError(
                            "ODS material cell limit exceeded: "
                            f"row limit {MAX_ODS_ROW_CELLS}, document limit {MAX_ODS_MATERIAL_CELLS}"
                        )
                    values.extend([("", None)] * pending_blanks)
                    pending_blanks = 0
                    values.extend([value] * col_repeat)
                else:
                    # Empty prefixes/interior cells still occupy columns. Trailing
                    # unused spreadsheet cells need no allocation.
                    pending_blanks += col_repeat
            if values:
                material_rows.append((values, row_repeat))
                material_cells += len(values)
            if len(material_rows) > 100_000:
                raise PrepareError(f"ODS sheet has too many material rows: {name!r}")
        total_logical_rows += logical_rows
        header_row, header_repeat = material_rows[0] if material_rows else ([], 1)
        data_rows = material_rows[1:]
        if header_repeat > 1:  # one of the equal rows is the header, the others are data
            data_rows.insert(0, (header_row, header_repeat - 1))
        summary, material_count = summarize_table_rows([text for text, _ in header_row], data_rows, redactions)
        summary.update(
            {
                "sheet": redact_text(name, redactions),
                "hidden": hidden,
                "logical_rows_including_repetition": logical_rows,
                "material_data_rows": material_count,
                "formula_cell_count": formula_count,
            }
        )
        rows.append(
            {
                "type": "sheet_summary",
                "locator": f"ods:sheet:{sheet_count}",
                "data": summary,
            }
        )
    return rows, {
        "archive": archive_info,
        "sheets": sheet_count,
        "logical_rows": total_logical_rows,
        "raw_rows": "not retained, except the first filled row of each sheet, which is kept as the column names",
        "formulas": "counted as inert text; not evaluated",
        "external_data": "not refreshed or followed",
        **({"unread": f"comments not read: {len(comments)}"} if comments else {}),
    }


def prepare_python(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = decode_text_file(path)
    rows: list[dict[str, Any]] = []
    syntax_status = "valid"
    try:
        tree = ast.parse(text, filename=path.name)
    except SyntaxError as exc:
        syntax_status = f"syntax_error_at_line_{exc.lineno}"
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                rows.append(
                    {
                        "type": "code_symbol",
                        "locator": f"line:{node.lineno}-{getattr(node, 'end_lineno', node.lineno)}",
                        "data": {
                            "kind": kind,
                            "name": node.name,
                            "docstring": redact_text(ast.get_docstring(node) or "", redactions),
                        },
                    }
                )
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                rows.append(
                    {
                        "type": "import_reference",
                        "locator": f"line:{node.lineno}",
                        "data": {
                            "module": getattr(node, "module", None),
                            "names": names,
                            "followed": False,
                        },
                    }
                )
    lines = text.splitlines()
    start = 1
    while start <= len(lines):
        end = start
        content: list[str] = []
        while end <= len(lines) and len("\n".join(content)) < TARGET_CHARS and end - start < 80:
            content.append(lines[end - 1])
            end += 1
        value = redact_text("\n".join(content), redactions)
        for part_index, part in enumerate(bounded_lines(value), 1):
            rows.append(
                {
                    "type": "code_chunk",
                    "locator": f"line:{start}-{end - 1}/chunk:{part_index}",
                    "text": part,
                }
            )
        start = end
    return rows, {
        **encoding,
        "language": "python",
        "syntax": syntax_status,
        "execution": "not executed or imported",
        "imports": "inventoried only; not followed",
    }


def prepare_text_or_code(path: Path, redactions: collections.Counter[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = decode_text_file(path)
    text = redact_text(text, redactions)
    lines = text.splitlines()
    rows: list[dict[str, Any]] = []
    start = 1
    while start <= len(lines):
        end = start
        content: list[str] = []
        while end <= len(lines) and len("\n".join(content)) < TARGET_CHARS and end - start < 100:
            content.append(lines[end - 1])
            end += 1
        for part_index, part in enumerate(bounded_lines("\n".join(content)), 1):
            rows.append(
                {
                    "type": "text_chunk",
                    "locator": f"line:{start}-{end - 1}/chunk:{part_index}",
                    "text": part,
                }
            )
        start = end
    return rows, {
        **encoding,
        "text": "static bounded line chunks",
        "execution": "not executed",
        "external_references": "not followed",
    }


def parser_for(path: Path):
    suffix = path.suffix.casefold()
    if suffix == ".docx":
        return "docx-zip-xml", prepare_docx
    if suffix == ".pdf":
        return "pdf-pypdf", prepare_pdf
    if suffix in {".html", ".htm"}:
        return "html-static", prepare_html
    if suffix == ".csv":
        return "csv-safe-aggregate", prepare_csv
    if suffix == ".ods":
        return "ods-zip-xml-safe-aggregate", prepare_ods
    if suffix == ".py":
        return "python-ast-static", prepare_python
    if suffix in {".txt", ".md", ".rst", ".json", ".xml", ".js", ".ts", ".cs", ".sln", ".csproj", ".scala", ".sql", ".yaml", ".yml"}:
        return "static-text", prepare_text_or_code
    raise PrepareError(f"unsupported preparation format: {suffix or '[no extension]'}")


def effective_preparation_level(source: dict[str, Any], path: Path, status: str) -> str:
    existing = source.get("preparation")
    prior = existing.get("level") if isinstance(existing, dict) else None
    suffix = path.suffix.casefold()
    # Older preparers called a DOCX complete even when it had pictures; do not carry that claim forward.
    overclaimed = suffix == ".docx" and status == "partial" and prior == "complete_relevant_extraction"
    if prior not in {None, "registered_only", "external_reference"} and not overclaimed:
        return str(prior)
    if suffix in {".csv", ".ods"}:
        return "structured_tables"
    if suffix == ".docx" and status == "prepared":
        return "complete_relevant_extraction"
    return "searchable_text"


def validate_source_path(path: Path) -> Path:
    if not path.is_absolute():
        raise PrepareError("source path must be absolute")
    raw_without_drive = str(path)[len(path.drive) :]
    if ":" in raw_without_drive:
        raise PrepareError("NTFS alternate-data-stream syntax is not allowed")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise PrepareError(f"source cannot be resolved: {path}") from exc
    if not resolved.is_file():
        raise PrepareError(f"source is not a regular file: {path}")
    if not store.within(resolved, EXPERIMENT_ROOT) or store.within(resolved, KB_ROOT):
        raise PrepareError(f"source must be inside the project folder and outside the KB folder: {path}")
    return resolved


def inspect_path(path: Path) -> dict[str, Any]:
    resolved = validate_source_path(path)
    result: dict[str, Any] = {
        "path": str(resolved),
        "size_bytes": resolved.stat().st_size,
        "sha256": store.sha256_file(resolved),
        "suffix": resolved.suffix.casefold(),
    }
    if resolved.suffix.casefold() in {".docx", ".ods"}:
        result["container"] = archive_preflight(resolved)
    if resolved.suffix.casefold() == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(resolved), strict=False)
            result["pdf"] = {"pages": len(reader.pages), "encrypted": bool(reader.is_encrypted)}
        except Exception as exc:
            result["pdf"] = {"readable": False, "error_type": type(exc).__name__}
    return result


def bounded_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep small rows intact; split large JSON structures without losing values.

    Continuations identify the original row and ordered JSON-pointer fragments.
    Container fragments declare their type/count; value fragments retain whole
    subtrees. Long strings carry exact character offsets, including whitespace.
    The original row can therefore be reconstructed without guessing omitted
    keys, list positions, text separators or nested context.
    """
    if store.estimate_tokens(row) <= MAX_PREPARED_ITEM_TOKENS and (
        "text" not in row or len(str(row["text"])) <= HARD_CHARS
    ):
        return [row]
    locator = str(row.get("locator", ""))
    fragments: list[dict[str, Any]] = []

    def visit(value: Any, pointer: str) -> None:
        fragment = {"pointer": pointer, "value": value}
        if store.estimate_tokens(fragment) <= MAX_FRAGMENT_TOKENS and not (
            isinstance(value, str) and len(value) > HARD_CHARS
        ):
            fragments.append(fragment)
        elif isinstance(value, dict):
            fragments.append({"pointer": pointer, "container": "object", "count": len(value)})
            for key, item in value.items():
                visit(item, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
        elif isinstance(value, list):
            fragments.append({"pointer": pointer, "container": "array", "count": len(value)})
            pending: list[Any] = []
            start = 0

            def flush_items() -> None:
                if pending:
                    fragments.append({"pointer": pointer, "items": list(pending), "start": start,
                                      "end": start + len(pending), "total_items": len(value)})
                    pending.clear()

            for index, item in enumerate(value):
                candidate = {"pointer": pointer, "items": [*pending, item],
                             "start": start, "end": index + 1, "total_items": len(value)}
                if store.estimate_tokens(candidate) > MAX_FRAGMENT_TOKENS:
                    flush_items()
                    start = index
                    candidate["items"] = [item]
                    candidate["start"] = start
                if store.estimate_tokens(candidate) > MAX_FRAGMENT_TOKENS:
                    visit(item, pointer + "/" + str(index))
                    start = index + 1
                else:
                    pending.append(item)
            flush_items()
        elif isinstance(value, str):
            for start in range(0, len(value), TARGET_CHARS):
                text = value[start:start + TARGET_CHARS]
                fragments.append({"pointer": pointer, "text": text, "start": start,
                                  "end": start + len(text), "total_chars": len(value)})
        else:
            raise PrepareError(f"unrepresentable oversized value at {locator}{pointer}")

    visit(row, "")
    total = len(fragments)
    output = []
    for index, fragment in enumerate(fragments, 1):
        part = {"type": "structured_fragment", "locator": f"{locator}/part:{index}",
                "original_type": row.get("type"),
                "continuation": {"format": "json-pointer-v1", "source_locator": locator,
                                 "part": index, "total_parts": total},
                "fragment": fragment}
        if store.estimate_tokens(part) > MAX_PREPARED_ITEM_TOKENS:
            raise PrepareError(f"prepared locator or structure exceeds bounded item limit at {locator}")
        output.append(part)
    return output


def has_body_content(row: dict[str, Any]) -> bool:
    """Whether a row holds content of the body: not of a header or note, an inventory, or an empty table."""
    values = {"table_row": "cells", "table_summary": "columns", "sheet_summary": "columns"}.get(row["type"])
    return any(row["data"][values]) if values else row["type"] in {
        "paragraph", "page_text", "html_block", "text_chunk", "code_chunk"}


def duplicates(values: Iterable[str]) -> list[str]:
    seen, repeated = set(), []
    for value in values:
        if value in seen and value not in repeated:
            repeated.append(value)
        seen.add(value)
    return repeated


def make_prepared(
    source: dict[str, Any], path: Path, preparation_version: int
) -> tuple[list[dict[str, Any]], bytes, dict[str, Any]]:
    expected = str(source.get("sha256", "")).upper()
    before = store.sha256_file(path)
    if before != expected:
        raise PrepareError(
            f"registered source hash mismatch for {source['source_id']}: expected {expected}, actual {before}"
        )
    redactions: collections.Counter[str] = collections.Counter()
    parser_name, parser = parser_for(path)
    try:
        content_rows, coverage = parser(path, redactions)
    except Exception as exc:  # one source fails the whole call, so say which one
        raise PrepareError(f"{source['source_id']} could not be prepared: {describe(exc)}") from exc
    after = store.sha256_file(path)
    if after != before:
        raise PrepareError(f"source changed during preparation: {source['source_id']}")
    if not any(has_body_content(row) for row in content_rows):
        # Nothing was found: either there is nothing (white space or a byte-order mark at most), or it was not read.
        if path.read_bytes().strip(b"\xef\xbb\xbf\xff\xfe \t\r\n"):
            add_unread(coverage, "no text was found in the document body; text stored in an unknown form is not read")
        else:
            coverage["content"] = "none; the file is empty"
    summary = redact_text(str(source.get("summary", "")), redactions)
    meta = {
        "type": "meta",
        "source_id": source["source_id"],
        "source_sha256": before,
        "preparation_version": preparation_version,
        "preparer_version": PREPARER_VERSION,
        "parser": parser_name,
        "generated_at": utc_now(),
        "coverage": coverage,
        "redactions": dict(sorted(redactions.items())),
    }
    if store.estimate_tokens(meta) > MAX_PREPARED_ITEM_TOKENS:
        raise PrepareError("preparation metadata exceeds bounded item limit; narrow the input before preparation")
    rows: list[dict[str, Any]] = [meta]
    if summary:
        rows.extend(bounded_rows({"type": "summary", "locator": "catalog:summary", "text": summary}))
    for content in content_rows:
        rows.extend(bounded_rows(content))
    repeated = duplicates(str(row.get("locator")) for row in rows[1:] if row.get("locator"))
    if repeated:
        raise PrepareError(f"duplicate prepared locators: {repeated[:3]}")
    for row in rows:
        if store.estimate_tokens(row) > MAX_PREPARED_ITEM_TOKENS:
            raise PrepareError(f"prepared item exceeds bounded limit at {row.get('locator')}")
    payload = store.jsonl_bytes(rows)
    result = {"source_id": source["source_id"], "path": str(path), "source_sha256": before, "parser": parser_name,
              "records": len(rows), "coverage": coverage, "redactions": dict(sorted(redactions.items()))}
    return rows, payload, result


def command_inspect(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "inspection": inspect_path(Path(args.path))}


def prepare(source_ids: list[str], actor: str, upgrade: bool = False) -> dict[str, Any]:
    """Prepare registered file sources as one revision. Prepared files, catalog and core are published by one commit,
    core last; a commit that cannot finish puts the earlier prepared files back."""
    progress = {"replaced": [], "committed": False, "verified": False, "cleanup_errors": []}
    try:
        with store.writing():
            return _prepare(source_ids, actor, upgrade, progress)
    except Exception as exc:
        outcome, stage = store.outcome_for(progress)
        result = {"ok": False, "outcome": outcome, "error": failure(exc)}
        if outcome != "not_written" or progress.get("rolled_back"):
            result["detail"] = {"write_outcome": store.write_outcome(progress, stage)}
        return result


def _prepare(source_ids: list[str], actor: str, upgrade: bool, progress: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(actor, str) or not actor.strip():
        raise PrepareError("prepare requires an explicit nonempty --actor")
    tools = store.tool_status()
    if tools["status"] != "ok":
        raise store.KBError("tools_unverified", f"tool identity is {tools['status']}", tools.get("hint", ""))
    state = store.load_state()
    store.require_valid(state)
    if len(set(source_ids)) != len(source_ids):
        raise PrepareError("source id list contains duplicates")
    sources = json.loads(json.dumps(state.sources))
    lookup = {row["source_id"]: row for row in sources.get("sources", [])}
    missing = [source_id for source_id in source_ids if source_id not in lookup]
    if missing:
        raise PrepareError(f"unknown source ids: {', '.join(missing)}")
    candidates: dict[Path, bytes] = {}
    results: list[dict[str, Any]] = []
    kept: dict[str, Any] = {"already_prepared": []}
    for source_id in source_ids:
        source = lookup[source_id]
        if source.get("supersession") is not None:
            raise PrepareError(f"historical source {source_id} cannot be prepared; source lineage is not ported to v08")
        locator = source.get("locator", {})
        if locator.get("type") != "file":
            raise PrepareError(f"source is not a local file: {source_id}")
        path = validate_source_path(Path(locator["path"]))
        existing = source.get("preparation")
        if isinstance(existing, dict) and existing.get("status") in {"prepared", "partial"} and not upgrade:
            verify_one(source)
            kept["already_prepared"].append(source_id)
            if store.prepared_by_older_version(source):
                kept.setdefault("prepared_by_older_version", []).append(source_id)
                kept["hint"] = ("An older preparer wrote the text of these sources; newer ones redact and read more "
                                "accurately. Run prepare again with --upgrade to replace it.")
            continue
        version = int(existing.get("version", 0)) + 1 if isinstance(existing, dict) else 1
        if version == 1 and store.prepared_path(source):  # a catalog entry that does not name its version
            version = 2
        _rows, payload, result = make_prepared(source, path, version)
        # A new version has a name of its own: what core.json names stays in place until core.json names the new one.
        destination = (PREPARED_ROOT / f"{source_id}{f'.v{version}' if version > 1 else ''}.jsonl").resolve()
        if not store.within(destination, KB_ROOT):
            raise PrepareError(f"prepared destination escapes KnowledgeBase: {destination}")
        payload_sha = store.sha256_bytes(payload)
        # Without a catalog entry the file is only a leftover of an interrupted preparation, and may be replaced.
        if existing and destination.exists() and not upgrade and store.sha256_file(destination) != payload_sha:
            raise PrepareError(f"prepared destination already exists with different content: {destination.name}; "
                               "run again with --upgrade to replace it")
        candidates[destination] = payload
        coverage = result["coverage"]
        status = "partial" if any(phrase in json.dumps(coverage, ensure_ascii=False).casefold()
                                  for phrase in ("not rendered", "not performed", "imperfect", "not retained",
                                                 "not read")) else "prepared"
        source["preparation"] = {
            "status": status, "level": effective_preparation_level(source, path, status),
            "path": destination.relative_to(KB_ROOT).as_posix(), "version": version,
            "preparer_version": PREPARER_VERSION, "source_sha256": result["source_sha256"],
            "prepared_sha256": payload_sha, "prepared_at": utc_now(), "coverage": coverage,
        }
        results.append({**result, "prepared_sha256": payload_sha, "status": status})
    if not results:
        return {"ok": True, "outcome": "not_written", "status": "NO-OP", "revision": state.revision, **kept}
    at = store.utc_now()
    revision = state.revision + 1
    journal = [*state.journal, {"type": "write", "rev": revision, "at": at, "by": actor,
                                "note": f"prepared {', '.join(row['source_id'] for row in results)}",
                                "ops": [{"op": "prepare", "id": row["source_id"]} for row in results]}]
    core = {**state.core, "revision": revision,
            "last_write": {"rev": revision, "at": at, "by": actor, "note": f"prepared {len(results)} source(s)"}}
    PREPARED_ROOT.mkdir(exist_ok=True)
    store.commit(state, core, state.records, journal, sources, progress, dict(sorted(candidates.items())))
    left = []
    for name in store.unused_evidence(store.load_state()):  # They hold the text of an earlier, weaker preparation.
        if store.PREPARED_RE.fullmatch(Path(name).name)[1] in source_ids:
            try:
                (KB_ROOT / name).unlink(missing_ok=True)
            except OSError:
                left.append(name)
    if left:
        kept.update(not_removed=left, hint=" ".join(filter(None, [kept.get("hint"), "Another program holds the files in "
                    "not_removed open. They still have the text of the earlier preparation; delete them later."])))
    return {"ok": True, "outcome": "committed", "revision": revision, "prepared": results, **kept}


def verify_one(source: dict[str, Any]) -> dict[str, Any]:
    """Re-hash one file source and its prepared representation and check the binding between them."""
    source_id = source["source_id"]
    path = validate_source_path(Path(source.get("locator", {}).get("path", "")))
    actual_source_sha = store.sha256_file(path)
    expected_source_sha = str(source.get("sha256", "")).upper()
    check = store.prepared_check(source)
    ok = actual_source_sha == expected_source_sha and check["status"] == "ok"
    result = {"source_id": source_id, "ok": ok, "source_sha256": actual_source_sha, "prepared": check}
    if not ok:
        raise PrepareError(f"prepared/source hash chain is stale or inconsistent: {source_id}")
    return result


def command_verify(args: argparse.Namespace) -> dict[str, Any]:
    state = store.load_state()
    store.require_valid(state)
    lookup = {row["source_id"]: row for row in state.sources.get("sources", [])}
    if args.source_id not in lookup:
        raise PrepareError(f"unknown source id: {args.source_id}")
    return {"ok": True, "verification": verify_one(lookup[args.source_id])}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare read-only experiment evidence for the KnowledgeBase")
    subparsers = parser.add_subparsers(dest="command", required=True)
    inspect = subparsers.add_parser("inspect", help="read-only format and identity inspection")
    inspect.add_argument("path")
    prepare_parser = subparsers.add_parser("prepare", help="prepare registered source ids as one revision")
    prepare_parser.add_argument("source_ids", nargs="+")
    prepare_parser.add_argument("--actor", required=True, help="explicit attribution for this authorized preparation")
    prepare_parser.add_argument("--upgrade", action="store_true", help="replace a prior preparation with a new version")
    verify = subparsers.add_parser("verify", help="rehash one source and its prepared representation")
    verify.add_argument("source_id")
    for sub in (inspect, prepare_parser, verify):
        sub.add_argument("--compact", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "inspect":
            result = command_inspect(args)
        elif args.command == "prepare":
            result = prepare(args.source_ids, args.actor, args.upgrade)
        else:
            result = command_verify(args)
    except Exception as exc:
        result = {"ok": False, "error": failure(exc)}
    emit(result, compact=args.compact)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
