"""PDF invisible text layer (T-028, FR-16, ADR-22).

:func:`add_invisible_text_layer` appends a searchable/copyable ``3 Tr``
(invisible) text layer onto an existing Pillow-written PDF without touching
a single byte of the original image XObjects:

1. ReportLab (already on the dependency whitelist) renders the text layer
   into an in-memory ``BytesIO`` with ``pageCompression=0`` (uncompressed
   content stream, so QA can assert ``3 Tr`` and coordinates directly).
   Chinese/mixed text uses ``UnicodeCIDFont('STSong-Light')``
   (``/UniGB-UCS2-H``); Latin text uses ``Helvetica``.
2. Pixel coordinates are scaled proportionally (``page_pt / image_px``) and
   flipped from the image's top-left origin to the PDF's bottom-left origin
   (``y_pt = H_pt - y_px * scale_y``).
3. A pure-stdlib parser indexes the indirect objects of the Pillow PDF,
   clones the overlay's font objects under fresh object numbers, and writes
   a classic incremental update: new content stream + fonts + updated page
   (``/Contents [orig new]``, merged ``/Font`` resources) + updated page
   tree + new xref/trailer with ``/Prev``.  No new PDF dependency is needed.

Empty ``boxes`` still writes a valid empty text layer (``ocr-empty``,
AC-31).
"""

from __future__ import annotations

import io
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from imgconv.core.errors import EncodeError, FileSystemError, ParamError
from imgconv.core.ocrops import TextBox

__all__ = ["add_invisible_text_layer"]

_CJK_FONT = "STSong-Light"
_LATIN_FONT = "Helvetica"
_WHITESPACE = b"\x00\x09\x0a\x0c\x0d\x20"
_DELIMITERS = b"()<>[]{}/%"
_OBJ_HEADER = re.compile(rb"(?m)^[ \t]*(\d+)[ \t]+(\d+)[ \t]+obj\b")
_STARTXREF_EOF = re.compile(rb"startxref\s+(\d+)\s*%%EOF")
_XREF_ENTRY = re.compile(rb"\s*\d{10}\s+\d{5}\s+[nf]")
_HEX_ESCAPE = re.compile(rb"#([0-9A-Fa-f]{2})")


class _Name(str):
    """PDF name object (``/Type`` -> ``_Name("Type")``)."""


@dataclass(frozen=True)
class _Ref:
    """Indirect reference ``<num> <gen> R``."""

    num: int
    gen: int


class _PdfSyntaxError(ValueError):
    """Malformed PDF structure encountered during incremental parsing."""


