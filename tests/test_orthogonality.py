"""T-026 tests: M5 orthogonality regression (AC-20..29, ARCHITECTURE section 8).

Two families:

1. **Full-matrix zero regression** -- all 64 directed combinations of the
   8 input formats x 8 output targets convert with plain ``ConvertOptions()``
   (no FR-15 switch, no ``--dpi``) and the output *bytes* equal
   :func:`_baseline_convert`: the pre-M5 (v1.1.0) chain rebuilt from the
   same core building blocks in the v1.1.0 order (decode -> EXIF -> colour
   normalisation -> transparency strategy -> save).  The M5 pipeline
   insertions (T-024 transparency-strategy move, T-025 DPI step) must be
   byte-invisible no-ops with their switches off -- a single stray
   copy/flatten/resample anywhere in the off-path breaks the equality.

2. **Sampled orthogonality grid** -- the six preprocessing stages and
   ``--dpi`` crossed with a cyclic sample of the 64 combinations (every
   source format and every target format appears exactly once): each
   preset converts successfully on every sampled pair, records exactly
   its own stages in the fixed ADR-19 order (enabled steps never report
   ``skipped``; disabled steps always do), and ``--dpi`` scales pixels
   independently of any scan preset (AC-20 orthogonal to AC-24..29).

All samples are generated at runtime; no binaries are committed.
"""

from __future__ import annotations

import base64
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

from imgconv.core import scanops
from imgconv.core.converter import (
    FLATTEN_TARGETS,
    ConvertOptions,
    _apply_dpi_step,
    _save_params,
    _to_single_gif_frame,
    convert_one,
    decode_image,
)
from imgconv.core.gifops import extract_first_frame, extract_frames, is_animated, save_gif
from imgconv.core.loader import detect_format
from imgconv.core.preprocess import (
    ALPHA_MODES,
    apply_exif_orientation,
    flatten_alpha,
    normalize_color_mode,
)
from imgconv.core.saver import normalize_format, save_image
from imgconv.core.scanops import apply_scan_pipeline
from imgconv.core.svgops import passthrough_svg

#: ADR-19 fixed step order, asserted everywhere steps are inspected.
STEP_ORDER = ["perspective", "orientation", "deskew", "trim", "tone", "color"]


@pytest.fixture(autouse=True)
def _stub_ocr_orientation(monkeypatch):
    """Keep orient=auto offline/deterministic: no text detected -> no-op."""

    class _NoTextEngine:
        def detect_orientation(self, _img):
            return None

    monkeypatch.setattr(scanops, "get_ocr_engine", lambda *_args, **_kwargs: _NoTextEngine())


#: The 8 source formats completing the 64-combination matrix (AC-13).
SRC_FORMATS = ("BMP", "GIF", "JPEG", "PNG", "TIFF", "WEBP", "HEIC", "SVG")

#: The 8 CLI output targets.
TARGET_FORMATS = ("bmp", "png", "jpg", "webp", "tiff", "gif", "svg", "pdf")

_SVG_NS = "http://www.w3.org/2000/svg"
_DATA_URI_PREFIX = "data:image/png;base64,"


def _source(src_fmt: str, make_image, make_heic_image, make_svg) -> tuple[Path, tuple[int, int]]:
    """One runtime-generated sample for *src_fmt* + its pixel size."""
    if src_fmt == "HEIC":
        path = make_heic_image(size=(24, 20), color=(9, 130, 200))
    elif src_fmt == "SVG":
        # SVG is text markup -- Pillow cannot open it; the intrinsic size
        # is the declared width/height of the factory call.
        return make_svg(size=(24, 18), color="#FF8000", name="ortho_src"), (24, 18)
    else:
        path = make_image(src_fmt, size=(24, 20))
    with Image.open(path) as probe:
        size = probe.size
    return path, size


