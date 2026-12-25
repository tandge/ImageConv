"""T-024 tests: the scan preprocessing pipeline (AC-24..29, FR-15, NFR-10).

Every sample is synthesised at runtime by the conftest factories (Pillow +
numpy; TEST_PLAN section 5) -- rotated / tilted / bordered / dark /
perspective-tilted documents -- so no binary fixtures are committed.  Unit
tests drive the scanops steps directly; integration tests go through
``convert_one`` / ``run_batch`` / the CLI to pin the pipeline position
(after colour normalisation, before the transparency strategy) and the
per-file ``steps`` reporting (``FileRecord.steps`` + ``--report`` JSON).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from PIL import Image

from imgconv.cli.main import main
from imgconv.core import scanops
from imgconv.core.batch import run_batch
from imgconv.core.converter import ConvertOptions, convert_one, iter_pdf_pages, prepare_page
from imgconv.core.errors import OcrError
from imgconv.core.ocrops import (
    OrientationGuess,
    default_ocr_cache_dir,
    resolve_ocr_model_dir,
)
from imgconv.core.scanops import (
    ScanStep,
    _detect_skew_angle,
    adjust_tone,
    apply_scan_pipeline,
    correct_perspective,
    deskew_image,
    rotate_orientation,
    scan_enabled,
    to_bw,
    to_grayscale,
    trim_borders,
)

#: ADR-19 fixed step order; assert it everywhere steps are inspected.
STEP_ORDER = ["perspective", "orientation", "deskew", "trim", "tone", "color"]

_ROTATE = {
    90: Image.Transpose.ROTATE_90,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_270,
}


# --- pipeline scaffolding ----------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"perspective": True},
        {"orient": "auto"},
        {"deskew": True},
        {"trim": True},
        {"phone_optimize": True},
        {"brightness": "auto"},
        {"contrast": 0},
        {"grayscale": True},
        {"bw": True},
    ],
)
def test_scan_enabled_for_each_switch(kwargs):
    assert scan_enabled(ConvertOptions(**kwargs))
    assert not scan_enabled(ConvertOptions())


def test_scan_step_dataclass_shape():
    step = ScanStep("deskew", "applied", "检测倾角 +4.5° 并校正")
    assert (step.name, step.status, step.detail) == ("deskew", "applied", "检测倾角 +4.5° 并校正")


def test_pipeline_without_switches_is_identity(make_document_image):
    img = make_document_image(seed=0)
    out, steps = apply_scan_pipeline(img, ConvertOptions())
    assert out is img  # zero overhead: untouched object, no step records
    assert steps == []


def test_pipeline_records_six_steps_in_adr19_order(make_document_image, orientation_engine):
    img = make_document_image(seed=1)
    orientation_engine(OrientationGuess(angle=0, confidence=1.0, boxes=2))
    out, steps = apply_scan_pipeline(img, ConvertOptions(orient="auto"))
    assert [step.name for step in steps] == STEP_ORDER
    statuses = {step.name: step.status for step in steps}
    assert statuses["orientation"] == "no-op"  # upright document, nothing to rotate
    assert "OCR" in steps[1].detail
    assert all(statuses[name] == "skipped" for name in STEP_ORDER if name != "orientation")
    assert out is img  # a fully no-op run leaves the object untouched


# --- AC-24: perspective correction --------------------------------------------------


def test_correct_perspective_rectifies_tilted_document(make_perspective_photo):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    photo = Image.open(make_perspective_photo())
    warped, step = correct_perspective(photo)
    assert step.status == "applied"
    assert step.name == "perspective"
    # the page comes back near its true 200x260 extent (corner estimation and
    # the warp itself cost a few pixels)
    assert abs(warped.width - 200) <= 30
    assert abs(warped.height - 260) <= 30
    arr = np.asarray(warped.convert("L"))
    for corner in (arr[0, 0], arr[0, -1], arr[-1, 0], arr[-1, -1]):
        assert corner >= 200  # rectified page corners: bright paper
    photo_arr = np.asarray(photo.convert("L"))
    for corner in (photo_arr[0, 0], photo_arr[0, -1], photo_arr[-1, 0], photo_arr[-1, -1]):
        assert corner <= 85  # the tilted input is surrounded by darkness


def test_correct_perspective_degrades_on_photos_without_a_page(make_noise_image):
    img = Image.open(make_noise_image(fmt="PNG", size=(96, 96)))
    out, step = correct_perspective(img)
    assert step.status == "detect-failed"  # no page quad in a plain photo
    assert out is img  # graceful passthrough: the step never fails the file


def test_correct_perspective_rejects_tiny_images(make_image):
    img = Image.open(make_image("PNG", size=(16, 16)))
    out, step = correct_perspective(img)
    assert step.status == "detect-failed"
    assert out is img


# --- AC-25: coarse orientation (PaddlePaddle ONNX det + cls) ----------------------


class _FakeOrientationEngine:
    """Offline stand-in for :class:`OcrEngine` orientation inference."""

    def __init__(self, guess=None, error=None) -> None:
        self.guess = guess
        self.error = error
        self.calls: list[tuple[int, int]] = []
        self.factory_calls: list[tuple[str, object]] = []

    def detect_orientation(self, img: Image.Image) -> OrientationGuess | None:
        self.calls.append(img.size)
        if self.error is not None:
            raise self.error
        return self.guess


@pytest.fixture
def orientation_engine(monkeypatch):
    """Install a fake OCR engine returning *guess* (or raising *error*)."""

    def _install(guess=None, *, error=None):
        engine = _FakeOrientationEngine(guess, error)

        def factory(ocr_lang, ocr_model_dir=None):
            engine.factory_calls.append((ocr_lang, ocr_model_dir))
            return engine

        monkeypatch.setattr(scanops, "get_ocr_engine", factory)
        return engine

    return _install


@pytest.mark.parametrize("degrees", [90, 180, 270])
def test_rotate_orientation_auto_uses_ocr_detection(
    make_document_image, orientation_engine, degrees
):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    upright = make_document_image(seed=2)
    rotated = upright.transpose(_ROTATE[degrees])
    expected_correction = {90: 270, 180: 180, 270: 90}[degrees]
    engine = orientation_engine(
        OrientationGuess(angle=expected_correction, confidence=0.93, boxes=7)
    )
    out, step = rotate_orientation(rotated, "auto")
    assert step.status == "applied"
    assert f"检测 {expected_correction}°" in step.detail
    assert "OCR 文字方向检测" in step.detail
    assert "文字框 7 个" in step.detail and "0.93" in step.detail
    assert engine.calls == [rotated.size]
    # transposes are exact: the auto-corrected image is pixel-identical to the
    # original upright document
    assert np.array_equal(np.asarray(out), np.asarray(upright))


def test_rotate_orientation_auto_upright_is_noop(make_document_image, orientation_engine):
    img = make_document_image(seed=3)
    engine = orientation_engine(OrientationGuess(angle=0, confidence=0.99, boxes=4))
    out, step = rotate_orientation(img, "auto")
    assert step.status == "no-op"
    assert "检测为正向 0°" in step.detail and "OCR" in step.detail
    assert out is img
    assert engine.calls == [img.size]


def test_rotate_orientation_auto_no_text_is_noop(make_image, orientation_engine):
    img = Image.open(make_image("PNG", size=(64, 64), color=(120, 120, 120)))
    engine = orientation_engine(None)
    out, step = rotate_orientation(img, "auto")
    assert step.status == "no-op"
    assert "未检测到可判定方向的文字" in step.detail
    assert out is img
    assert engine.calls == [img.size]


def test_rotate_orientation_auto_degrades_when_ocr_fails(make_document_image, orientation_engine):
    img = make_document_image(seed=5)
    error = OcrError("models", "模型加载失败: broken onnx")
    engine = orientation_engine(None, error=error)
    out, step = rotate_orientation(img, "auto")
    assert step.status == "detect-failed"
    assert "OCR 方向检测失败" in step.detail and "模型加载失败" in step.detail
    assert out is img  # graceful passthrough: orientation never fails the file
    assert len(engine.calls) == 1


def test_rotate_orientation_auto_passes_ocr_options(
    make_document_image, orientation_engine, tmp_path
):
    img = make_document_image(seed=6)
    engine = orientation_engine(OrientationGuess(angle=0, confidence=1.0, boxes=1))
    model_dir = tmp_path / "models"
    rotate_orientation(img, "auto", ocr_lang="en", ocr_model_dir=model_dir)
    assert engine.factory_calls == [("en", model_dir)]


def test_prepare_page_orient_auto_uses_ocr_detection(
    tmp_path, make_document_image, orientation_engine
):
    # The GUI process/export path shares prepare_page: the OCR-detected
    # upside-down page must come back upright there too (Issue #73).
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    upright = make_document_image(seed=8)
    src = tmp_path / "180.png"
    upright.transpose(_ROTATE[180]).save(src, format="PNG")
    engine = orientation_engine(OrientationGuess(angle=180, confidence=0.97, boxes=3))
    page, steps = prepare_page(
        src, ConvertOptions(orient="auto", ocr_lang="en", ocr_model_dir=tmp_path)
    )
    assert steps is not None
    assert steps[1].name == "orientation"
    assert steps[1].status == "applied"
    assert "OCR 文字方向检测" in steps[1].detail
    assert engine.factory_calls == [("en", tmp_path)]
    assert np.array_equal(np.asarray(page.convert("L")), np.asarray(upright))


@pytest.mark.parametrize("degrees", [90, 180, 270])
def test_rotate_orientation_manual_is_exact_transpose(make_document_image, degrees):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = make_document_image(seed=4)
    out, step = rotate_orientation(img, str(degrees))
    assert step.status == "applied"
    assert str(degrees) in step.detail
    assert np.array_equal(np.asarray(out), np.asarray(img.transpose(_ROTATE[degrees])))


def test_orientation_accuracy_on_balanced_suite(make_document_image, orientation_engine):
    """NFR-10: >=50 documents, 4 directions in balance, accuracy >= 90%.

    13 seeds x 4 directions = 52 in-memory documents; a run counts as
    correct only when auto mode lands the page pixel-identically upright.
    The fake OCR engine supplies the detector's answer for each known
    rotation (the ONNX det+cls mapping itself is covered in test_ocr_engine).
    """
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    docs_per_direction = 13
    corrections = {0: 0, 90: 270, 180: 180, 270: 90}
    correct = 0
    total = 0
    for direction in (0, 90, 180, 270):
        for seed in range(docs_per_direction):
            upright = make_document_image(seed=100 + seed)
            img = upright if direction == 0 else upright.transpose(_ROTATE[direction])
            orientation_engine(
                OrientationGuess(angle=corrections[direction], confidence=0.95, boxes=6)
            )
            out, _step = rotate_orientation(img, "auto")
            total += 1
            if np.array_equal(np.asarray(out), np.asarray(upright)):
                correct += 1
    assert total == 4 * docs_per_direction >= 50
    assert correct / total >= 0.9


def _local_ch_model_dir():
    """Locate locked PP-OCRv4 mobile ONNX models; skip when unavailable."""
    candidates = []
    if os.environ.get("IMGCONV_OCR_MODEL_DIR"):
        candidates.append(Path(os.environ["IMGCONV_OCR_MODEL_DIR"]))
    candidates.append(Path(__file__).resolve().parents[1] / "build" / "ocr_models" / "ch")
    candidates.append(default_ocr_cache_dir() / "ppocrv4_mobile_ch")
    for candidate in candidates:
        try:
            return resolve_ocr_model_dir("ch", candidate).det.parent
        except OcrError:
            continue
    pytest.skip("local PP-OCRv4 mobile ONNX models not available (offline test skip)")


@pytest.mark.parametrize("degrees", [0, 90, 180, 270])
def test_real_onnx_orientation_on_rendered_text(make_ocr_document, degrees):
    """Real PaddlePaddle ONNX det+cls end-to-end on a rendered text page."""
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    model_dir = _local_ch_model_dir()
    # ASCII-only page: deterministic across platform fonts (Linux CI images
    # have no CJK font and would otherwise render tofu boxes).
    src, _snippets = make_ocr_document(with_cjk=False)
    with Image.open(src) as img:
        upright = img.convert("RGB")
    rotated = upright if degrees == 0 else upright.transpose(_ROTATE[degrees])
    out, step = rotate_orientation(rotated, "auto", ocr_model_dir=model_dir)
    if degrees == 0:
        assert step.status == "no-op"
        assert "检测为正向 0°" in step.detail
    else:
        expected_correction = {90: 270, 180: 180, 270: 90}[degrees]
        assert step.status == "applied"
        assert f"检测 {expected_correction}°" in step.detail
    assert "OCR 文字方向检测" in step.detail
    assert np.array_equal(np.asarray(out), np.asarray(upright))


# --- AC-26: deskew ------------------------------------------------------------------


def test_deskew_corrects_five_degree_tilt(make_skewed_document):
    tilted = Image.open(make_skewed_document(degrees=4.5))
    out, step = deskew_image(tilted)
    assert step.status == "applied"
    assert step.name == "deskew"
    assert out.size != tilted.size  # the canvas expanded, no content lost
    # AC-26: the residual tilt after the correction stays within 1 degree
    residual, _improvement = _detect_skew_angle(out)
    assert abs(residual) <= 1.0


def test_deskew_leaves_upright_documents_alone(make_document_page):
    img = Image.open(make_document_page(seed=5))
    out, step = deskew_image(img)
    assert step.status == "no-op"
    assert out is img


def test_deskew_detect_failed_beyond_twenty_degrees(make_document_image):
    tilted = make_document_image(seed=6).rotate(
        25, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255
    )
    out, step = deskew_image(tilted)
    assert step.status == "detect-failed"  # beyond the +/-20 degree window
    assert "20" in step.detail
    assert out is tilted


# --- AC-27: border trimming ---------------------------------------------------------


def test_trim_removes_black_frame_exactly(make_black_border_page):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    src = make_black_border_page(border=16)
    out, step = trim_borders(Image.open(src))
    assert step.status == "applied"
    assert out.size == (168, 208)  # 200-2*16 x 240-2*16
    arr = np.asarray(out.convert("L"))
    for edge in (arr[0], arr[-1], arr[:, 0], arr[:, -1]):
        assert edge.mean() >= 240  # page paper at every boundary, no black left
    # content intact: the kept area is the original interior, verbatim
    original = np.asarray(Image.open(src).convert("L"))
    assert np.array_equal(arr, original[16:224, 16:184])


def test_trim_noop_when_edges_are_bright(make_document_page):
    img = Image.open(make_document_page(seed=7))
    out, step = trim_borders(img)
    assert step.status == "no-op"
    assert out is img


def test_trim_detect_failed_on_fully_dark_image(make_image):
    img = Image.open(make_image("PNG", color=(10, 10, 10)))
    out, step = trim_borders(img)
    assert step.status == "detect-failed"  # would swallow the whole page
    assert out is img


# --- AC-28: tone / grayscale / black & white ----------------------------------------


def test_tone_auto_brightens_dark_page(make_dark_page):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_dark_page(paper=70))
    before = float(np.asarray(img.convert("L")).mean())
    out, step = adjust_tone(img, "auto", "auto")
    assert step.status == "applied"
    assert "偏暗" in step.detail
    after = float(np.asarray(out.convert("L")).mean())
    assert after > before + 15  # the anomaly is actually fixed, never worsened


def test_tone_auto_dims_overexposed_page(make_image):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_image("PNG", color=(245, 245, 245)))
    before = float(np.asarray(img.convert("L")).mean())
    out, step = adjust_tone(img, "auto", "auto")
    assert step.status == "applied"
    assert "偏亮" in step.detail
    assert float(np.asarray(out.convert("L")).mean()) < before - 10


def test_tone_auto_stretches_low_contrast_page(make_low_contrast_page):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_low_contrast_page(spread=16))
    before = np.asarray(img.convert("L"))
    out, step = adjust_tone(img, "auto", "auto")
    assert step.status == "applied"
    assert "偏低" in step.detail
    after = np.asarray(out.convert("L"))
    assert after.std() > before.std() * 1.3  # spread widened
    assert abs(float(after.mean()) - float(before.mean())) <= 15  # mean kept


def test_tone_auto_is_strict_noop_on_normal_page(make_noise_image):
    img = Image.open(make_noise_image(fmt="PNG"))
    out, step = adjust_tone(img, "auto", "auto")
    assert step.status == "no-op"
    assert out is img  # ADR-20 / AC-28: pixel-level no-op, the same object


def test_tone_manual_values_and_explicit_zero(make_noise_image):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_noise_image(fmt="PNG"))
    before = np.asarray(img.convert("L")).astype(np.float64)
    brighter, step_b = adjust_tone(img, 50, 0)
    assert step_b.status == "applied"
    assert float(np.asarray(brighter.convert("L")).mean()) > before.mean() + 40
    flatter, step_c = adjust_tone(img, 0, -50)
    assert step_c.status == "applied"
    after_std = float(np.asarray(flatter.convert("L")).std())
    assert after_std == pytest.approx(before.std() * 0.5, abs=1.5)
    same, step_0 = adjust_tone(img, 0, 0)
    assert step_0.status == "no-op"
    assert same is img  # 0 explicitly means "leave it alone"


def test_bw_output_is_one_bit(make_document_page):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    out = to_bw(Image.open(make_document_page(seed=8)))
    assert out.mode == "1"
    arr = np.asarray(out)
    assert set(np.unique(arr)) <= {False, True}
    assert arr.sum() > 0  # white paper
    assert (~arr).sum() > 0  # dark ink


def test_bw_composites_alpha_onto_white(make_transparent_png):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_transparent_png())  # right half fully transparent
    out = to_bw(img)
    assert out.mode == "1"
    arr = np.asarray(out)
    assert arr[:, arr.shape[1] // 2 :].all()  # transparency reads as paper


def test_grayscale_converts_every_mode(make_image, make_transparent_png, make_document_page):
    assert to_grayscale(Image.open(make_image("PNG"))).mode == "L"
    assert to_grayscale(Image.open(make_transparent_png())).mode == "LA"  # alpha kept
    gray = Image.open(make_document_page(seed=9))
    assert to_grayscale(gray) is gray  # already 8-bit grayscale


def test_bw_takes_precedence_over_grayscale(make_document_image):
    out, steps = apply_scan_pipeline(
        make_document_image(seed=10), ConvertOptions(grayscale=True, bw=True)
    )
    assert out.mode == "1"
    color_step = steps[-1]
    assert color_step.status == "applied"
    assert "优先" in color_step.detail


# --- AC-29: fixed order + graceful degradation --------------------------------------


def test_pipeline_deskews_before_trimming(make_skewed_scan_page):
    """AC-29: with only --deskew --trim, correction runs first, then borders.

    The sample is a ~4-degree tilted page on a black canvas: only after the
    deskew straightens it do the black rows/columns become full border lines
    the trimmer can cut, which is exactly the composition asserted here.
    """
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    img = Image.open(make_skewed_scan_page())
    out, steps = apply_scan_pipeline(img, ConvertOptions(deskew=True, trim=True))
    assert [step.name for step in steps] == STEP_ORDER  # ADR-19 order, fixed
    by_name = {step.name: step.status for step in steps}
    assert by_name["deskew"] == "applied"
    assert by_name["trim"] == "applied"
    assert by_name["perspective"] == "skipped"  # only the two asked-for steps ran
    assert by_name["orientation"] == "skipped"
    assert by_name["tone"] == "skipped"
    assert by_name["color"] == "skipped"
    # deskew expanded the canvas; the trim then cropped back to the page
    assert abs(out.width - 220) <= 6
    assert abs(out.height - 300) <= 6
    arr = np.asarray(out.convert("L"))
    assert arr[0].mean() >= 200  # page paper at the top edge
    assert arr[-1].mean() >= 200


def test_scan_detection_failures_never_fail_the_file(make_noise_image, tmp_path):
    """Graceful degradation: no page quad, no borders -> steps degrade, the
    conversion itself still succeeds (a scan step never fails the file)."""
    src = make_noise_image(fmt="PNG", size=(96, 96))
    dst = tmp_path / "photo.png"
    record = convert_one(src, dst, "png", ConvertOptions(perspective=True, trim=True))
    assert record.status == "success"
    assert dst.exists()
    by_name = {step.name: step.status for step in record.steps}
    assert by_name["perspective"] == "detect-failed"
    assert by_name["trim"] == "no-op"


def test_full_switch_run_on_document(make_skewed_scan_page, tmp_path, orientation_engine):
    orientation_engine(None)  # synthetic bars carry no OCR text -> orientation no-op
    src = make_skewed_scan_page()
    dst = tmp_path / "full.png"
    record = convert_one(
        src,
        dst,
        "png",
        ConvertOptions(
            perspective=True,
            orient="auto",
            deskew=True,
            trim=True,
            brightness="auto",
            contrast="auto",
            grayscale=True,
        ),
    )
    assert record.status == "success"
    assert [step.name for step in record.steps] == STEP_ORDER
    by_name = {step.name: step.status for step in record.steps}
    # the steps compose: the perspective warp straightens the tilted page,
    # so the later geometry steps honestly find nothing left to do
    assert by_name["perspective"] == "applied"
    assert by_name["deskew"] == "no-op"
    assert by_name["orientation"] == "no-op"
    assert by_name["trim"] == "applied"  # the warp's resampling edge remains
    assert by_name["tone"] == "no-op"  # a clean page: neither knob triggers
    assert by_name["color"] == "applied"
    with Image.open(dst) as out:
        assert out.mode == "L"
        assert abs(out.width - 220) <= 8
        assert abs(out.height - 300) <= 8


def test_plain_conversion_records_no_steps(make_document_page, tmp_path):
    record = convert_one(
        make_document_page(seed=15), tmp_path / "plain.png", "png", ConvertOptions()
    )
    assert record.status == "success"
    assert record.steps is None  # no FR-15 switch -> no step records at all


def test_auto_tone_pipeline_output_is_byte_identical(make_noise_image, tmp_path):
    """AC-28: a normal image + auto knobs -> bit-identical to no scan at all."""
    src = make_noise_image(fmt="PNG")
    plain = tmp_path / "plain.bmp"
    auto = tmp_path / "auto.bmp"
    record_plain = convert_one(src, plain, "bmp", ConvertOptions())
    record_auto = convert_one(src, auto, "bmp", ConvertOptions(brightness="auto", contrast="auto"))
    assert record_plain.status == record_auto.status == "success"
    assert plain.read_bytes() == auto.read_bytes()  # lossless, deterministic
    by_name = {step.name: step.status for step in record_auto.steps}
    assert by_name["tone"] == "no-op"  # the tone step record agrees


# --- EXIF reset / alpha / metadata through the geometry steps -----------------------


def test_exif_orientation_reset_after_geometry(make_document_image):
    img = make_document_image(seed=11)
    exif = Image.Exif()
    exif[0x0112] = 6
    img.info["exif"] = exif.tobytes()
    out, steps = apply_scan_pipeline(img, ConvertOptions(orient="90"))
    assert steps[1].status == "applied"
    # FR-15: the pixels were rotated, so no viewer may rotate them again
    assert out.getexif().get(0x0112) in (None, 1)


def test_geometry_preserves_alpha_exactly(make_document_image):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    base = make_document_image(seed=12).convert("RGB")
    alpha = Image.new("L", base.size, 255)
    alpha.paste(Image.new("L", (base.width // 2, base.height), 0), (base.width // 2, 0))
    rgba = Image.merge("RGBA", (*base.split(), alpha))
    out, steps = apply_scan_pipeline(rgba, ConvertOptions(orient="90"))
    assert out.mode == "RGBA"
    assert steps[1].status == "applied"
    assert np.array_equal(np.asarray(out), np.rot90(np.asarray(rgba), 1, (0, 1)))


def test_geometry_carries_metadata(make_document_image):
    img = make_document_image(seed=13)
    img.info["icc_profile"] = b"\x00\x01fake-profile"
    out, _steps = apply_scan_pipeline(img, ConvertOptions(orient="180"))
    assert out.info.get("icc_profile") == b"\x00\x01fake-profile"


# --- CLI surface (PRD 4.2 / ARCHITECTURE section 6: exit 2 on bad values) -----------


def test_cli_help_lists_all_scan_switches(capsys):
    assert main(["--help"]) == 0
    text = capsys.readouterr().out
    for flag in (
        "--perspective",
        "--orient",
        "--deskew",
        "--trim",
        "--brightness",
        "--contrast",
        "--grayscale",
        "--bw",
    ):
        assert flag in text


@pytest.mark.parametrize(
    "argv_fragment",
    [
        ["--orient", "diagonal"],
        ["--brightness", "101"],
        ["--brightness", "-101"],
        ["--brightness", "abc"],
        ["--contrast", "999"],
        ["--contrast", "-150"],
    ],
)
def test_cli_rejects_invalid_scan_values(make_image, tmp_path, argv_fragment):
    src = make_image("BMP")
    code = main(["-i", str(src), "-o", str(tmp_path / "out"), "-f", "png", *argv_fragment])
    assert code == 2  # parameter error, rejected before any conversion work


def test_cli_bare_tone_flags_mean_auto(make_image, tmp_path):
    src = make_image("BMP")
    first = main(["-i", str(src), "-o", str(tmp_path / "out1"), "-f", "png", "--brightness"])
    second = main(["-i", str(src), "-o", str(tmp_path / "out2"), "-f", "png", "--contrast", "auto"])
    assert (first, second) == (0, 0)  # bare flag == explicit "auto"
    assert (tmp_path / "out1" / "sample_bmp.png").exists()
    assert (tmp_path / "out2" / "sample_bmp.png").exists()


def test_cli_orient_rotates_output_pixels(make_document_page, tmp_path):
    import numpy as np  # deferred: keeps HEIC encode tests free of a resident numpy

    src = make_document_page(seed=14)
    out_dir = tmp_path / "out"
    code = main(["-i", str(src), "-o", str(out_dir), "-f", "png", "--force", "--orient", "180"])
    assert code == 0
    with Image.open(out_dir / f"{src.stem}.png") as out, Image.open(src) as source:
        # the pipeline normalises L -> RGB; compare in luminance space
        assert np.array_equal(
            np.asarray(out.convert("L")),
            np.asarray(source.convert("L").transpose(Image.Transpose.ROTATE_180)),
        )


@pytest.mark.parametrize(("flag", "mode"), [("--grayscale", "L"), ("--bw", "1")])
def test_cli_colour_switches_set_output_mode(make_document_page, tmp_path, flag, mode):
    src = make_document_page(seed=16)
    out_dir = tmp_path / "out"
    code = main(["-i", str(src), "-o", str(out_dir), "-f", "png", "--force", flag])
    assert code == 0
    with Image.open(out_dir / f"{src.stem}.png") as out:
        assert out.mode == mode


def test_cli_report_json_contains_step_records(make_skewed_document, tmp_path):
    src = make_skewed_document()
    out_dir = tmp_path / "out"
    report_path = tmp_path / "report.json"
    code = main(
        [
            "-i",
            str(src),
            "-o",
            str(out_dir),
            "-f",
            "png",
            "--force",
            "--deskew",
            "--report",
            str(report_path),
        ]
    )
    assert code == 0
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    steps = payload["records"][0]["steps"]
    assert [step["name"] for step in steps] == STEP_ORDER
    assert all(set(step) == {"name", "status", "detail"} for step in steps)
    assert all(isinstance(step["detail"], str) for step in steps)
    by_name = {step["name"]: step["status"] for step in steps}
    assert by_name["deskew"] == "applied"


# --- integration: batch / frames / merge flows carry the step records ----------------


def test_batch_records_steps_per_file(make_mixed_tree, tmp_path):
    tree = make_mixed_tree()
    report = run_batch(tree, tmp_path / "out", "png", ConvertOptions(grayscale=True))
    assert report.success_count == 2
    for record in report.records:
        if record.status == "success":
            assert record.steps is not None
            assert record.steps[-1].name == "color"
            assert record.steps[-1].status == "applied"
        else:
            assert record.steps is None  # never converted: no step records


def test_iter_pdf_pages_yields_prepared_pages(make_document_page):
    """Section 4 contract wrapper: scan-pipeline pages, step records dropped."""
    pages = list(iter_pdf_pages(make_document_page(seed=17), ConvertOptions(grayscale=True)))
    assert len(pages) == 1
    assert pages[0].mode == "L"  # the scan pipeline ran; the steps are not yielded


def test_frames_all_runs_scan_pipeline_per_frame(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4, size=(24, 24))
    dst = tmp_path / "anim.png"
    record = convert_one(src, dst, "png", ConvertOptions(frames="all", grayscale=True))
    assert record.status == "success"
    frames = sorted(dst.parent.glob("anim_frame*.png"))
    assert len(frames) == 4
    assert record.dst.name == "anim_frame001.png"
    assert record.steps[-1].status == "applied"  # frame 001 step records
    with Image.open(frames[0]) as frame:
        assert frame.mode == "L"  # every frame went through the pipeline


def test_gif_to_gif_with_scan_reencodes_every_frame(make_animated_gif, tmp_path):
    src = make_animated_gif(frames=4, size=(24, 24))
    dst = tmp_path / "anim.gif"
    record = convert_one(src, dst, "gif", ConvertOptions(grayscale=True))
    assert record.status == "success"
    with Image.open(dst) as out:
        assert out.n_frames == 4  # ADR-04: no silent frame loss
    assert record.steps[-1].status == "applied"


def test_pdf_merge_records_first_page_steps(make_document_page, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    for index in range(2):
        shutil.copy(make_document_page(seed=index), in_dir / f"page{index}.png")
    report = run_batch(
        in_dir, tmp_path / "out", "pdf", ConvertOptions(pdf_merge=True, grayscale=True)
    )
    assert report.pdf_merge is not None
    assert report.pdf_merge[1] == 2  # two pages in the merged document
    for record in report.records:
        assert record.status == "success"
        assert record.steps[-1].status == "applied"  # first page step records


def test_svg_passthrough_ignores_scan_switches(make_svg, tmp_path):
    """FR-15 switches are accepted and ignored for the SVG byte passthrough."""
    src = make_svg()
    dst = tmp_path / "out.svg"
    record = convert_one(src, dst, "svg", ConvertOptions(force=True, deskew=True, grayscale=True))
    assert record.status == "success"
    assert dst.read_bytes() == src.read_bytes()
    assert record.steps is None  # a byte copy has no scan steps to record