class _Parser:
    """Minimal PDF object-syntax reader for Pillow / ReportLab dictionaries."""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos

    def skip_ws(self) -> None:
        data = self.data
        n = len(data)
        while self.pos < n:
            byte = data[self.pos]
            if byte in _WHITESPACE:
                self.pos += 1
            elif byte == 0x25:  # '%' comment through end of line
                end = data.find(b"\n", self.pos)
                self.pos = n if end == -1 else end + 1
            else:
                break

    def _read_regular(self) -> bytes:
        start = self.pos
        data = self.data
        n = len(data)
        while self.pos < n and data[self.pos] not in _WHITESPACE + _DELIMITERS:
            self.pos += 1
        if self.pos == start:
            raise _PdfSyntaxError(f"expected token at byte {start}")
        return data[start : self.pos]

    def parse(self) -> Any:
        self.skip_ws()
        data = self.data
        if self.pos >= len(data):
            raise _PdfSyntaxError("unexpected end of PDF data")
        if data.startswith(b"<<", self.pos):
            return self._parse_dict()
        if data[self.pos] == 0x5B:  # '['
            return self._parse_array()
        if data[self.pos] == 0x28:  # '('
            return self._parse_literal_string()
        if data[self.pos] == 0x3C:  # '<' hex string (dict handled above)
            return self._parse_hex_string()
        if data[self.pos] == 0x2F:  # '/'
            return self._parse_name()
        return self._parse_number_or_keyword()

    def _parse_dict(self) -> dict[_Name, Any]:
        self.pos += 2
        result: dict[_Name, Any] = {}
        while True:
            self.skip_ws()
            if self.data.startswith(b">>", self.pos):
                self.pos += 2
                return result
            key = self.parse()
            if not isinstance(key, _Name):
                raise _PdfSyntaxError("dictionary key must be a PDF name")
            result[key] = self.parse()

    def _parse_array(self) -> list[Any]:
        self.pos += 1
        result: list[Any] = []
        while True:
            self.skip_ws()
            if self.pos >= len(self.data):
                raise _PdfSyntaxError("unterminated array")
            if self.data[self.pos] == 0x5D:  # ']'
                self.pos += 1
                return result
            result.append(self.parse())

    def _parse_literal_string(self) -> bytes:
        self.pos += 1
        depth = 1
        out = bytearray()
        data = self.data
        n = len(data)
        escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
        while self.pos < n:
            byte = data[self.pos]
            self.pos += 1
            if byte == 0x5C:  # '\'
                if self.pos >= n:
                    break
                esc = data[self.pos]
                self.pos += 1
                if esc in escapes:
                    out.append(escapes[esc])
                elif esc in b"()\\":
                    out.append(esc)
                elif 0x30 <= esc <= 0x37:  # up to 3 octal digits
                    digits = bytearray([esc])
                    for _ in range(2):
                        if self.pos < n and 0x30 <= data[self.pos] <= 0x37:
                            digits.append(data[self.pos])
                            self.pos += 1
                        else:
                            break
                    out.append(int(digits, 8) & 0xFF)
                elif esc in (10, 13):  # line continuation
                    if esc == 13 and self.pos < n and data[self.pos] == 10:
                        self.pos += 1
                else:
                    out.append(esc)
            elif byte == 0x28:  # '('
                depth += 1
                out.append(byte)
            elif byte == 0x29:  # ')'
                depth -= 1
                if depth == 0:
                    return bytes(out)
                out.append(byte)
            else:
                out.append(byte)
        raise _PdfSyntaxError("unterminated literal string")

    def _parse_hex_string(self) -> bytes:
        end = self.data.find(b">", self.pos + 1)
        if end == -1:
            raise _PdfSyntaxError("unterminated hex string")
        digits = re.sub(rb"\s+", b"", self.data[self.pos + 1 : end])
        self.pos = end + 1
        if len(digits) % 2:
            digits += b"0"
        try:
            return bytes.fromhex(digits.decode("ascii"))
        except ValueError as exc:
            raise _PdfSyntaxError("invalid hex string") from exc

    def _parse_name(self) -> _Name:
        self.pos += 1
        raw = self._read_regular()
        raw = _HEX_ESCAPE.sub(lambda m: bytes([int(m.group(1), 16)]), raw)
        return _Name(raw.decode("latin1"))

    def _parse_number_or_keyword(self) -> Any:
        token = self._read_regular()
        if re.fullmatch(rb"[+-]?\d+", token):
            after_first = self.pos
            self.skip_ws()
            if self.pos < len(self.data) and self.data[self.pos] not in _DELIMITERS:
                second = self._read_regular()
                if re.fullmatch(rb"\d+", second):
                    self.skip_ws()
                    if self.pos < len(self.data) and self.data[self.pos] == ord("R"):
                        self.pos += 1
                        return _Ref(int(token), int(second))
                    self.pos = after_first
                    return int(token)
            self.pos = after_first
            return int(token)
        if token in (b"true", b"false"):
            return token == b"true"
        if token == b"null":
            return None
        try:
            return float(token)
        except ValueError as exc:
            raise _PdfSyntaxError(f"unexpected keyword {token!r}") from exc