def _output_pixels(dst: Path, target: str) -> tuple[int, int]:
    """Pixel size of one converted output, per target family (AC-13 style)."""
    if target == "svg":
        root = ET.parse(str(dst)).getroot()
        image_el = root.find(f"{{{_SVG_NS}}}image")
        assert image_el is not None
        href = image_el.get("href")
        assert href is not None and href.startswith(_DATA_URI_PREFIX)
        with Image.open(io.BytesIO(base64.b64decode(href[len(_DATA_URI_PREFIX) :]))) as out:
            return out.size
    if target == "pdf":
        data = dst.read_bytes()
        assert data.startswith(b"%PDF-")
        streams = re.findall(rb"\xff\xd8.*?\xff\xd9", data, re.DOTALL)
        assert streams
        with Image.open(io.BytesIO(streams[-1])) as out:
            return out.size
    with Image.open(dst) as out:
        assert out.format == {"jpg": "JPEG", "tiff": "TIFF"}.get(target, target.upper())
        return out.size


#: Pillow's PDF driver stamps ``/CreationDate`` + ``/ModDate`` from
#: ``time.gmtime()`` (second granularity).  Two saves inside one test can
#: straddle a second boundary, so the PDF oracle comparison strips the
#: writer's own wall-clock fields and stays byte-strict everywhere else.
_PDF_DATE_ENTRIES = re.compile(rb"/(?:CreationDate|ModDate)\s*\(D:[^)]*\)\s*")


def _strip_pdf_dates(data: bytes) -> bytes:
    """Remove the PDF writer's own wall-clock fields (nothing else)."""
    return _PDF_DATE_ENTRIES.sub(b"", data)


def _zero_regression_bytes(path: Path, target: str) -> bytes:
    """Output bytes for the oracle comparison, minus writer wall-clock noise."""
    data = path.read_bytes()
    return _strip_pdf_dates(data) if target == "pdf" else data


# --- the zero-regression oracle: the v1.1.0 chain, rebuilt -----------------------


def _baseline_convert(src: Path, dst: Path, fmt: str) -> None:
    """Convert *src* exactly the way v1.1.0 (pre-M5) did -- the oracle.

    Same building blocks the v1.1.0 ``convert_one`` called, in the v1.1.0
    order: decode (Pillow, SVG sniff fallback) -> EXIF orientation -> colour
    normalisation -> transparency strategy (GIF binarisation / flatten for
    JPEG/BMP/PDF) -> save.  No scan pipeline, no DPI step -- exactly what
    ``convert_one`` does today with every M5 switch off, which is why the
    byte equality below is a *regression* assertion, not a tautology: any
    pixel-visible side effect T-024/T-025 left in the off-path shows up as
    a byte difference.
    """
    opts = ConvertOptions()
    target = normalize_format(fmt)
    if target == "SVG" and detect_format(src) == "SVG":
        passthrough_svg(src, dst)
        return
    img = decode_image(src, opts)
    if target == "GIF" and (img.format or "").upper() == "GIF":
        save_gif(extract_frames(img), dst, save_all=True)
        return
    if is_animated(img):
        img = extract_first_frame(img)
    img = apply_exif_orientation(img)
    img = normalize_color_mode(img)
    if target == "GIF":
        img = _to_single_gif_frame(img)
    elif target in FLATTEN_TARGETS and img.mode in ALPHA_MODES:
        img = flatten_alpha(img, opts.bg)
    save_image(img, dst, fmt, _save_params(target, opts))


# --- unit level: the M5 steps are identity no-ops with switches off --------------


def test_scan_pipeline_disabled_returns_same_object():
    img = Image.new("RGB", (40, 30), (10, 20, 30))
    out, steps = apply_scan_pipeline(img, ConvertOptions())
    assert out is img  # zero overhead: not even a copy
    assert steps == []


def test_dpi_step_without_dpi_returns_same_object():
    img = Image.new("RGBA", (40, 30))
    assert _apply_dpi_step(img, ConvertOptions(), None) is img
    assert _apply_dpi_step(img, ConvertOptions(), 300) is img  # opts.dpi gates


# --- family 1: full 64-combination zero regression (hard assertion) --------------


