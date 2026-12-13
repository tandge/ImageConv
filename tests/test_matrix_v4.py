"""T-023 tests: the 28 new M4 directed combinations (AC-13, full matrix).

Completes the AC-01 matrix (tests/test_matrix.py, 36 combos) with the M4
format extensions (ARCHITECTURE.md section 8 / v1.6):

- HEIC -> all 8 targets (6 bitmaps + SVG + PDF), 8 combos;
- SVG -> all 8 targets, 8 combos (SVG -> SVG is the byte-level ``--force``
  passthrough, NFR-09: re-verified by hash equality instead of an embedded
  bitmap);
- the original six bitmap formats -> PDF and SVG, 12 combos.

Every output is re-verified per the section 8 M4 sample conventions: bitmap
targets re-open in Pillow with ``format ==`` the target; SVG output parses
as XML (ElementTree) and its embedded bitmap re-opens in Pillow; PDF output
-- Pillow's plugin is write-only -- is verified structurally: page count =
the last ``/Count`` in the file, page images = the last N embedded DCT
streams decoded back through Pillow.  All samples are generated at runtime;
no binaries are committed.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core.converter import ConvertOptions, convert_one

_SVG_NS = "http://www.w3.org/2000/svg"
_DATA_URI_PREFIX = "data:image/png;base64,"

#: The 8 M4 output targets in CLI spelling (PRD 4.2; svg/pdf joined in T-022/T-021).
TARGETS_8 = ("bmp", "png", "jpg", "webp", "tiff", "gif", "svg", "pdf")

#: The original six bitmap source formats (AC-01 vocabulary).
SOURCES_6 = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP")

#: The two M4-only output targets completing the six-format rows.
NEW_TARGETS = ("pdf", "svg")


def _pdf_page_count(data: bytes) -> int:
    """Live page-tree count: the last ``/Count`` written in the document."""
    counts = re.findall(rb"/Count\s+(\d+)", data)
    assert counts
    return int(counts[-1])


def _pdf_page_images(data: bytes, count: int) -> list[Image.Image]:
    """Decode the *count* live page images (the last embedded DCT streams)."""
    streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
    assert len(streams) >= count, "not enough embedded page images"
    return [Image.open(io.BytesIO(stream)) for stream in streams[-count:]]


def _svg_embedded_png(path: Path) -> Image.Image:
    """Parse the SVG container (ElementTree) and open its embedded PNG."""
    root = ET.parse(str(path)).getroot()
    image_el = root.find(f"{{{_SVG_NS}}}image")
    assert image_el is not None, "container has no <image> element"
    href = image_el.get("href")
    assert href is not None and href.startswith(_DATA_URI_PREFIX)
    payload = base64.b64decode(href[len(_DATA_URI_PREFIX) :])
    out = Image.open(io.BytesIO(payload))
    out.load()
    return out


def _verify_output(dst: Path, target: str, expected_size: tuple[int, int]) -> None:
    """Re-verify one converted output per its target family (AC-13)."""
    if target == "svg":
        # AC-13: legal XML (ET.parse throws on malformed output) and the
        # embedded bitmap re-opens in Pillow with the source's size.
        out = _svg_embedded_png(dst)
        assert out.format == "PNG"
        assert out.size == expected_size
    elif target == "pdf":
        data = dst.read_bytes()
        assert data.startswith(b"%PDF-")  # a real PDF document
        assert _pdf_page_count(data) == 1
        assert _pdf_page_images(data, 1)[0].size == expected_size
    else:
        with Image.open(dst) as out:
            assert out.format == {"jpg": "JPEG", "tiff": "TIFF"}.get(target, target.upper())
            assert out.size == expected_size


# --- HEIC -> 8 targets (8 combos) ---------------------------------------------------


@pytest.mark.parametrize("target", TARGETS_8)
def test_matrix_heic_to_each_of_8_targets(make_heic_image, target, tmp_path):
    # AC-13: every HEIC combo succeeds and its output re-verifies.
    src = make_heic_image(size=(16, 16), color=(200, 120, 40))
    dst = tmp_path / f"heic_to.{target}"
    record = convert_one(src, dst, target, ConvertOptions())
    assert record.status == "success", record.reason
    _verify_output(dst, target, (16, 16))


# --- SVG -> 8 targets (8 combos; SVG->SVG = byte-level passthrough) ------------------


@pytest.mark.parametrize("target", TARGETS_8)
def test_matrix_svg_to_each_of_8_targets(make_svg, target, tmp_path):
    # AC-13: every SVG combo succeeds and its output re-verifies.
    src = make_svg(size=(24, 18), color="#FF8000", name="matrix_src")
    dst = tmp_path / f"svg_to.{target}"
    record = convert_one(src, dst, target, ConvertOptions(force=target == "svg"))
    assert record.status == "success", record.reason
    if target == "svg":
        # SVG -> SVG --force: NFR-09 byte-level passthrough; the source is a
        # plain vector file, so "re-verification" is hash equality + XML.
        assert (
            hashlib.sha256(dst.read_bytes()).hexdigest()
            == hashlib.sha256(src.read_bytes()).hexdigest()
        )
        ET.parse(str(dst))  # still well-formed XML
    else:
        _verify_output(dst, target, (24, 18))


# --- the six bitmap formats -> PDF / SVG (12 combos) --------------------------------


@pytest.mark.parametrize("target", NEW_TARGETS)
@pytest.mark.parametrize("src_fmt", SOURCES_6)
def test_matrix_six_formats_to_pdf_and_svg(make_image, src_fmt, target, tmp_path):
    # AC-13: every six-format row completes into the two M4-only outputs.
    src = make_image(src_fmt, size=(16, 16))
    dst = tmp_path / f"{src_fmt.lower()}_to.{target}"
    record = convert_one(src, dst, target, ConvertOptions())
    assert record.status == "success", record.reason
    _verify_output(dst, target, (16, 16))


def test_matrix_v4_counts_28_new_combinations():
    # The parametrised surface of this file is exactly the 28 M4 combos
    # (ARCHITECTURE section 8 AC-13 mapping) -- a guard against drift.
    assert len(TARGETS_8) == 8
    assert len(SOURCES_6) == 6
    assert len(NEW_TARGETS) == 2
    assert 8 + 8 + len(SOURCES_6) * len(NEW_TARGETS) == 28