def _parse_indirect(
    data: bytes, offset: int, objects: dict[_Ref, tuple[Any, bytes | None]]
) -> tuple[_Ref, Any, bytes | None, int]:
    """Parse ``N G obj ... endobj`` at *offset* without scanning inside streams."""
    header = _OBJ_HEADER.match(data, offset)
    if header is None:
        raise _PdfSyntaxError("missing obj header")
    ref = _Ref(int(header.group(1)), int(header.group(2)))
    parser = _Parser(data, header.end())
    value = parser.parse()
    parser.skip_ws()
    stream: bytes | None = None
    if data.startswith(b"stream", parser.pos):
        stream_start = parser.pos + 6
        if data.startswith(b"\r\n", stream_start):
            stream_start += 2
        elif data.startswith((b"\n", b"\r"), stream_start):
            stream_start += 1
        else:
            raise _PdfSyntaxError("missing EOL after stream keyword")
        length = _resolve(value.get(_Name("Length")), objects) if isinstance(value, dict) else None
        if isinstance(length, int) and length >= 0:
            stream_end = stream_start + length
            check = _Parser(data, stream_end)
            check.skip_ws()
            if not data.startswith(b"endstream", check.pos):
                raise _PdfSyntaxError("/Length mismatch before endstream")
            stream = data[stream_start:stream_end]
            parser.pos = check.pos + 9
        else:
            match = re.compile(rb"\r?\nendstream\b").search(data, stream_start)
            if match is None:
                raise _PdfSyntaxError("missing endstream")
            stream = data[stream_start : match.start()]
            parser.pos = match.end()
        parser.skip_ws()
    if not data.startswith(b"endobj", parser.pos):
        raise _PdfSyntaxError("missing endobj")
    return ref, value, stream, parser.pos + 6


def _collect_objects(data: bytes) -> dict[_Ref, tuple[Any, bytes | None]]:
    """Index every indirect object; later incremental definitions win."""
    objects: dict[_Ref, tuple[Any, bytes | None]] = {}
    positions: dict[_Ref, int] = {}
    for match in _OBJ_HEADER.finditer(data):
        try:
            ref, value, stream, _end = _parse_indirect(data, match.start(), objects)
        except _PdfSyntaxError:
            continue  # byte pattern inside a binary image stream
        if ref not in positions or match.start() > positions[ref]:
            objects[ref] = (value, stream)
            positions[ref] = match.start()
    return objects


def _resolve(value: Any, objects: dict[_Ref, tuple[Any, bytes | None]]) -> Any:
    seen: set[_Ref] = set()
    while isinstance(value, _Ref):
        if value in seen or value not in objects:
            raise _PdfSyntaxError(f"unresolved reference {value}")
        seen.add(value)
        value = objects[value][0]
    return value


def _last_trailer(data: bytes) -> tuple[int, dict[_Name, Any]]:
    matches = list(_STARTXREF_EOF.finditer(data))
    if not matches:
        raise _PdfSyntaxError("missing startxref/%%EOF")
    xref_offset = int(matches[-1].group(1))
    if not data.startswith(b"xref", xref_offset):
        raise _PdfSyntaxError("unsupported xref stream")
    parser = _Parser(data, xref_offset + 4)
    while True:
        parser.skip_ws()
        if data.startswith(b"trailer", parser.pos):
            parser.pos += 7
            trailer = parser.parse()
            if not isinstance(trailer, dict):
                raise _PdfSyntaxError("trailer must be a dictionary")
            return xref_offset, trailer
        first = parser.parse()
        count = parser.parse()
        if not isinstance(first, int) or not isinstance(count, int) or count < 0:
            raise _PdfSyntaxError("invalid xref subsection header")
        for _ in range(count):
            entry = _XREF_ENTRY.match(data, parser.pos)
            if entry is None:
                raise _PdfSyntaxError("invalid xref entry")
            parser.pos = entry.end()


def _walk_pages(
    ref: _Ref,
    objects: dict[_Ref, tuple[Any, bytes | None]],
    parent: _Ref | None = None,
) -> list[tuple[_Ref, dict[_Name, Any], _Ref | None]]:
    """Collect ``(page_ref, page_dict, parent_pages_ref)`` in document order."""
    pages: list[tuple[_Ref, dict[_Name, Any], _Ref | None]] = []
    node = _resolve(ref, objects)
    if not isinstance(node, dict):
        raise _PdfSyntaxError("page tree node must be a dictionary")
    if node.get(_Name("Type")) == "Pages" or _Name("Kids") in node:
        kids = _resolve(node.get(_Name("Kids")), objects)
        if not isinstance(kids, list):
            raise _PdfSyntaxError("/Kids must be an array")
        for kid in kids:
            if not isinstance(kid, _Ref):
                raise _PdfSyntaxError("/Kids entries must be indirect references")
            pages.extend(_walk_pages(kid, objects, parent=ref))
    else:
        pages.append((ref, node, parent))
    return pages