@pytest.mark.parametrize("target", TARGET_FORMATS)
@pytest.mark.parametrize("src_fmt", SRC_FORMATS)
def test_full_matrix_zero_regression_bytes(
    src_fmt, target, make_image, make_heic_image, make_svg, tmp_path
):
    # T-026: with no preprocessing switch and no --dpi, every one of the 64
    # directed combinations produces byte-identical output to the pre-M5
    # (v1.1.0) chain -- the M5 insertions are provably invisible.
    src, _ = _source(src_fmt, make_image, make_heic_image, make_svg)
    force = normalize_format(src_fmt) == normalize_format(target)
    record = convert_one(src, tmp_path / "m" / f"out.{target}", target, ConvertOptions(force=force))
    assert record.status == "success", record.reason
    assert record.steps is None  # no FR-15 switch -> no step records
    assert record.src_dpi_default is None  # no --dpi -> no fallback marker
    baseline_dst = tmp_path / "b" / f"out.{target}"
    _baseline_convert(src, baseline_dst, target)
    assert _zero_regression_bytes(tmp_path / "m" / f"out.{target}", target) == (
        _zero_regression_bytes(baseline_dst, target)
    )


def test_pdf_date_normalization_neutralizes_writer_clock():
    # The one flake source in the byte oracle (observed on CI): Pillow
    # writes /CreationDate + /ModDate from time.gmtime(), so two saves
    # straddling a second boundary differ ONLY there.  Stripping those
    # entries makes the pair equal while leaving every other byte intact.
    first = (
        b"%PDF-1.4\n/CreationDate (D:20261214070516+00'00')\n"
        b"/ModDate (D:20261214070516+00'00')\n/Count 1\n%%EOF"
    )
    second = (
        b"%PDF-1.4\n/CreationDate (D:20261214070517+00'00')\n"
        b"/ModDate (D:20261214070517+00'00')\n/Count 1\n%%EOF"
    )
    assert first != second  # wall-clock seconds apart
    assert _strip_pdf_dates(first) == _strip_pdf_dates(second)
    assert _strip_pdf_dates(b"/Count 2\n%%EOF") == b"/Count 2\n%%EOF"  # untouched


# --- family 2: sampled orthogonality grid ------------------------------------------
#: (preset name, ConvertOptions overrides, enabled stage set).  "dpi" carries
#: no scan switch (steps stay None); "six+dpi" composes everything at once.
STAGE_PRESETS: tuple[tuple[str, dict, frozenset[str]], ...] = (
    ("perspective", {"perspective": True}, frozenset({"perspective"})),
    ("orientation", {"orient": "auto"}, frozenset({"orientation"})),
    ("deskew", {"deskew": True}, frozenset({"deskew"})),
    ("trim", {"trim": True}, frozenset({"trim"})),
    ("tone", {"brightness": "auto", "contrast": "auto"}, frozenset({"tone"})),
    ("color", {"grayscale": True}, frozenset({"color"})),
    ("dpi", {"dpi": 150, "src_dpi": 300}, frozenset()),
    (
        "all-six",
        {
            "perspective": True,
            "orient": "auto",
            "deskew": True,
            "trim": True,
            "brightness": "auto",
            "contrast": "auto",
            "grayscale": True,
        },
        frozenset(STEP_ORDER),
    ),
    (
        "six+dpi",
        {
            "perspective": True,
            "orient": "auto",
            "deskew": True,
            "trim": True,
            "brightness": "auto",
            "contrast": "auto",
            "grayscale": True,
            "dpi": 150,
            "src_dpi": 300,
        },
        frozenset(STEP_ORDER),
    ),
)

#: Cyclic sample of the 64 combinations: every source format and every
#: target format appears exactly once (8 pairs x 9 presets = 72 cases).
SAMPLED_PAIRS: tuple[tuple[str, str], ...] = (
    ("BMP", "png"),
    ("PNG", "jpg"),
    ("JPEG", "webp"),
    ("WEBP", "tiff"),
    ("TIFF", "gif"),
    ("GIF", "svg"),
    ("SVG", "pdf"),
    ("HEIC", "bmp"),
)