def _serialize(value: Any) -> bytes:
    if isinstance(value, _Name):
        return b"/" + str(value).encode("latin1")
    if isinstance(value, _Ref):
        return f"{value.num} {value.gen} R".encode("ascii")
    if isinstance(value, dict):
        body = b"\n".join(_serialize(k) + b" " + _serialize(v) for k, v in value.items())
        return b"<<\n" + body + b"\n>>"
    if isinstance(value, list):
        return b"[ " + b" ".join(_serialize(item) for item in value) + b" ]"
    if isinstance(value, bytes):
        escaped = bytearray(b"(")
        for byte in value:
            if byte in (0x28, 0x29, 0x5C):
                escaped += b"\\" + bytes([byte])
            elif 32 <= byte <= 126:
                escaped.append(byte)
            else:
                escaped += f"\\{byte:03o}".encode("ascii")
        return bytes(escaped) + b")"
    if isinstance(value, bool):
        return b"true" if value else b"false"
    if value is None:
        return b"null"
    if isinstance(value, int):
        return str(value).encode("ascii")
    if isinstance(value, float):
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return (text if text not in ("", "-0") else "0").encode("ascii")
    raise TypeError(f"cannot serialise PDF value {value!r}")


def _font_for_text(text: str) -> str:
    """CJK/mixed text needs STSong-Light (UniGB-UCS2-H); Latin uses Helvetica."""
    return _CJK_FONT if any(ord(char) > 0xFF for char in text) else _LATIN_FONT


def _build_overlay(
    page_size_pt: tuple[float, float],
    boxes: list[TextBox],
    image_size_px: tuple[int, int],
) -> bytes:
    """Render the uncompressed ReportLab overlay PDF in memory."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    width_pt, height_pt = (float(page_size_pt[0]), float(page_size_pt[1]))
    width_px, height_px = image_size_px
    if width_pt <= 0 or height_pt <= 0 or width_px <= 0 or height_px <= 0:
        raise ParamError(reason="PDF 页尺寸与图像像素尺寸必须为正数")
    if _CJK_FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(_CJK_FONT))

    scale_x = width_pt / width_px
    scale_y = height_pt / height_px
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width_pt, height_pt), pageCompression=0)
    for box in boxes:
        if not box.text or len(box.points) != 4:
            continue
        (tl_x, tl_y), (tr_x, tr_y), _, (bl_x, bl_y) = box.points
        ux = (tr_x - tl_x) * scale_x
        uy = -(tr_y - tl_y) * scale_y
        vx = (bl_x - tl_x) * scale_x
        vy = -(bl_y - tl_y) * scale_y
        len_u = math.hypot(ux, uy)
        len_v = math.hypot(vx, vy)
        if len_u <= 0 or len_v <= 0:
            continue
        font_size = max(1.0, len_v)
        # Image top-left origin -> PDF bottom-left origin (y flipped); the
        # baseline sits at the box's bottom-left corner, oriented along the
        # detected quadrilateral (identity 1 0 0 1 for horizontal text).
        origin_x = tl_x * scale_x
        origin_y = height_pt - bl_y * scale_y
        t = c.beginText()
        t.setFont(_font_for_text(box.text), font_size)
        t.setTextRenderMode(3)  # invisible text: searchable/copyable, never painted
        t.setTextTransform(
            round(ux / len_u, 6),
            round(uy / len_u, 6),
            round(-vx / len_v, 6),
            round(-vy / len_v, 6),
            round(origin_x, 4),
            round(origin_y, 4),
        )
        t.textOut(box.text)
        c.drawText(t)
    c.showPage()
    c.save()
    return buf.getvalue()


def _overlay_parts(
    overlay: bytes,
    next_num: int,
    existing_fonts: dict[_Name, Any],
) -> tuple[
    list[tuple[_Ref, Any, bytes | None]],
    int,
    dict[_Name, _Ref],
    list[_Name],
    bytes,
]:
    """Clone overlay fonts under fresh object numbers and extract its stream."""
    ov_objects = _collect_objects(overlay)
    _xref, ov_trailer = _last_trailer(overlay)
    ov_catalog = _resolve(ov_trailer[_Name("Root")], ov_objects)
    ov_page = _walk_pages(ov_catalog[_Name("Pages")], ov_objects)[0][1]
    ov_res = _resolve(ov_page[_Name("Resources")], ov_objects)
    ov_fonts = _resolve(ov_res.get(_Name("Font"), {}), ov_objects)
    contents_ref = ov_page[_Name("Contents")]
    _val, contents_stream = ov_objects[contents_ref]
    if contents_stream is None:
        raise _PdfSyntaxError("overlay page has no content stream")

    ref_map: dict[_Ref, _Ref] = {}
    cloned: list[tuple[_Ref, Any, bytes | None]] = []

    def clone(value: Any) -> Any:
        if isinstance(value, _Ref):
            if value not in ref_map:
                new_ref = _Ref(next_num + len(cloned), value.gen)
                ref_map[value] = new_ref
                orig_val, orig_stream = ov_objects[value]
                cloned.append((new_ref, clone(orig_val), orig_stream))
            return ref_map[value]
        if isinstance(value, dict):
            return {k: clone(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clone(v) for v in value]
        return value

    font_refs: dict[_Name, _Ref] = {}
    used_names = set(existing_fonts)
    renames: list[tuple[bytes, bytes]] = []
    for key, font_val in ov_fonts.items():
        new_key = key
        while new_key in used_names:
            new_key = _Name(str(new_key) + "_ocr")
        used_names.add(new_key)
        font_refs[new_key] = clone(font_val)
        if new_key != key:
            old = b"/" + str(key).encode("latin1") + b" "
            new = b"/" + str(new_key).encode("latin1") + b" "
            renames.append((old, new))

    stream = contents_stream
    for old, new in renames:
        stream = stream.replace(old, new)
    if not stream.endswith(b"\n"):
        stream += b"\n"
    ov_procset = list(_resolve(ov_res.get(_Name("ProcSet"), []), ov_objects))
    return cloned, next_num + len(cloned), font_refs, ov_procset, stream


def _render_increment(
    data: bytes, new_objects: list[tuple[_Ref, Any, bytes | None]]
) -> tuple[bytes, list[int]]:
    """Serialise appended indirect objects and collect their byte offsets."""
    out = bytearray(b"\n" if not data.endswith(b"\n") else b"")
    offsets: list[int] = []
    for ref, value, stream in new_objects:
        offsets.append(len(data) + len(out))
        out += f"{ref.num} {ref.gen} obj\n".encode("ascii")
        out += _serialize(value) + b"\n"
        if stream is not None:
            out += b"stream\n" + stream + b"endstream\n"
        out += b"endobj\n"
    return bytes(out), offsets


def add_invisible_text_layer(
    pdf_path: Path,
    page_size_pt: tuple[float, float],
    boxes: list[TextBox],
    image_size_px: tuple[int, int],
    *,
    page_index: int | None = None,
) -> Path:
    """Append an invisible OCR text layer to *pdf_path* via incremental update.

    Args:
        pdf_path: Pillow-written PDF to update in place (atomically replaced).
        page_size_pt: Target page ``(width, height)`` in PDF points (72/inch).
        boxes: Recognised ``TextBox`` items in final raster pixel coordinates
            (top-left origin).  An empty list writes a valid empty text layer.
        image_size_px: Final raster ``(width, height)`` in pixels.
        page_index: 0-based page to annotate in a merged PDF (``None`` -> 0).

    Returns:
        *pdf_path* (the updated file).

    Raises:
        ParamError: Non-positive dimensions or out-of-range *page_index*.
        FileSystemError: Reading or atomically writing *pdf_path* failed.
        EncodeError: The PDF structure could not be incrementally updated.
    """
    pdf_path = Path(pdf_path)
    try:
        data = pdf_path.read_bytes()
    except OSError as exc:
        raise FileSystemError(pdf_path, f"cannot read PDF for text layer: {exc}") from exc

    try:
        objects = _collect_objects(data)
        prev_xref, trailer = _last_trailer(data)
        catalog = _resolve(trailer[_Name("Root")], objects)
        pages_root = catalog[_Name("Pages")]
        pages = _walk_pages(pages_root, objects)
        index = 0 if page_index is None else page_index
        if not 0 <= index < len(pages):
            raise ParamError(pdf_path, f"page_index {index} 超出页数范围(共 {len(pages)} 页)")
        target_ref, target_page, parent_ref = pages[index]
        if parent_ref is None:
            raise _PdfSyntaxError("page /Parent not found")
        existing_res = _resolve(target_page.get(_Name("Resources"), {}), objects)
        existing_fonts = dict(_resolve(existing_res.get(_Name("Font"), {}), objects))

        overlay = _build_overlay(page_size_pt, boxes, image_size_px)
        next_num = max([ref.num for ref in objects] + [int(trailer.get(_Name("Size"), 1)) - 1]) + 1
        cloned, content_num, font_refs, ov_procset, stream = _overlay_parts(
            overlay, next_num, existing_fonts
        )
        new_objects: list[tuple[_Ref, Any, bytes | None]] = list(cloned)
        content_ref = _Ref(content_num, 0)
        new_objects.append((content_ref, {_Name("Length"): len(stream)}, stream))
        page_ref = _Ref(content_num + 1, 0)
        pages_ref = _Ref(content_num + 2, 0)
        new_catalog_ref = _Ref(content_num + 3, 0)

        merged_fonts = {**existing_fonts, **font_refs}
        procset: list[_Name] = list(_resolve(existing_res.get(_Name("ProcSet"), []), objects))
        for item in ov_procset:
            if item not in procset:
                procset.append(item)
        merged_res = dict(existing_res)
        merged_res[_Name("Font")] = merged_fonts
        if procset:
            merged_res[_Name("ProcSet")] = procset

        new_page = dict(target_page)
        old_contents = target_page.get(_Name("Contents"))
        if old_contents is None:
            new_page[_Name("Contents")] = [content_ref]
        elif isinstance(old_contents, list):
            new_page[_Name("Contents")] = [*old_contents, content_ref]
        else:
            new_page[_Name("Contents")] = [old_contents, content_ref]
        new_page[_Name("Resources")] = merged_res
        new_page[_Name("Parent")] = pages_ref
        new_objects.append((page_ref, new_page, None))

        parent_pages = _resolve(parent_ref, objects)
        kids = list(_resolve(parent_pages[_Name("Kids")], objects))
        kids[kids.index(target_ref)] = page_ref
        new_parent = dict(parent_pages)
        new_parent[_Name("Kids")] = kids
        new_parent[_Name("Count")] = len(pages)
        new_objects.append((pages_ref, new_parent, None))

        new_catalog = dict(catalog)
        new_catalog[_Name("Pages")] = pages_ref
        new_objects.append((new_catalog_ref, new_catalog, None))

        appended, xref_entries = _render_increment(data, new_objects)
        trailer_entries: dict[_Name, Any] = {
            _Name("Root"): new_catalog_ref,
            _Name("Size"): content_num + 4,
            _Name("Prev"): prev_xref,
        }
        if _Name("Info") in trailer:
            trailer_entries[_Name("Info")] = trailer[_Name("Info")]
        xref_offset = len(data) + len(appended)
        first_num = new_objects[0][0].num
        tail = bytearray(b"xref\n")
        tail += f"{first_num} {len(xref_entries)}\n".encode("ascii")
        for offset in xref_entries:
            tail += f"{offset:010d} 00000 n \n".encode("ascii")
        tail += b"trailer\n" + _serialize(trailer_entries) + b"\nstartxref\n"
        tail += f"{xref_offset}\n%%EOF\n".encode("ascii")
        updated = data + appended + bytes(tail)
    except ParamError:
        raise
    except _PdfSyntaxError as exc:
        raise EncodeError(pdf_path, f"PDF 文字层增量更新失败: {exc}") from exc
    except Exception as exc:
        raise EncodeError(pdf_path, f"生成 PDF 文字层失败: {exc}") from exc

    tmp_path = pdf_path.with_name(pdf_path.name + ".ocr.tmp")
    try:
        tmp_path.write_bytes(updated)
        os.replace(tmp_path, pdf_path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise FileSystemError(pdf_path, f"cannot write PDF text layer: {exc}") from exc
    return pdf_path