@pytest.mark.parametrize(("src_fmt", "target"), SAMPLED_PAIRS)
@pytest.mark.parametrize(("preset", "overrides", "enabled"), STAGE_PRESETS)
def test_sampled_grid_each_preset_on_every_pair(
    src_fmt,
    target,
    preset,
    overrides,
    enabled,
    make_image,
    make_heic_image,
    make_svg,
    tmp_path,
):
    # T-026: every preset converts successfully on every sampled pair, the
    # record carries exactly the preset's own stages in ADR-19 order, and
    # --dpi resamples pixels independently of the scan presets.
    src, size = _source(src_fmt, make_image, make_heic_image, make_svg)
    force = normalize_format(src_fmt) == normalize_format(target)
    dst = tmp_path / "out" / f"result.{target}"
    record = convert_one(src, dst, target, ConvertOptions(force=force, **overrides))
    assert record.status == "success", record.reason
    assert record.src_dpi_default is None  # --src-dpi 300 override, never fallback
    if preset == "dpi":
        assert record.steps is None  # no scan switch -> no steps (T-024 rule)
    else:
        assert record.steps is not None
        assert [step.name for step in record.steps] == STEP_ORDER
        for step in record.steps:
            # disabled steps report "skipped"; enabled ones never do (they
            # may degrade to detect-failed/no-op, which is allowed).
            assert (step.status == "skipped") == (step.name not in enabled), (
                preset,
                step.name,
                step.status,
            )
    pixels = _output_pixels(dst, target)  # decodes + verifies the family
    assert pixels[0] >= 1 and pixels[1] >= 1
    if preset == "dpi":
        # dpi alone: the only pixel-changing operation is the resample, so
        # the size is exactly source x 150/300 (platform-independent via
        # --src-dpi 300).  Presets with geometry stages (trim crops this
        # SVG sample's transparent half) change pixels *before* the
        # resample -- their size is not purely dpi-determined.
        assert pixels == (round(size[0] / 2), round(size[1] / 2))


# --- composition: the two M5 features stack (AC-20 x AC-24..29) -------------------


def test_dpi_and_grayscale_compose(make_dpi_image, tmp_path):
    # --dpi resamples AND --grayscale desaturates, neither cancels the other.
    src = make_dpi_image("PNG", size=(300, 200), dpi=(300.0, 300.0))
    record = convert_one(src, tmp_path / "out.png", "png", ConvertOptions(grayscale=True, dpi=150))
    assert record.status == "success"
    assert [step.name for step in record.steps] == STEP_ORDER
    with Image.open(tmp_path / "out.png") as out:
        assert out.size == (150, 100)
        assert out.mode == "L"  # 8-bit grayscale (AC-28)


def test_dpi_and_bw_compose(make_dpi_image, tmp_path):
    src = make_dpi_image("PNG", size=(300, 200), dpi=(300.0, 300.0))
    record = convert_one(src, tmp_path / "out.png", "png", ConvertOptions(bw=True, dpi=150))
    assert record.status == "success"
    with Image.open(tmp_path / "out.png") as out:
        assert out.size == (150, 100)
        assert out.mode == "1"  # 1-bit black & white (AC-28, --bw precedence)


def test_step_order_identical_across_target_families(make_skewed_scan_page, tmp_path):
    # ADR-19 order is a property of the pipeline, not of the target format:
    # bitmap / GIF / SVG / PDF targets all report the same six names.
    src = make_skewed_scan_page(degrees=4.0)
    opts = ConvertOptions(deskew=True, trim=True)
    for target in ("png", "gif", "svg", "pdf"):
        dst = tmp_path / target / f"page.{target}"
        record = convert_one(src, dst, target, opts)
        assert record.status == "success", (target, record.reason)
        assert [step.name for step in record.steps] == STEP_ORDER
